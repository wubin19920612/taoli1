"""Session-scoped authorization and serialized writes to live Astro cards."""

import asyncio
import base64
import logging
import secrets
import sqlite3
import time
from collections import deque
from contextlib import asynccontextmanager, contextmanager, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal

from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import HTTPException
from fastapi.responses import JSONResponse
from starlette.datastructures import State

from app.db.repositories import MobileOpsRepository
from app.models.mobile import (
    CARD_PARAM_LABELS,
    CardControlUpdate,
    CardParamsResult,
    CardParamsUpdate,
    DeviceBinding,
    DeviceProof,
    UnlockCode,
)
from app.services.astro_card_core import (
    config_fingerprint,
    find_astro_update_mismatches,
    is_live_openable,
    normalize_astro_update_payload,
)
from app.services.astro_client import AstroClientError
from app.services.astro_thresholds import (
    canonical_pair_lock_key,
    parse_positive_decimal,
    parse_rate_multiply,
)
from app.services.mobile_summary import (
    AMOUNT_FIELDS,
    CONDITION_FIELDS,
    _compact_number,
    _param_values,
    card_params_version,
    condition,
    decimal_number,
    has_active_step_tiers,
    number,
    positive,
    ratio_mode,
    resolve_step_conditions,
    summary,
)

logger = logging.getLogger(__name__)
card_update_logger = logging.getLogger("astro_card_update")
FIELDS = {
    "status": ("status", "运行状态"),
    "disable_open": ("disableOpen", "禁止开仓"),
    "disable_close": ("disableClose", "禁止清仓"),
}
CONFLICT = "卡片已变化，请刷新"
SESSION_LOCKED = "会话已锁定，请重新解锁"
CONDITION_TOLERANCE = Decimal("1e-6")
AMOUNT_TOLERANCE = Decimal("1e-9")
PARAM_FIELDS = {**CONDITION_FIELDS, **AMOUNT_FIELDS, "leverage": "leverage"}


@dataclass(frozen=True)
class Challenge:
    session_hash: str
    device_id: str
    nonce: str
    expires_at: float


@dataclass(frozen=True)
class UnlockWindow:
    until: float
    method: str


def _public_key(encoded: str) -> ec.EllipticCurvePublicKey:
    key = serialization.load_der_public_key(base64.b64decode(encoded, validate=True))
    if not isinstance(key, ec.EllipticCurvePublicKey) or not isinstance(key.curve, ec.SECP256R1):
        raise UnsupportedAlgorithm("设备公钥必须使用 P-256")
    return key


def _verify_signature(public_key: str, proof: DeviceProof, nonce: str) -> bool:
    signature = proof.signature.get_secret_value()
    if len(signature) > 96:  # A DER P-256 signature is at most 72 bytes.
        return False
    message = f"astro-mobile-unlock\n{proof.challenge_id}\n{nonce}".encode()
    try:
        decoded = base64.b64decode(signature, validate=True)
        _public_key(public_key).verify(decoded, message, ec.ECDSA(hashes.SHA256()))
    except (ValueError, InvalidSignature, UnsupportedAlgorithm):
        return False
    return True


async def _latest_pair(client, card_id: str) -> dict:
    pairs = [p for p in await client.list_pairs() if p.get("id") == card_id]
    if not pairs:
        raise HTTPException(404, "找不到卡片")
    if len(pairs) != 1 or not isinstance(pairs[0].get("name"), str) or not pairs[0]["name"].strip():
        raise HTTPException(409, CONFLICT)
    return pairs[0]


async def _recheck_latest_pair(client, card_id: str) -> tuple[dict | None, str]:
    """写后强制无缓存只读回查（短超时 2s，绝不重试写入）。"""
    try:
        pairs = await asyncio.wait_for(client.list_pairs(), timeout=2.0)
    except asyncio.CancelledError:
        raise
    except Exception:
        return None, "回查请求失败或超时"
    matches = [p for p in pairs if p.get("id") == card_id]
    if len(matches) == 0:
        return None, "远端未找到目标卡片"
    if len(matches) > 1:
        return None, "远端出现重复卡片 ID"
    return matches[0], ""


def _param_matches(key, current, requested) -> bool:
    if current is None or requested is None:
        return current is requested
    tolerance = CONDITION_TOLERANCE if key in CONDITION_FIELDS else AMOUNT_TOLERANCE
    return abs(Decimal(str(current)) - Decimal(str(requested))) <= tolerance


