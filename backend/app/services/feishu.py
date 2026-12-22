import asyncio
import base64
import hashlib
import hmac
import json
import logging
import re
import time
from dataclasses import dataclass

import httpx

from app.models.alert import AlertRule
from app.models.opportunity import Opportunity
from app.models.settings import AlertMessageTemplateSettings
from app.services.alert_messages import build_alert_message
from app.services.alert_metrics import AlertObservation
from app.services.big_spread_alert import BIG_SPREAD_RULE_ID

logger = logging.getLogger(__name__)


def _event_text(text: str, secrets: tuple[str, ...], *, keep_links: bool = False) -> str:
    from urllib.parse import unquote_plus

    def redact_query_parameter(match: re.Match[str]) -> str:
        name = unquote_plus(match[2])
        credential_name = (
            r"(?:^|[_.-])(?:sig|sign(?:ature)?|token|(?:api|access|private)?key|secret|"
            r"auth(?:orization)?|password|passphrase|credentials?|session(?:id)?|cookie)(?:$|[_.-])"
        )
        camel_separated = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name)
        if re.search(credential_name, name, re.IGNORECASE) or re.search(
            credential_name, camel_separated, re.IGNORECASE,
        ):
            return f"{match[1]}{match[2]}=[已隐藏]"
        return match[0]

    def redact_match(match: re.Match[str]) -> str:
        url = match["url"]
        if url is None:
            return f"{match['cookie'] or match['credential']}[已隐藏]"
        if any(secret.startswith(("http://", "https://")) and secret in url for secret in secrets):
            return "[已隐藏]"
        url = re.sub(r"(?i)^(https?://)[^/?#@]+@", r"\1", url)
        before_fragment, fragment_separator, fragment = url.partition("#")
        base, query_separator, query = before_fragment.partition("?")
        query = re.sub(r"(^|[&;])([^&;=]+)=[^&;]*", redact_query_parameter, query)
        return f"{base}{query_separator}{query}{fragment_separator}{fragment}"

    # Keep public news links and redact credentials in the mobile copy.
    if not keep_links:
        text = re.sub(r"https?://[^\s<>]+", "[链接]", text, flags=re.IGNORECASE)
    text = re.sub(r"-----BEGIN [\w ]*PRIVATE KEY-----.*?(?:-----END [\w ]*PRIVATE KEY-----|$)",
                  "[已隐藏]", text, flags=re.DOTALL)
    text = re.sub(r"(?i)\b(Bearer|Basic)\s+[^\s,;]+", r"\1 [已隐藏]", text)
    text = re.sub(
        r"""(?ix)(?P<url>https?://[^\s<>"']+)"""
        r"""|(?P<cookie>\b(?:set-cookie|cookie)["']?[ \t]*[:=][ \t]*)[^\r\n]+"""
        r"""|(?<![\w-])(?P<credential>["']?(?:[\w-]*(?:token|secret|password|passphrase|api[_-]?key|access[_-]?key|private[_-]?key)"""
        r"""|ok-access-[\w-]+|sign(?:ature)?|authorization|taoli1_session)["']?\s*[:=]\s*)"""
        r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s,;}]+)""",
        redact_match, text,
    )
    text = re.sub(r"(?i)(?<![a-z0-9])(?:0x)?(?:[a-f0-9]{128}|[a-f0-9]{64})(?![a-z0-9])", "[已隐藏]", text)
    for secret in secrets:
        if secret:
            text = text.replace(secret, "[已隐藏]")
    return text


@dataclass(frozen=True)
class FeishuConfig:
    webhook_url: str
    secret: str = ""
    app_id: str = ""
    app_secret: str = ""
    alert_chat_id: str = ""
    phone_user_ids: list[str] | None = None
    phone_user_id_type: str = "open_id"
    phone_enabled: bool = False
    journal_only: bool = False
    redact_secrets: tuple[str, ...] = ()


class FeishuNotifier:
    def __init__(self, config: FeishuConfig, client: httpx.AsyncClient | None = None):
        self.config = config
        self._client = client
        self._owns_client = client is None
        self.event_repo = None
        self._record_tasks: set[asyncio.Task] = set()

    def _schedule_record(self, text: str, *, kind=None, symbol=None, level="normal"):
        if self.event_repo is None:
            return
        task = asyncio.create_task(self._record(text, kind=kind, symbol=symbol, level=level))
        self._record_tasks.add(task)
        task.add_done_callback(self._record_tasks.discard)

    async def _record(
        self,
        text: str,
        *,
        kind,
        symbol,
        level,
        record_timeout: float = 1.0,
    ) -> bool:
        recorded = False
        try:
            secrets = (
                self.config.webhook_url,
                self.config.secret,
                self.config.app_secret,
                *self.config.redact_secrets,
            )
            body = _event_text(text, secrets)
            title = next((line.strip() for line in body.splitlines() if line.strip()), "提醒")[:160]
            if kind is None and title.startswith("【方程式·"):
                kind = "eqn_news"
            if kind is None and title.startswith("【大价差】"):
                kind = "big_spread"
            if kind is None:
                kind = next((key for word, key in (
                    ("[Phone price alert]", "price"),
                    ("公告", "announcement"), ("快到时间提醒", "announcement"),
                    ("登录", "auth"), ("价格提醒", "price"),
                    ("Hyperliquid 增仓恢复", "trade_status"), ("交易可用性", "trade_status"),
                    ("交易状态", "trade_status"), ("可交易性", "trade_status"),
                    ("指数成分", "index_component"), ("溢价", "premium"),
                    ("资金费", "funding"),
                ) if word in title), "general")
            if kind in ("announcement", "eqn_news"):
                body = _event_text(text, secrets, keep_links=True)
            if kind == "announcement":
                exchange = re.match(r"^\[([^\]]+)\]", title)
                headline = re.search(r"^[ \t]*标题[ \t]*[:：][ \t]*(\S[^\r\n]*)", body, re.MULTILINE)
                if exchange and headline:
                    exchange_label = exchange[1].removesuffix("（eqn.news）")
                    title = f"[{exchange_label}] {headline[1].rstrip()}"[:160]
            body = body[:2000]
            if self.event_repo is not None:
                try:
                    await asyncio.wait_for(self.event_repo.record(
                        kind=kind, title=title, body=body, level=level,
                        symbol=_event_text(symbol, secrets) if symbol else None,
                    ), timeout=record_timeout)
                    recorded = True
                except Exception:
                    logger.warning("Failed to record mobile alert event")
                    if kind != "eqn_news":
                        return False
            elif kind != "eqn_news":
                return False
            push = getattr(self, "mobile_push", None)
            if push is not None:
                if kind == "big_spread":
                    push.queue_big_spread(title, body, _event_text(symbol, secrets) if symbol else "")
                else:
                    push.queue_feishu(kind, title, body, urgent=level == "urgent")
        except Exception:  # noqa: BLE001 - journal failures must never affect delivery.
            logger.warning("Failed to record mobile alert event")
        return recorded

    @property
    def can_send_text(self) -> bool:
        """是否具备文本/告警投递能力（飞书 Webhook 或仅事件库/PingDeck 桥接静默模式）。"""
        return bool(self.config.webhook_url) or bool(self.config.journal_only)

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=10)
        return self._client

    async def record_mobile_text(self, text: str) -> None:
        await self._record(text, kind=None, symbol=None, level="normal")

    async def aclose(self) -> None:
        if self._record_tasks:
            await asyncio.gather(*self._record_tasks)
        if self._client is not None and self._owns_client:
            await self._client.aclose()

    async def send_alert(
        self,
        rule: AlertRule,
        opportunity: Opportunity,
        dashboard_url: str = "",
        observations: list[AlertObservation] | None = None,
        template: AlertMessageTemplateSettings | None = None,
        prebuilt_text: str | None = None,
    ) -> None:
        if self.config.journal_only:
            text = prebuilt_text or build_alert_message(
                rule,
                opportunity,
                dashboard_url,
                observations=observations,
                template=template,
            )
            kind = "big_spread" if getattr(rule, "id", None) == BIG_SPREAD_RULE_ID else "spread"
            self._schedule_record(text, kind=kind, symbol=opportunity.symbol)
            return
        if not self.config.webhook_url:
            raise RuntimeError("Feishu webhook is not configured")
        payload = self._build_payload(
            rule,
            opportunity,
            dashboard_url,
            observations=observations,
            template=template,
            prebuilt_text=prebuilt_text,
        )
        response = await self._post(self.config.webhook_url, "webhook send alert", json=payload)
        self._checked_webhook_payload(response, "send alert")
        kind = "big_spread" if getattr(rule, "id", None) == BIG_SPREAD_RULE_ID else "spread"
        self._schedule_record(payload["content"]["text"], kind=kind, symbol=opportunity.symbol)

    async def send_text(
        self,
        text: str,
        *,
        record_mobile: bool = True,
        kind: str | None = None,
        symbol: str | None = None,
        level: str = "normal",
    ) -> None:
        if self.config.journal_only:
            if record_mobile:
                self._schedule_record(text, kind=kind, symbol=symbol, level=level)
            return
        if not self.config.webhook_url:
            raise RuntimeError("Feishu webhook is not configured")
        payload: dict = {
            "msg_type": "text",
            "content": {
                "text": text,
            },
        }
        if self.config.secret:
            timestamp = str(int(time.time()))
            payload["timestamp"] = timestamp
            payload["sign"] = self._sign(timestamp)
        response = await self._post(self.config.webhook_url, "webhook send text", json=payload)
        self._checked_webhook_payload(response, "send text")
        if record_mobile:
            self._schedule_record(text, kind=kind, symbol=symbol, level=level)

    async def send_text_confirmed(
        self,
        text: str,
        *,
        record_mobile: bool = True,
        kind: str | None = None,
        symbol: str | None = None,
        level: str = "normal",
        record_timeout: float = 3.0,
    ) -> bool:
        """确认式文本投递：journal_only 下 await 写库并返回是否写入成功，防止 P0 丢包与误提交冷却。"""
        if not self.can_send_text:
            return False
        if self.config.journal_only:
            if not record_mobile:
                return False
            return await self._record(
                text,
                kind=kind,
                symbol=symbol,
                level=level,
                record_timeout=record_timeout,
            )
        payload: dict = {
            "msg_type": "text",
            "content": {
                "text": text,
            },
        }
        if self.config.secret:
            timestamp = str(int(time.time()))
            payload["timestamp"] = timestamp
            payload["sign"] = self._sign(timestamp)
        try:
            response = await self._post(self.config.webhook_url, "webhook send text", json=payload)
            self._checked_webhook_payload(response, "send text")
        except Exception:  # noqa: BLE001 - 调用方依赖布尔返回值决定是否重试
            logger.warning("Feishu webhook send_text_confirmed failed", exc_info=True)
            return False
        if record_mobile:
            await self._record(
                text,
                kind=kind,
                symbol=symbol,
                level=level,
                record_timeout=record_timeout,
            )
        return True

    async def send_phone_urgent_text(self, text: str) -> None:
        user_ids = self.config.phone_user_ids or []
        if (
            not self.config.phone_enabled
            or not self.config.app_id
            or not self.config.app_secret
            or not self.config.alert_chat_id
            or not user_ids
        ):
            return
        token = await self._tenant_access_token()
        message_id = await self._create_open_platform_text_message(token, text)
        await self._send_phone_urgent(token, message_id, user_ids)
        self._schedule_record(text, level="urgent")

    async def _tenant_access_token(self) -> str:
        response = await self._post(
            "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
            "get tenant access token",
            json={
                "app_id": self.config.app_id,
                "app_secret": self.config.app_secret,
            },
        )
        payload = self._checked_open_platform_payload(response, "get tenant access token")
        token = payload.get("tenant_access_token")
        if not isinstance(token, str) or not token:
            raise RuntimeError("Feishu tenant_access_token response missing token")
        return token

    async def _create_open_platform_text_message(self, token: str, text: str) -> str:
        response = await self._post(
            "https://open.feishu.cn/open-apis/im/v1/messages?receive_id_type=chat_id",
            "create text message",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "receive_id": self.config.alert_chat_id,
                "msg_type": "text",
                "content": json.dumps({"text": text}, ensure_ascii=False, separators=(",", ":")),
            },
        )
        payload = self._checked_open_platform_payload(response, "create text message")
        data = payload.get("data")
        message_id = data.get("message_id") if isinstance(data, dict) else None
        if not isinstance(message_id, str) or not message_id:
            raise RuntimeError("Feishu create message response missing message_id")
        return message_id

    async def _send_phone_urgent(self, token: str, message_id: str, user_ids: list[str]) -> None:
        response = await self._patch(
            (
                f"https://open.feishu.cn/open-apis/im/v1/messages/{message_id}/urgent_phone"
                f"?user_id_type={self.config.phone_user_id_type}"
            ),
            "send phone urgent",
            headers={"Authorization": f"Bearer {token}"},
            json={"user_id_list": user_ids},
        )
        payload = self._checked_open_platform_payload(response, "send phone urgent")
        data = payload.get("data")
        invalid_user_ids = data.get("invalid_user_id_list") if isinstance(data, dict) else None
        if invalid_user_ids:
            invalid = ", ".join(str(user_id) for user_id in invalid_user_ids)
            raise RuntimeError(f"Feishu send phone urgent invalid phone user IDs: {invalid}")

    async def _post(self, url: str, action: str, **kwargs) -> httpx.Response:
        error_type: str | None = None
        try:
            return await self.client.post(url, **kwargs)
        except (httpx.RequestError, httpx.InvalidURL) as exc:
            error_type = type(exc).__name__
        raise RuntimeError(f"Feishu {action} request failed: {error_type}") from None

    async def _patch(self, url: str, action: str, **kwargs) -> httpx.Response:
        error_type: str | None = None
        try:
            return await self.client.patch(url, **kwargs)
        except (httpx.RequestError, httpx.InvalidURL) as exc:
            error_type = type(exc).__name__
        raise RuntimeError(f"Feishu {action} request failed: {error_type}") from None

    def _ensure_http_ok(self, response: httpx.Response, prefix: str, action: str) -> None:
        status_code = getattr(response, "status_code", None)
        if getattr(response, "is_error", False) or (
            isinstance(status_code, int) and status_code >= 400
        ):
            raise RuntimeError(f"{prefix} {action} failed: HTTP {status_code}") from None
        error_code: int | None = None
        failed = False
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            failed = True
            error_code = exc.response.status_code if exc.response is not None else status_code
        if failed:
            raise RuntimeError(f"{prefix} {action} failed: HTTP {error_code}") from None

    def _checked_open_platform_payload(self, response: httpx.Response, action: str) -> dict:
        self._ensure_http_ok(response, "Feishu", action)
        try:
            payload = response.json()
        except (TypeError, ValueError):
            raise RuntimeError(f"Feishu {action} response is not valid JSON") from None
        if not isinstance(payload, dict):
            raise RuntimeError(f"Feishu {action} response must be a JSON object")
        code = payload.get("code")
        if code not in (None, 0):
            msg = payload.get("msg") or payload.get("message") or "unknown error"
            error = payload.get("error")
            log_id = error.get("log_id") if isinstance(error, dict) else None
            detail = f"Feishu {action} failed: code={code}, msg={msg}"
            if log_id:
                detail = f"{detail}, log_id={log_id}"
            raise RuntimeError(detail)
        return payload

    def _checked_webhook_payload(self, response: httpx.Response, action: str) -> dict:
        self._ensure_http_ok(response, "Feishu webhook", action)
        try:
            payload = response.json()
        except (TypeError, ValueError):
            raise RuntimeError(f"Feishu webhook {action} response is not valid JSON") from None
        if not isinstance(payload, dict):
            raise RuntimeError(f"Feishu webhook {action} response must be a JSON object")

        code = payload.get("code")
        if code is None:
            code = payload.get("StatusCode")
        if code not in (0, "0"):
            message = (
                payload.get("msg")
                or payload.get("message")
                or payload.get("StatusMessage")
                or "unknown error"
            )
            raise RuntimeError(
                f"Feishu webhook {action} failed: code={code}, message={message}"
            )
        return payload

    def _build_payload(
        self,
        rule: AlertRule,
        opportunity: Opportunity,
        dashboard_url: str,
        observations: list[AlertObservation] | None = None,
        template: AlertMessageTemplateSettings | None = None,
        prebuilt_text: str | None = None,
    ) -> dict:
        text = prebuilt_text or build_alert_message(
            rule,
            opportunity,
            dashboard_url,
            observations=observations,
            template=template,
        )
        payload: dict = {
            "msg_type": "text",
            "content": {
                "text": text
            },
        }
        if self.config.secret:
            timestamp = str(int(time.time()))
            payload["timestamp"] = timestamp
            payload["sign"] = self._sign(timestamp)
        return payload

    def _sign(self, timestamp: str) -> str:
        string_to_sign = f"{timestamp}\n{self.config.secret}"
        digest = hmac.new(string_to_sign.encode("utf-8"), b"", hashlib.sha256).digest()
        return base64.b64encode(digest).decode("utf-8")
