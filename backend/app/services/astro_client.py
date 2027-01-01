import asyncio
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
import json
import ssl
from time import monotonic
from types import MappingProxyType
from typing import Any

from app.runtime.cache_epochs import bump_astro_cards_epoch


import httpx


def _freeze_pair_value(value: Any) -> Any:
    """递归将 JSON 容器冻结为不可变只读视图（dict→MappingProxyType, list→tuple）。"""
    if isinstance(value, dict):
        return MappingProxyType({k: _freeze_pair_value(v) for k, v in value.items()})
    if isinstance(value, list):
        return tuple(_freeze_pair_value(item) for item in value)
    if isinstance(value, tuple):
        return tuple(_freeze_pair_value(item) for item in value)
    if isinstance(value, set):
        return frozenset(_freeze_pair_value(item) for item in value)
    return value


class AstroClientError(RuntimeError):
    def __init__(
        self,
        message: str,
        status_code: int = 502,
        *,
        has_response_body: bool = False,
        astro_code: int | None = None,
    ):
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.has_response_body = has_response_body
        self.astro_code = astro_code

    @property
    def explicitly_rejected(self) -> bool:
        return 400 <= self.status_code < 500 and self.has_response_body


@dataclass(frozen=True)
class AstroSdkConfig:
    base_url: str
    admin_prefix: str
    api_key: str
    verify_tls: bool = True
    ca_bundle: str = ""
    timeout_seconds: float = 10.0

    @property
    def configured(self) -> bool:
        return bool(self.base_url.strip() and self.admin_prefix.strip() and self.api_key.strip())

    @property
    def normalized_admin_prefix(self) -> str:
        return self.admin_prefix.strip().strip("/")

    @property
    def normalized_ca_bundle(self) -> str:
        return self.ca_bundle.strip()

    @property
    def httpx_verify(self) -> bool | str:
        if not self.verify_tls:
            return False
        ca_bundle = self.normalized_ca_bundle
        return ca_bundle if ca_bundle else True

    def _path_with_prefix(self, suffix: str) -> str:
        prefix = self.normalized_admin_prefix
        return f"/{prefix}{suffix}" if prefix else suffix

    @property
    def list_path(self) -> str:
        return self._path_with_prefix("/api/config/sdk-update-pair")

    @property
    def message_path(self) -> str:
        return self._path_with_prefix("/api/config/sdk-send-message")