def _encode_param(pair, key, value, max_leverage) -> str:
    label = CARD_PARAM_LABELS[key]
    if key in CONDITION_FIELDS:
        if not -50 <= value <= 50:
            raise HTTPException(422, f"{label}必须在 -50% 至 50% 之间")
        pct = Decimal(str(value))
        if ratio_mode(pair):
            ref = parse_positive_decimal(pair.get("regressionValue"))
            if ref is None:
                raise HTTPException(422, "比值卡缺少基准，请在网页改")
            mult = parse_rate_multiply(pair.get("rateMultiply"))
            if mult is None:
                raise HTTPException(422, "比值卡倍率无效，请在网页改")
            raw = ref * (Decimal(200) - pct) / (Decimal(200) + pct) / mult
        else:
            raw = pct / 100
        field = CONDITION_FIELDS[key]
        encoded = _compact_number(raw)
        if not _param_matches(key, condition(dict(pair, **{field: encoded}), field), value):
            raise HTTPException(422, f"{label}换算误差过大，请在网页改")
        return encoded
    if key == "leverage":
        if not 1 <= value <= max_leverage or int(value) != value:
            raise HTTPException(422, f"杠杆必须是 1 至 {max_leverage} 的整数")
        return str(int(value))
    if number(value) is None:
        raise HTTPException(422, f"{label}必须是有限数字")
    return _compact_number(value)


def _reject_step_condition_changes(pair: dict, changes: dict) -> None:
    if "open_condition_pct" in changes and has_active_step_tiers(pair, "stepOpen"):
        raise HTTPException(422, "当前卡片已启用梯度开仓（stepOpen），请在 Astro 后台调整梯档")
    if "close_condition_pct" in changes and has_active_step_tiers(pair, "stepClose"):
        raise HTTPException(422, "当前卡片已启用梯度清仓（stepClose），请在 Astro 后台调整梯档")


def _check_spread_order(pair: dict, changes: dict) -> None:
    qty_a = abs(number(pair.get("aExPosition")) or 0.0)
    qty_b = abs(number(pair.get("bExPosition")) or 0.0)
    avg_a = positive(pair.get("avgOpenAExPrice"))
    avg_b = positive(pair.get("avgOpenBExPrice"))
    cur_ntl = max(qty_a * avg_a if avg_a is not None else 0.0, qty_b * avg_b if avg_b is not None else 0.0)
    step_info = resolve_step_conditions(pair, cur_ntl)
    opening = (
        changes["open_condition_pct"]
        if "open_condition_pct" in changes
        else (
            step_info["open_pct"]
            if step_info["has_step_open"]
            else condition(pair, CONDITION_FIELDS["open_condition_pct"])
        )
    )
    closing = (
        changes["close_condition_pct"]
        if "close_condition_pct" in changes
        else (
            step_info["close_pct"]
            if step_info["has_step_close"]
            else condition(pair, CONDITION_FIELDS["close_condition_pct"])
        )
    )
    if (opening is not None and abs(opening) < 100 and closing is not None and abs(closing) < 100
            and opening <= closing):
        raise HTTPException(422, "开仓条件必须大于清仓条件")


def _validate_final_params(pair, changes):
    _check_spread_order(pair, changes)
    amounts = {key: decimal_number(changes.get(key, pair.get(field))) for key, field in AMOUNT_FIELDS.items()}
    for key, value in amounts.items():
        if value is not None and value <= 0:
            raise HTTPException(422, f"{CARD_PARAM_LABELS[key]}必须大于 0")
    # 单次下单金额大于最大持仓在 Astro 里是常态（默认 20000，按剩余额度截断），不校验
    maximum, minimum = amounts["max_notional"], amounts["min_notional"]
    if maximum is not None and minimum is not None and minimum > maximum:
        raise HTTPException(422, f"{CARD_PARAM_LABELS['min_notional']}不能大于最大持仓")


def _prepare_params(pair: dict, current: dict, change: CardParamsUpdate, max_leverage: int):
    _reject_step_condition_changes(pair, change.changes)
    updates, changed = {}, []
    for key, value in change.changes.items():
        field = PARAM_FIELDS[key]
        encoded = _encode_param(pair, key, value, max_leverage)
        if key in CONDITION_FIELDS:
            unchanged = _param_matches(key, current[key], value)
        else:
            unchanged = current[key] is not None and Decimal(encoded) in (
                Decimal(str(current[key])), decimal_number(pair.get(field)),
            )
        if not unchanged:
            updates[field] = encoded
            changed.append(key)
    updated = dict(pair, **updates)
    _validate_final_params(pair, change.changes)
    _validate_final_params(updated, {})
    return updated, changed


def _notice_percent(value):
    if value is None:
        return "不自动"
    whole, fraction = f"{value:.6f}".split(".")
    return f"{whole}.{fraction.rstrip('0').ljust(2, '0')}%"


