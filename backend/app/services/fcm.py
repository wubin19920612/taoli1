"""Firebase HTTP v1 transport. Raw credentials and provider error bodies stay private."""

import asyncio
import base64
import json
import logging
import re
import time
from dataclasses import dataclass

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

logger = logging.getLogger(__name__)
TOKEN_URL = "https://oauth2.googleapis.com/token"
SCOPE = "https://www.googleapis.com/auth/firebase.messaging"


def _base64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


@dataclass(frozen=True)
class PushMessage:
    kind: str
    title: str
    body: str
    card_id: str = ""
    card_name: str = ""
    channel: str = "normal"
    identity: str = ""
    symbol: str = ""
    open_params: bool = False

    @property
    def tag(self):
        return f"{self.kind}:{self.card_id or self.identity}"

    def payload(self, token):
        return {
            "message": {
                "token": token,
                "notification": {"title": self.title, "body": self.body},
                "data": {"kind": self.kind, "card_id": self.card_id, "card_name": self.card_name}
                | ({"symbol": self.symbol} if self.symbol else {})
                | ({"open_params": "1"} if self.open_params else {}),
                "android": {
                    "priority": "high",
                    "notification": {
                        "channel_id": self.channel,
                        "tag": self.tag,
                    },
                },
            }
        }


@dataclass(frozen=True)
class SendResult:
    sent: bool
    reason: str
    invalid: bool = False


def _invalid_device(response):
    if response.status_code == 404:
        return True
    error = response.json().get("error", {})
    details = error.get("details", [])
    codes = {error.get("status")} | {entry.get("errorCode") for entry in details}
    if "UNREGISTERED" in codes:
        return True
    if "INVALID_ARGUMENT" not in codes:
        return False
    # INVALID_ARGUMENT can also refer to a malformed payload. Only retire the
    # device if Google specifically attributes the rejection to its token.
    detail = str(error.get("message", "")).lower()
    return (
        "registration token" in detail
        and ("not a valid" in detail or "invalid registration token" in detail)
    ) or any(
        v.get("field") == "message.token"
        for entry in details
        for v in entry.get("fieldViolations", [])
    )


class FcmClient:
    def __init__(self, encoded_account, client=None, *, clock=time.monotonic):
        self._client = client
        self._clock = clock
        self._key = None
        self._access = ""
        self._refresh_at = self._blocked_until = 0.0
        self._backoff = 0
        self._verified = False
        self._generation = 0
        self._lock = asyncio.Lock()
        if not encoded_account:
            logger.info("FCM 未配置，手机推送已关闭")
            return
        try:
            account = json.loads(base64.b64decode(encoded_account, validate=True))
            self._project = account["project_id"]
            self._email = account["client_email"]
            key = serialization.load_pem_private_key(account["private_key"].encode(), password=None)
            if not (
                re.fullmatch(r"[A-Za-z0-9._-]+", self._project)
                and isinstance(self._email, str)
                and self._email
                and isinstance(key, rsa.RSAPrivateKey)
            ):
                raise ValueError
            self._key = key
        except Exception:  # noqa: BLE001 - key parsers can include private input in diagnostics.
            logger.warning("FCM 服务账号配置无效，手机推送已关闭")

    @property
    def enabled(self):
        return self._key is not None

    def _assertion(self):
        now = int(time.time())
        claims = {
            "iss": self._email,
            "scope": SCOPE,
            "aud": TOKEN_URL,
            "iat": now,
            "exp": now + 3600,
        }
        unsigned = ".".join(
            _base64url(json.dumps(part).encode())
            for part in (
                {"alg": "RS256", "typ": "JWT"},
                claims,
            )
        )
        signature = self._key.sign(unsigned.encode(), padding.PKCS1v15(), hashes.SHA256())
        return f"{unsigned}.{_base64url(signature)}"

    async def _exchange_token(self):
        now = self._clock()
        assertion = await asyncio.to_thread(self._assertion)
        response = await self._client.post(
            TOKEN_URL,
            data={
                "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                "assertion": assertion,
            },
            timeout=10,
        )
        response.raise_for_status()
        data = response.json()
        access, ttl = data["access_token"], int(data["expires_in"])
        if not isinstance(access, str) or not access or ttl <= 0:
            raise ValueError
        self._access, self._refresh_at = access, now + ttl - 300
        self._verified = False
        self._generation += 1

    def _block_auth(self):
        self._backoff = min(900, max(60, self._backoff * 2))
        self._blocked_until = self._clock() + self._backoff
        self._verified = False
        self._generation += 1

    def _observe_response(self, response, generation):
        if generation != self._generation:
            return
        if response.status_code in (401, 403):
            if response.status_code == 401:
                self._access = ""
            self._block_auth()
        else:
            self._verified = True
            if response.is_success:
                self._blocked_until = self._backoff = 0

    async def _post(self, access, token, message):
        return await self._client.post(
            f"https://fcm.googleapis.com/v1/projects/{self._project}/messages:send",
            headers={"Authorization": f"Bearer {access}"},
            json=message.payload(token),
            timeout=10,
        )

    def _ready(self):
        return self._verified and self._clock() < self._refresh_at

    async def _probe(self, token, message):
        # One sender verifies a new token or probes after backoff. The initial
        # 401 can refresh once before opening the circuit for the whole client.
        retry = not self._backoff
        while True:
            if not self._access or self._clock() >= self._refresh_at:
                try:
                    await self._exchange_token()
                except Exception:  # noqa: BLE001 - provider errors can contain credentials.
                    self._block_auth()
                    logger.warning("FCM 换证失败")
                    return None
            response = await self._post(self._access, token, message)
            if response.status_code == 401 and retry:
                self._access = ""
                retry = False
                continue
            self._observe_response(response, self._generation)
            return response

    async def _request(self, token, message):
        if self._clock() < self._blocked_until:
            return None
        if not self._ready():
            async with self._lock:
                if self._clock() < self._blocked_until:
                    return None
                if not self._ready():
                    return await self._probe(token, message)
        generation = self._generation
        response = await self._post(self._access, token, message)
        self._observe_response(response, generation)
        return response

    async def send(self, token: str, message: PushMessage) -> SendResult:
        if not self.enabled:
            return SendResult(False, "手机推送未启用")
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=10)
        try:
            response = await self._request(token, message)
            if response is None or response.status_code in (401, 403):
                if response is not None:
                    logger.warning("FCM 认证失败，HTTP %d", response.status_code)
                return SendResult(False, "推送授权暂不可用")
            if response.is_success:
                return SendResult(True, "已发送")
            logger.warning("FCM 发送失败，HTTP %d", response.status_code)
            if _invalid_device(response):
                return SendResult(False, "设备令牌已失效", invalid=True)
        except Exception:  # noqa: BLE001 - never surface raw provider errors or credentials.
            logger.warning("FCM 授权或发送失败")
        return SendResult(False, "推送服务暂不可用")

    async def aclose(self):
        if self._client is not None:
            await self._client.aclose()