class AstroSdkClient:
    def __init__(self, config: AstroSdkConfig, client: httpx.AsyncClient | None = None):
        self.config = config
        self._client = client
        self._owns_client = client is None
        self._pairs_cache: list[dict[str, Any]] | None = None
        self._pairs_readonly_cache: tuple[Mapping[str, Any], ...] | None = None
        self._pairs_cached_at = 0.0
        self._pairs_lock = asyncio.Lock()
        self._pairs_inflight: asyncio.Task[
            tuple[list[dict[str, Any]], tuple[Mapping[str, Any], ...]]
        ] | None = None

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=self.config.timeout_seconds,
                verify=self.config.httpx_verify,
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None and self._owns_client:
            await self._client.aclose()

    def status(self, dry_run_only: bool) -> dict[str, Any]:
        return {
            "configured": self.config.configured,
            "dry_run_only": dry_run_only,
            "base_url": self.config.base_url,
            "admin_prefix": self.config.admin_prefix,
            "api_key_configured": bool(self.config.api_key.strip()),
            "verify_tls": self.config.verify_tls,
            "ca_bundle_configured": bool(self.config.normalized_ca_bundle),
            "list_path": self.config.list_path,
            "pair_path": self.config.list_path,
            "message_path": self.config.message_path,
            "message": None if self.config.configured else "Astro SDK environment variables are incomplete.",
        }

    async def list_pairs(self) -> list[dict[str, Any]]:
        payload = {"action": "list"}
        response = await self._post(self.config.list_path, payload)
        if response.get("code") != 0:
            raise AstroClientError(response.get("message", "Astro list request failed"))
        if "data" not in response or not isinstance(response["data"], list):
            raise AstroClientError("Astro list response did not contain a list", 502)
        return [item for item in response["data"] if isinstance(item, dict)]

    async def add_pair(self, pair: dict[str, Any]) -> dict[str, Any]:
        return await self._mutate_pair("add", pair)

    async def update_pair(self, pair: dict[str, Any]) -> dict[str, Any]:
        return await self._mutate_pair("update", pair)

    async def delete_pair(self, card_id: str) -> dict[str, Any]:
        clean_id = card_id.strip() if isinstance(card_id, str) else ""
        if not clean_id:
            raise ValueError("card_id must be a non-empty string")
        return await self._mutate_pair("delete", {"id": clean_id})

    async def _mutate_pair(self, action: str, pair: dict[str, Any]) -> dict[str, Any]:
        bump_astro_cards_epoch()
        try:
            response = await self._post(self.config.list_path, {"action": action, "pair": pair})
            code = response.get("code")
            if code != 0:
                raise AstroClientError(
                    response.get("message", f"Astro {action} request failed"),
                    astro_code=code if type(code) is int else None,
                )
            return response
        finally:
            self._pairs_cache = None
            self._pairs_readonly_cache = None
            # A read started before this write must not refill the cache or be
            # joined by subsequent readers, even if the write timed out.
            self._pairs_inflight = None
            bump_astro_cards_epoch()

    async def list_pairs_cached(self, max_age_seconds: float = 10.0) -> list[dict[str, Any]]:
        """仅用于展示，建卡/对账前必须用 list_pairs()。返回深拷贝防调用方污染缓存。"""
        async with self._pairs_lock:
            if (
                self._pairs_cache is not None
                and monotonic() - self._pairs_cached_at < max_age_seconds
            ):
                return deepcopy(self._pairs_cache)
            if self._pairs_inflight is None:
                self._pairs_inflight = asyncio.create_task(self._refresh_pairs_cache())
                # Retrieve failures even if all display requests were cancelled.
                self._pairs_inflight.add_done_callback(
                    lambda task: None if task.cancelled() else task.exception()
                )
            inflight = self._pairs_inflight
        # One route timing out must not cancel the shared upstream read.
        pairs, _ = await asyncio.shield(inflight)
        return deepcopy(pairs)

    async def list_pairs_cached_readonly(
        self,
        max_age_seconds: float = 10.0,
        *,
        stale_while_revalidate_seconds: float | None = None,
    ) -> tuple[Mapping[str, Any], ...]:
        """高频只读热路径专用：返回深度不可变快照视图，缓存命中 O(1) 零 deepcopy。

        当传入 stale_while_revalidate_seconds > max_age_seconds 时，处于
        [max_age_seconds, stale_while_revalidate_seconds) 窗口且已有只读快照时立即返回旧快照，
        同时后台单飞静默刷新；冷启动、超窗口或未开启 SWR 时同步等待刷新完成。
        写路径与预览/对账/删卡/安全平仓严禁调用此方法或开启 SWR。
        """
        async with self._pairs_lock:
            now = monotonic()
            age = now - self._pairs_cached_at
            if self._pairs_readonly_cache is not None and age < max_age_seconds:
                return self._pairs_readonly_cache
            if (
                stale_while_revalidate_seconds is not None
                and stale_while_revalidate_seconds > max_age_seconds
                and self._pairs_readonly_cache is not None
                and age < stale_while_revalidate_seconds
            ):
                if self._pairs_inflight is None:
                    self._pairs_inflight = asyncio.create_task(self._refresh_pairs_cache())
                    self._pairs_inflight.add_done_callback(
                        lambda task: None if task.cancelled() else task.exception()
                    )
                return self._pairs_readonly_cache
            if self._pairs_inflight is None:
                self._pairs_inflight = asyncio.create_task(self._refresh_pairs_cache())
                self._pairs_inflight.add_done_callback(
                    lambda task: None if task.cancelled() else task.exception()
                )
            inflight = self._pairs_inflight
        _, readonly = await asyncio.shield(inflight)
        return readonly

    async def _refresh_pairs_cache(
        self,
    ) -> tuple[list[dict[str, Any]], tuple[Mapping[str, Any], ...]]:
        try:
            pairs = await self.list_pairs()
            pairs_copy = deepcopy(pairs)
            readonly = tuple(_freeze_pair_value(item) for item in pairs_copy)
            if self._pairs_inflight is asyncio.current_task():
                self._pairs_cache = pairs_copy
                self._pairs_readonly_cache = readonly
                self._pairs_cached_at = monotonic()
            return pairs_copy, readonly
        finally:
            if self._pairs_inflight is asyncio.current_task():
                self._pairs_inflight = None

    async def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        if not self.config.configured:
            raise AstroClientError("Astro SDK is not configured", 503)
        timestamp = self._timestamp()
        nonce = self._nonce()
        raw_body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        sign = self._sign(timestamp, nonce, path, raw_body)
        try:
            response = await self.client.post(
                self._url(path),
                content=raw_body,
                headers={
                    "Content-Type": "application/json",
                    "x-timestamp": str(timestamp),
                    "x-nonce": nonce,
                    "x-sign": sign,
                },
            )
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            detail = exc.response.text.strip()
            suffix = f": {detail[:200]}" if detail else ""
            raise AstroClientError(
                f"Astro HTTP {exc.response.status_code}{suffix}",
                exc.response.status_code,
                has_response_body=bool(detail),
            ) from exc
        except httpx.HTTPError as exc:
            if _is_ssl_certificate_error(exc):
                raise AstroClientError(
                    "Astro TLS 证书校验失败：目标地址使用自签名或未受信任证书。"
                    "如果这是内网 Astro 服务，临时处理可在服务端 .env 设置 "
                    "ASTRO_VERIFY_TLS=false 后重启；更安全做法是配置 "
                    "ASTRO_CA_BUNDLE=/容器内/astro-ca.pem。",
                    502,
                ) from exc
            raise AstroClientError(f"Astro request failed: {exc}", 502) from exc
        try:
            parsed = response.json()
        except ValueError as exc:  # pragma: no cover - defensive
            raise AstroClientError("Astro returned invalid JSON", 502) from exc
        if not isinstance(parsed, dict):
            raise AstroClientError("Astro response must be an object", 502)
        return parsed

    def _url(self, path: str) -> str:
        return f"{self.config.base_url.rstrip('/')}{path}"

    def _timestamp(self) -> int:
        import time

        return int(time.time() * 1000)

    def _nonce(self) -> str:
        import secrets

        return secrets.token_urlsafe(24)

    def _sign(self, timestamp: int, nonce: str, path: str, raw_body: str) -> str:
        import hashlib
        import hmac

        canonical_message = "\n".join(
            [str(timestamp), nonce, "POST", path, raw_body]
        )
        return hmac.new(
            self.config.api_key.encode("utf-8"),
            canonical_message.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()


def _is_ssl_certificate_error(exc: BaseException) -> bool:
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, ssl.SSLCertVerificationError):
            return True
        current = current.__cause__ or current.__context__
    message = str(exc).lower()
    return "certificate_verify_failed" in message or "certificate verify failed" in message