def _param_notice(current, changes, changed):
    audit, parts = [], []
    for key in changed:
        old, new = current[key], changes[key]
        before = _compact_number(old) if old is not None else "null"
        after = _compact_number(new)
        audit.append(f"{key}:{before}→{after}")
        if key in CONDITION_FIELDS:
            transition = f"{_notice_percent(old)} → {_notice_percent(new)}"
        else:
            unit = "倍" if key == "leverage" else "U"
            transition = f"{before if old is not None else '未设置'} → {after} {unit}"
        parts.append(f"{CARD_PARAM_LABELS[key]} {transition}")
    return ",".join(audit), "；".join(parts) + "（手机）"


class MobileCardControl:
    def __init__(self, repo: MobileOpsRepository, state: State):
        self.repo = repo
        self.state = state
        self._challenges: dict[str, Challenge] = {}
        self._windows: dict[str, UnlockWindow] = {}
        self._attempts: dict[str, deque[float]] = {}
        self._kill_attempts: dict[str, deque[float]] = {}
        self._lock_attempts: dict[str, deque[float]] = {}
        self._switch_lock = asyncio.Lock()
        self._unlock_generation = 0
        self._session_generations: dict[str, int] = {}
        self._session_gen_seq: int = 0
        self._session_inflight: dict[str, int] = {}

    async def switch_status(self) -> dict:
        try:
            runtime, changed_at, changed_by = await self.repo.runtime_switch()
        except Exception:
            logger.warning("无法读取手机改卡运行时开关，按关闭处理", exc_info=True)
            runtime, changed_at, changed_by = False, None, None
        settings = self.state.settings
        env = settings.mobile_card_control_enabled is True
        dry_run = settings.astro_dry_run_only
        return {"env_enabled": env, "dry_run": dry_run, "runtime_enabled": runtime,
                "effective": env and dry_run is False and runtime, "changed_at": changed_at,
                "changed_by": changed_by}

    async def control_enabled(self) -> bool:
        return (await self.switch_status())["effective"]

    async def set_runtime_switch(self, enabled: bool, source: str) -> dict:
        from app.runtime.cache_epochs import astro_cards_write_guard

        with astro_cards_write_guard():
            return await self._set_runtime_switch_inner(enabled, source)

    async def _set_runtime_switch_inner(self, enabled: bool, source: str) -> dict:
        if source == "web":
            title = "手机改卡已在网页重新打开" if enabled else "手机改卡已在网页停用"
        else:
            title = "手机改卡已紧急停用"
        async with self._switch_lock:
            now = time.time()
            body = f"来源：{source}，时间：{datetime.fromtimestamp(now, UTC).isoformat(timespec='seconds')}"
            try:
                changed = await self.repo.change_runtime_switch(enabled, now, source, title, body)
            except (sqlite3.Error, ValueError):
                raise HTTPException(503, "手机改卡开关保存失败") from None
            if changed and not enabled:
                self._unlock_generation += 1
                self._windows.clear()
            status = await self.switch_status()
        if not enabled:
            web_ctrl = getattr(self.state, "web_astro_card_service", None)
            if web_ctrl is not None:
                await web_ctrl.force_readonly(source=f"mobile_kill:{source}")
        if changed:
            try:
                await self.state.mobile_push.send_urgent(
                    kind="card_control", title=title, body=body, card_id="", card_name="",
                )
            except Exception:
                logger.warning("手机改卡开关已更新，紧急推送失败")
        return status

    async def kill(self, session: str, browser: str):
        self._admit_attempt(self._kill_attempts, session, 10)
        await self.set_runtime_switch(False, f"mobile:{browser}")
        return {"enabled": False}

    @contextmanager
    def session_operation(self, session: str):
        # 首次等待前固定代次，最后一个在途请求结束后才允许回收。
        self._session_inflight[session] = self._session_inflight.get(session, 0) + 1
        try:
            yield self._session_generations.get(session, 0)
        finally:
            self._session_inflight[session] -= 1
            if self._session_inflight[session] == 0:
                del self._session_inflight[session]

    def _check_session_generation(self, session: str, session_gen: int) -> None:
        if session_gen != self._session_generations.get(session, 0):
            raise HTTPException(409, SESSION_LOCKED)

    async def lock(self, session: str) -> dict:
        async with self._switch_lock:
            now = time.time()
            had_window = self._window(session, now) is not None
            if (not had_window
                    and self._session_inflight.get(session, 0) == 0
                    and not any(
                        challenge.session_hash == session and challenge.expires_at > now
                        for challenge in self._challenges.values()
                    )):
                self._admit_attempt(self._lock_attempts, session, 30)
            self._session_gen_seq += 1
            self._session_generations[session] = self._session_gen_seq
            self._windows.pop(session, None)
            self._challenges = {k: c for k, c in self._challenges.items() if c.session_hash != session}
            if len(self._session_generations) > 256:
                challenge_sessions = {c.session_hash for c in self._challenges.values()}
                self._session_generations = {
                    s: gen for s, gen in self._session_generations.items()
                    if (s == session or s in self._windows or s in challenge_sessions
                        or self._session_inflight.get(s, 0) > 0)
                }
            card_update_logger.info("astro_card_lock had_window=%s", had_window)
        return {"ok": True, "locked": True, "unlocked_until": None, "server_now": now}

    def _window(self, session: str, now: float) -> UnlockWindow | None:
        window = self._windows.get(session)
        if window is not None and window.until <= now:
            del self._windows[session]
            return None
        return window

    def require_unlock(self, session: str) -> str:
        window = self._window(session, time.time())
        if window is None:
            raise HTTPException(403, "请先解锁")
        return window.method

    async def draft_create_require_unlock(self) -> bool:
        """缺省 False（免二次验证仅限空仓暂停卡）；读取异常 Fail-Closed 回退 True。"""
        try:
            return await self.repo.draft_create_require_unlock()
        except Exception:
            logger.warning("无法读取建暂停卡二次验证开关，按 Fail-Closed 要求解锁处理", exc_info=True)
            return True

    async def status(self, session: str) -> dict:
        switch = await self.switch_status()
        enabled = switch["effective"]
        unlock_minutes = await self.repo.unlock_minutes()
        draft_require_unlock = await self.draft_create_require_unlock()
        devices = await self.repo.devices()
        now = time.time()
        window = self._window(session, now) if enabled else None
        return {"enabled": enabled, "env_enabled": switch["env_enabled"], "runtime_enabled": switch["runtime_enabled"],
                "changed_at": switch["changed_at"], "changed_by": switch["changed_by"],
                "unlocked_until": window.until if window else None,
                "unlock_minutes": unlock_minutes,
                "draft_create_require_unlock": draft_require_unlock,
                "devices": devices,
                "max_leverage": self.state.settings.mobile_max_leverage, "supports_session_lock": True,
                "server_now": now}

    async def _verify_factor(self, ip: str, *, code: UnlockCode | None = None, signature_valid: bool = False):
        totp = (self.state.settings.dashboard_totp_secret, code.code.get_secret_value()) if code else None
        result = await self.state.auth_store.verify_mobile_factor(
            ip=ip, now=time.time(), totp=totp, signature_valid=signature_valid,
        )
        if result in ("locked", "new_lock"):
            raise HTTPException(429, "验证失败次数过多，请稍后再试")
        if result != "verified":
            raise HTTPException(401, "验证码或设备验证失败")

    async def bind(self, ip: str, payload: DeviceBinding) -> dict:
        try:
            _public_key(payload.public_key)
        except (ValueError, UnsupportedAlgorithm):
            raise HTTPException(422, "设备公钥无效，请使用 P-256 公钥") from None
        await self._verify_factor(ip, code=payload)
        device_id = secrets.token_urlsafe(16)
        if not await self.repo.add_device(device_id, payload.public_key, payload.label, time.time()):
            raise HTTPException(409, "绑定设备已达三台上限")
        return {"device_id": device_id}

    async def revoke(self, session: str, device_id: str):
        self.require_unlock(session)
        if not await self.repo.revoke_device(device_id, time.time()):
            raise HTTPException(404, "设备不存在或已吊销")

    async def challenge(self, session: str, device_id: str, *, session_gen: int | None = None) -> dict:
        operation = self.session_operation(session) if session_gen is None else nullcontext(session_gen)
        with operation as generation:
            key = await self.repo.active_public_key(device_id)
            async with self._switch_lock:
                self._check_session_generation(session, generation)
                if key is None:
                    raise HTTPException(404, "设备不存在或已吊销")
                now = time.time()
                self._challenges = {k: c for k, c in self._challenges.items() if c.expires_at > now}
                if len(self._challenges) >= 100:
                    del self._challenges[next(iter(self._challenges))]
                challenge_id = secrets.token_urlsafe(16)
                nonce = base64.b64encode(secrets.token_bytes(32)).decode("ascii")
                self._challenges[challenge_id] = Challenge(session, device_id, nonce, now + 60)
                return {"challenge_id": challenge_id, "nonce": nonce, "expires_at": now + 60}

    def consume_challenge(self, challenge_id: str) -> Challenge | None:
        return self._challenges.pop(challenge_id, None)

    async def _device_proof_valid(self, session: str, proof: DeviceProof) -> bool:
        # Consume before any await, including failed, cross-session and locked-IP attempts.
        challenge = self.consume_challenge(proof.challenge_id)
        if not challenge or challenge.session_hash != session or challenge.device_id != proof.device_id:
            return False
        key = await self.repo.active_public_key(proof.device_id)
        return key is not None and challenge.expires_at > time.time() and _verify_signature(key, proof, challenge.nonce)

    async def unlock(
        self, session: str, ip: str, proof: UnlockCode | DeviceProof, *, session_gen: int | None = None,
    ) -> dict:
        operation = self.session_operation(session) if session_gen is None else nullcontext(session_gen)
        with operation as generation:
            self._check_session_generation(session, generation)
            global_gen = self._unlock_generation
            if isinstance(proof, DeviceProof):
                valid = await self._device_proof_valid(session, proof)
                await self._verify_factor(ip, signature_valid=valid)
                method = "设备签名"
            else:
                await self._verify_factor(ip, code=proof)
                method = "验证码"
            minutes = await self.repo.unlock_minutes()
            async with self._switch_lock:
                if global_gen != self._unlock_generation or not await self.control_enabled():
                    raise HTTPException(503, "手机改卡未启用")
                self._check_session_generation(session, generation)
                now = time.time()
                self._windows = {s: w for s, w in self._windows.items() if w.until > now}
                until = now + minutes * 60
                self._windows[session] = UnlockWindow(until, method)
        return {"unlocked_until": until, "server_now": now}

    def _admit_attempt(self, sessions: dict[str, deque[float]], session: str, limit: int):
        now = time.time()
        cutoff = now - 60
        for expired in [s for s, times in sessions.items() if times[-1] <= cutoff]:
            del sessions[expired]
        attempts = sessions.setdefault(session, deque())
        while attempts and attempts[0] <= cutoff:
            attempts.popleft()
        if len(attempts) >= limit:
            raise HTTPException(429, f"每分钟最多操作{limit}次，请稍后再试")
        attempts.append(now)

    def _control_method(self, session: str, change: CardControlUpdate | CardParamsUpdate) -> str:
        if (isinstance(change, CardControlUpdate) and change.field == "disable_open"
                and change.expected is False and change.value is True):
            return "免解锁"
        return self.require_unlock(session)

    async def _record_change(self, card_id: str, name: str, title: str, body: str) -> bool:
        try:
            await self.state.mobile_alert_repo.record(
                kind="card_control", title=title, body=body, level="urgent", card_name=name,
            )
        except (sqlite3.Error, ValueError):  # aiosqlite raises ValueError for a closed connection.
            logger.error("手机改卡成功，提醒记录写入失败 card_id=%s", card_id)
            return False
        return True

    async def _write_method(self, session, change):
        if not await self.control_enabled():
            raise HTTPException(503, "手机改卡未启用")
        return self._control_method(session, change)

    @asynccontextmanager
    async def _locked_card(self, session: str, change: CardControlUpdate | CardParamsUpdate):
        self._admit_attempt(self._attempts, session, 20)
        self._control_method(session, change)
        client, service = self.state.astro_client, self.state.astro_alert_service
        if service is None or not hasattr(service, "pair_lock"):
            raise HTTPException(503, "Astro 卡片锁未就绪")
        try:
            # The request has only the ID. Discover its lock name, then discard that snapshot.
            initial_pair = await _latest_pair(client, change.card_id)
            name = initial_pair["name"]
            lock_key = canonical_pair_lock_key(initial_pair)
            async with service.pair_lock(lock_key):
                pair = await _latest_pair(client, change.card_id)
                method = await self._write_method(session, change)
                if canonical_pair_lock_key(pair) != lock_key or pair["name"] != name:
                    raise HTTPException(409, CONFLICT)
                yield client, pair, method
        except AstroClientError as exc:
            logger.warning("Astro 拒绝修改（HTTP %s）: %s", exc.status_code, exc.message)
            raise HTTPException(exc.status_code, f"Astro 拒绝修改（HTTP {exc.status_code}）") from None

    async def _notify_change(self, card_id, name, title, body, recorded):
        # FCM may take seconds. Release the shared Astro write lock before sending.
        try:
            await self.state.mobile_push.send_urgent(
                kind="card_control", title=title, body=body, card_id=card_id, card_name=name,
            )
        except Exception:  # noqa: BLE001 - a notification failure must preserve the confirmed write.
            logger.warning("手机改卡成功，紧急推送失败 card_id=%s", card_id)
        if not recorded:
            raise HTTPException(503, "卡片已修改，提醒记录写入失败，请刷新")

    async def _record_and_notify_anomaly(self, card_id: str, name: str, title: str, body: str) -> None:
        """写后回查失败或静默回退时，在锁外补发明确标注异常（绝非假成功）的告警留档与急推，并标记触碰便于网页端刷新。"""
        web_svc = getattr(self.state, "web_astro_card_service", None)
        if web_svc is not None and hasattr(web_svc, "record_mobile_touch"):
            web_svc.record_mobile_touch(card_id, "anomaly")
        try:
            await self.state.mobile_alert_repo.record(
                kind="card_control", title=title, body=body, level="urgent", card_name=name,
            )
        except Exception:  # noqa: BLE001 - 不覆盖 409/502 异常响应
            logger.warning("手机改卡异常留档写入失败 card_id=%s", card_id, exc_info=True)
        try:
            await self.state.mobile_push.send_urgent(
                kind="card_control", title=title, body=body, card_id=card_id, card_name=name,
            )
        except Exception:  # noqa: BLE001
            logger.warning("手机改卡异常急推失败 card_id=%s", card_id, exc_info=True)

    async def control(self, session: str, change: CardControlUpdate, request=None) -> dict | JSONResponse:
        from app.runtime.cache_epochs import astro_cards_write_guard

        with astro_cards_write_guard():
            return await self._control_inner(session, change, request=request)

    async def _control_inner(self, session: str, change: CardControlUpdate, request=None) -> dict | JSONResponse:
        field, label = FIELDS[change.field]
        result = {"ok": True, "card_id": change.card_id, "field": change.field, "value": change.value}
        anomaly_response: JSONResponse | None = None
        anomaly_notice: tuple[str, str, str] | None = None
        async with self._locked_card(session, change) as (client, pair, method):
            if pair.get(field) is not change.expected:
                raise HTTPException(409, CONFLICT)
            if change.expected is change.value:
                return dict(result, changed=False)
            updated = dict(pair, **{field: change.value})
            if is_live_openable(updated) and (not is_live_openable(pair)):
                _check_spread_order(updated, {})
                gate_mon = getattr(self.state, "astro_card_gate_monitor", None)
                if gate_mon is not None and callable(getattr(gate_mon, "check_card_open_admission", None)):
                    from app.services.astro_card_gate_monitor import infer_leg_quote_ccy

                    admitted, adm_issues = gate_mon.check_card_open_admission(
                        card_id=str(updated.get("id") or change.card_id),
                        wants_auto_open=True,
                        card_leverage=max(1, int(float(updated.get("leverage") or 1))),
                        max_trade_usdt=float(updated.get("maxTradeUSDT") or 0.0),
                        buy_exchange=str(updated.get("buyEx") or ""),
                        sell_exchange=str(updated.get("sellEx") or ""),
                        pair_type=str(updated.get("type") or "FF"),
                        buy_quote_ccy=infer_leg_quote_ccy(str(updated.get("buyEx") or ""), str(updated.get("aSymbol") or "")),
                        sell_quote_ccy=infer_leg_quote_ccy(str(updated.get("sellEx") or ""), str(updated.get("bSymbol") or "")),
                    )
                    if not admitted:
                        hard_iss = next((i for i in adm_issues if getattr(i, "severity", "") == "blocked"), adm_issues[0])
                        raise HTTPException(
                            409,
                            f"Huice v2.3 母池/净空准入拦截：[{hard_iss.code}] {hard_iss.detail}",
                        )
            await client.update_pair(normalize_astro_update_payload(updated))
            remote_pair, recheck_err = await _recheck_latest_pair(client, change.card_id)
            if remote_pair is None:
                card_update_logger.warning(
                    "astro_card_control_recheck_failed card_id=%s err=%s", change.card_id, recheck_err,
                )
                detail = f"Astro 返回成功但写后回查失败（{recheck_err}），请刷新核实真实状态"
                anomaly_notice = (
                    pair["name"],
                    f"⚠️ 手机改卡结果未明：{pair['name']}",
                    f"{label}写后回查失败（{recheck_err}），切勿盲重试，请核实真实状态（验证方式：{method}）",
                )
                anomaly_response = JSONResponse(
                    status_code=502,
                    content={"detail": detail, "code": "WRITE_OUTCOME_UNKNOWN"},
                )
            else:
                mismatches = find_astro_update_mismatches(updated, remote_pair, target_keys=(field,))
                if mismatches:
                    mismatch_text = "；".join(mismatches)
                    detail = f"Astro 接口返回成功但配置未生效或被上游改写：{mismatch_text}，请前往 Astro 后台核查"
                    card_update_logger.warning(
                        "astro_card_silent_revert pair=%s card_id=%s field=%s detail=%s",
                        pair["name"], change.card_id, change.field, mismatch_text,
                    )
                    payload_out: dict = {
                        "detail": detail,
                        "code": "ASTRO_SILENT_REVERT",
                        "actual_status": remote_pair.get("status"),
                        "actual_disable_open": remote_pair.get("disableOpen"),
                        "actual_disable_close": remote_pair.get("disableClose"),
                    }
                    if request is not None:
                        try:
                            remote_card, = (await summary(request, [remote_pair])).cards
                            payload_out["card"] = remote_card.model_dump(mode="json")
                        except Exception:
                            logger.warning("手机控卡静默回退快照构建失败", exc_info=True)
                    card_name = remote_pair.get("name") or pair["name"]
                    anomaly_notice = (
                        card_name,
                        f"⚠️ 手机改卡未生效/被上游改写：{card_name}",
                        f"{mismatch_text}，请前往 Astro 后台核查（验证方式：{method}）",
                    )
                    anomaly_response = JSONResponse(status_code=409, content=payload_out)
                else:
                    web_svc = getattr(self.state, "web_astro_card_service", None)
                    if web_svc is not None and hasattr(web_svc, "record_mobile_touch"):
                        web_svc.record_mobile_touch(change.card_id, "control")
                    name = remote_pair.get("name") or pair["name"]
                    card_update_logger.info(
                        "astro_card_update pair=%s field=%s before=%s after=%s auth=%s",
                        name, change.field, change.expected, change.value, method,
                    )
                    on, off = ("运行", "暂停") if change.field == "status" else ("开", "关")
                    transition = f"{off}→{on}" if change.value else f"{on}→{off}"
                    title, body = f"手机修改：{name} {label} {transition}", f"验证方式：{method}"
                    recorded = await self._record_change(change.card_id, name, title, body)
        if anomaly_response is not None:
            if anomaly_notice is not None:
                await self._record_and_notify_anomaly(change.card_id, *anomaly_notice)
            return anomaly_response
        await self._notify_change(change.card_id, name, title, body, recorded)
        return dict(result, changed=True)

    async def update_params(
        self, request, session: str, change: CardParamsUpdate,
    ) -> CardParamsResult | JSONResponse:
        from app.runtime.cache_epochs import astro_cards_write_guard

        with astro_cards_write_guard():
            return await self._update_params_inner(request, session, change)

    async def _update_params_inner(
        self, request, session: str, change: CardParamsUpdate,
    ) -> CardParamsResult | JSONResponse:
        anomaly_response: JSONResponse | None = None
        anomaly_notice: tuple[str, str, str] | None = None
        async with self._locked_card(session, change) as (client, pair, _):
            _reject_step_condition_changes(pair, change.changes)
            current = _param_values(pair)
            current_version = card_params_version(pair)
            expected_changed = any(not _param_matches(key, current[key], old) for key, old in change.expected.items())
            version_changed = change.params_version is not None and change.params_version != current_version
            if expected_changed or version_changed:
                try:
                    current_card, = (await summary(request, [pair])).cards
                    return JSONResponse(status_code=409, content={
                        "detail": CONFLICT,
                        "card": current_card.model_dump(mode="json"),
                        "params_version": current_version,
                    })
                except Exception:
                    logger.warning("手机改卡冲突快照构建失败，降级返回 409", exc_info=True)
                    raise HTTPException(409, CONFLICT) from None
            updated, changed = _prepare_params(pair, current, change, self.state.settings.mobile_max_leverage)
            card, = (await summary(request, [updated])).cards
            result = CardParamsResult(card_id=change.card_id, changed=changed, card=card)
            method = await self._write_method(session, change)
            if not changed:
                return result
            # Huice v2.3 m07 [P0]: 手机端改参在可开仓态扩仓或升杠杆时强制走母池/8所净空 409 硬锁
            if is_live_openable(updated):
                old_max_u = float(pair.get("maxTradeUSDT") or 0.0)
                new_max_u = float(updated.get("maxTradeUSDT") or 0.0)
                old_lev = max(1, int(float(pair.get("leverage") or 1)))
                new_lev = max(1, int(float(updated.get("leverage") or 1)))
                if new_max_u > old_max_u + 1e-6 or new_lev > old_lev:
                    gate_mon = getattr(self.state, "astro_card_gate_monitor", None)
                    if gate_mon is not None and callable(getattr(gate_mon, "check_card_open_admission", None)):
                        from app.services.astro_card_gate_monitor import infer_leg_quote_ccy

                        admitted, adm_issues = gate_mon.check_card_open_admission(
                            card_id=str(updated.get("id") or change.card_id),
                            wants_auto_open=True,
                            card_leverage=new_lev,
                            max_trade_usdt=max(0.0, new_max_u),
                            buy_exchange=str(updated.get("buyEx") or ""),
                            sell_exchange=str(updated.get("sellEx") or ""),
                            pair_type=str(updated.get("type") or "FF"),
                            buy_quote_ccy=infer_leg_quote_ccy(str(updated.get("buyEx") or ""), str(updated.get("aSymbol") or "")),
                            sell_quote_ccy=infer_leg_quote_ccy(str(updated.get("sellEx") or ""), str(updated.get("bSymbol") or "")),
                        )
                        if not admitted:
                            hard_iss = next((i for i in adm_issues if getattr(i, "severity", "") == "blocked"), adm_issues[0])
                            raise HTTPException(
                                409,
                                f"Huice v2.3 母池/净空准入拦截：[{hard_iss.code}] {hard_iss.detail}",
                            )
            name = pair["name"]
            title = f"{name} 参数已修改"
            audit, body = _param_notice(current, change.changes, changed)
            await client.update_pair(normalize_astro_update_payload(updated))
            remote_pair, recheck_err = await _recheck_latest_pair(client, change.card_id)
            if remote_pair is None:
                card_update_logger.warning(
                    "astro_card_params_recheck_failed card_id=%s err=%s", change.card_id, recheck_err,
                )
                detail = f"Astro 返回成功但写后回查失败（{recheck_err}），请刷新核实真实状态"
                anomaly_notice = (
                    name,
                    f"⚠️ 手机改参结果未明：{name}",
                    f"写后回查失败（{recheck_err}），切勿盲重试，请核实真实状态（目标：{body}）",
                )
                anomaly_response = JSONResponse(
                    status_code=502,
                    content={"detail": detail, "code": "WRITE_OUTCOME_UNKNOWN"},
                )
            else:
                target_keys = [PARAM_FIELDS[k] for k in changed if k in PARAM_FIELDS]
                mismatches = find_astro_update_mismatches(updated, remote_pair, target_keys=target_keys)
                if mismatches:
                    mismatch_text = "；".join(mismatches)
                    detail = f"Astro 接口返回成功但参数未生效或被上游改写：{mismatch_text}，请前往 Astro 后台核查"
                    card_update_logger.warning(
                        "astro_card_params_silent_revert pair=%s card_id=%s detail=%s",
                        " ".join(name.splitlines()), change.card_id, mismatch_text,
                    )
                    payload_out: dict = {
                        "detail": detail,
                        "code": "ASTRO_SILENT_REVERT",
                        "actual_status": remote_pair.get("status"),
                        "actual_disable_open": remote_pair.get("disableOpen"),
                        "actual_disable_close": remote_pair.get("disableClose"),
                    }
                    try:
                        remote_card, = (await summary(request, [remote_pair])).cards
                        payload_out["card"] = remote_card.model_dump(mode="json")
                        payload_out["params_version"] = card_params_version(remote_pair)
                    except Exception:
                        logger.warning("手机改参静默回退快照构建失败", exc_info=True)
                    anomaly_notice = (
                        name,
                        f"⚠️ 手机改参未生效/被上游改写：{name}",
                        f"{mismatch_text}，请前往 Astro 后台核查",
                    )
                    anomaly_response = JSONResponse(status_code=409, content=payload_out)
                else:
                    web_svc = getattr(self.state, "web_astro_card_service", None)
                    if web_svc is not None and hasattr(web_svc, "record_mobile_touch"):
                        web_svc.record_mobile_touch(change.card_id, "params")
                    try:
                        remote_projected_card, = (await summary(request, [remote_pair])).cards
                        result = CardParamsResult(card_id=change.card_id, changed=changed, card=remote_projected_card)
                    except Exception:
                        logger.warning("手机改参写后快照构建失败，回退写前投影并继续记录审计", exc_info=True)
                    card_update_logger.info("astro_card_params pair=%s changes=%s auth=%s", " ".join(name.splitlines()), audit, method)
                    recorded = await self._record_change(change.card_id, name, title, body)
        if anomaly_response is not None:
            if anomaly_notice is not None:
                await self._record_and_notify_anomaly(change.card_id, *anomaly_notice)
            return anomaly_response
        await self._notify_change(change.card_id, name, title, body, recorded)
        return result
