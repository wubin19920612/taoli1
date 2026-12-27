"""7 路交易所纯 httpx 只读保证金与强平快照采样器（严禁导入 ccxt）。

覆盖：
1. gate_crossex (Gate CrossEx 跨所保证金账户)
2. binance (U 本位永续 /fapi/v2/account + /fapi/v3/positionRisk)
3. okx (/api/v5/account/balance + /api/v5/account/positions 全品种不限死 SWAP)
4. bybit (v5 UNIFIED/CONTRACT 钱包 + linear USDT/USDC 持仓)
5. bitget (UTA v3 优先，自动探测回退 Classic v2)
6. gate (原生合约 /futures/usdt/accounts + 统一账户 /unified/accounts 自动探测)
7. hyperliquid (公开 clearinghouseState，绝不调用 metaAndAssetCtxs)

硬约束：
- 零 ccxt 导入；
- 复用调用方传入的单池共享 httpx.AsyncClient（超时 6.0s）；
- 解析后立即丢弃原始 JSON，仅保留轻量 dataclass(slots=True) 快照；
- 所有错误文案与日志严禁泄露 API Key / Secret / Passphrase / 签名。
"""
from __future__ import annotations

import asyncio
import base64
from collections.abc import Callable
from datetime import UTC, datetime
import hashlib
import hmac
import logging
from math import isfinite
import time
from typing import Any
from urllib.parse import urlencode

import httpx

from app.exchanges.base import parse_float
from app.models.account_connection import AccountConnectionSecretPayload
from app.services.liq_stress_model import (
    AccountMarginSnapshot,
    AccountSpotHolding,
    VenuePositionRisk,
    compute_liq_dist_pct,
    extract_canonical_base_and_multiplier,
)

logger = logging.getLogger(__name__)

GATE_API_BASE = "https://api.gateio.ws/api/v4"
BINANCE_FAPI_BASE = "https://fapi.binance.com"
OKX_API_BASE = "https://www.okx.com"
BYBIT_API_BASE = "https://api.bybit.com"
BITGET_API_BASE = "https://api.bitget.com"
HYPERLIQUID_INFO_URL = "https://api.hyperliquid.xyz/info"

STABLE_COINS = frozenset({"USDT", "USDC", "USD", "BUSD", "FDUSD", "TUSD", "DAI", "USDE"})
SPOT_HOLDING_MIN_USD = 50.0
SPOT_HOLDING_MAX_ENTRIES = 32
DEFAULT_REQUEST_TIMEOUT = 6.0

_CROSSEX_SUB_EXCHANGE_MAP = {
    "BINANCE": "binance",
    "OKX": "okx",
    "BYBIT": "bybit",
    "GATE": "gate",
    "BITGET": "bitget",
    "HYPERLIQUID": "hyperliquid",
    "HL": "hyperliquid",
    "ASTER": "aster",
    "LIGHTER": "lighter",
    "RH_LIGHTER": "rh-lighter",
    "RH-LIGHTER": "rh-lighter",
}
_BYBIT_AUTH_CODES = frozenset({"10003", "10004", "10005", "10010", "33004"})
_BYBIT_RATE_LIMIT_CODES = frozenset({"10006", "10018"})
_BITGET_AUTH_CODES = frozenset({
    "40001", "40002", "40003", "40004", "40005", "40006", "40007", "40008",
    "40009", "40010", "40011", "40012", "40013", "40014", "40037", "40038", "40099",
})
_BITGET_RATE_LIMIT_CODES = frozenset({"42999", "40015"})
_BYBIT_SERVER_CODES = frozenset({"10002", "10016", "10017"})
_BINANCE_AUTH_CODES = frozenset({-2014, -2015, -1022})
_BINANCE_PM_CODES = frozenset({-4164, -5000, -4067})

PriceLookupFn = Callable[[str], float | None]
HlMarkLookupFn = Callable[[str, str], float | None]


def _f(value: Any) -> float | None:
    parsed = parse_float(value)
    if parsed is None or not isfinite(parsed):
        return None
    return float(parsed)


def _pos_f(value: Any) -> float | None:
    parsed = _f(value)
    return parsed if parsed is not None and parsed > 0.0 else None


def _nonneg_f(value: Any) -> float | None:
    parsed = _f(value)
    return parsed if parsed is not None and parsed >= 0.0 else None


def _ratio_to_usage_pct(mm: float | None, equity: float | None) -> float | None:
    if mm is None:
        return None
    if mm <= 0.0:
        return 0.0
    if equity is None:
        return None
    if equity <= 0.0:
        return 100.0
    return round(mm / equity * 100.0, 2)


def _error_snapshot(
    connection_id: str,
    exchange: str,
    account_label: str,
    *,
    status: str = "error",
    error_message: str = "",
    dex: str | None = None,
    account_mode: str = "",
    now_ts: float | None = None,
    now_mono: float | None = None,
) -> tuple[AccountMarginSnapshot, list[VenuePositionRisk]]:
    ts = time.time() if now_ts is None else now_ts
    mono = time.monotonic() if now_mono is None else now_mono
    return (
        AccountMarginSnapshot(
            connection_id=connection_id,
            exchange=exchange,
            account_label=account_label,
            dex=dex,
            account_mode=account_mode,
            status=status,
            error_message=error_message,
            fetched_at=ts,
            fetched_mono=mono,
        ),
        [],
    )


def gate_v4_sign_headers(
    api_key: str,
    api_secret: str,
    method: str,
    full_path: str,
    query: str = "",
    body: bytes = b"",
    *,
    timestamp: str | None = None,
) -> dict[str, str]:
    """Gate API v4 HMAC-SHA512 轻签名头（复刻 gate_twap 协议）。"""
    ts = timestamp if timestamp is not None else str(int(time.time()))
    body_hash = hashlib.sha512(body).hexdigest()
    payload = "\n".join([method.upper(), full_path, query, body_hash, ts])
    signature = hmac.new(
        api_secret.encode("utf-8"),
        payload.encode("utf-8"),
        hashlib.sha512,
    ).hexdigest()
    return {
        "Accept": "application/json",
        "KEY": api_key,
        "Timestamp": ts,
        "SIGN": signature,
    }


def _okx_sign_headers(
    creds: AccountConnectionSecretPayload,
    method: str,
    request_path: str,
    *,
    now_dt: datetime | None = None,
) -> dict[str, str]:
    ts = (now_dt or datetime.now(UTC)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    sign_raw = f"{ts}{method.upper()}{request_path}".encode("utf-8")
    sig = base64.b64encode(
        hmac.new(creds.api_secret.encode("utf-8"), sign_raw, hashlib.sha256).digest()
    ).decode("ascii")
    return {
        "Accept": "application/json",
        "OK-ACCESS-KEY": creds.api_key,
        "OK-ACCESS-SIGN": sig,
        "OK-ACCESS-TIMESTAMP": ts,
        "OK-ACCESS-PASSPHRASE": creds.passphrase,
    }


def _bybit_sign_headers(
    creds: AccountConnectionSecretPayload,
    query: str,
    *,
    recv_window: str = "5000",
    timestamp_ms: str | None = None,
) -> dict[str, str]:
    ts = timestamp_ms if timestamp_ms is not None else str(int(time.time() * 1000))
    sign_raw = f"{ts}{creds.api_key}{recv_window}{query}".encode("utf-8")
    sig = hmac.new(creds.api_secret.encode("utf-8"), sign_raw, hashlib.sha256).hexdigest()
    return {
        "Accept": "application/json",
        "X-BAPI-API-KEY": creds.api_key,
        "X-BAPI-SIGN": sig,
        "X-BAPI-TIMESTAMP": ts,
        "X-BAPI-RECV-WINDOW": recv_window,
    }


def _bitget_sign_headers(
    creds: AccountConnectionSecretPayload,
    method: str,
    request_path: str,
    *,
    timestamp_ms: str | None = None,
) -> dict[str, str]:
    ts = timestamp_ms if timestamp_ms is not None else str(int(time.time() * 1000))
    sign_raw = f"{ts}{method.upper()}{request_path}".encode("utf-8")
    sig = base64.b64encode(
        hmac.new(creds.api_secret.encode("utf-8"), sign_raw, hashlib.sha256).digest()
    ).decode("ascii")
    return {
        "Accept": "application/json",
        "ACCESS-KEY": creds.api_key,
        "ACCESS-SIGN": sig,
        "ACCESS-TIMESTAMP": ts,
        "ACCESS-PASSPHRASE": creds.passphrase,
        "locale": "en-US",
    }


def _binance_signed_query(
    creds: AccountConnectionSecretPayload,
    params: dict[str, Any] | None = None,
    *,
    recv_window: int = 5000,
    timestamp_ms: int | None = None,
) -> tuple[str, dict[str, str]]:
    query_params = dict(params or {})
    query_params["recvWindow"] = recv_window
    query_params["timestamp"] = timestamp_ms if timestamp_ms is not None else int(time.time() * 1000)
    qs = urlencode(query_params)
    sig = hmac.new(creds.api_secret.encode("utf-8"), qs.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{qs}&signature={sig}", {
        "Accept": "application/json",
        "X-MBX-APIKEY": creds.api_key,
    }


async def _get_json(
    client: httpx.AsyncClient,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: float = DEFAULT_REQUEST_TIMEOUT,
) -> tuple[int, Any]:
    resp = await client.get(url, headers=headers, timeout=timeout)
    try:
        payload = resp.json() if resp.content else None
    except ValueError:
        payload = None
    return resp.status_code, payload


async def _post_json(
    client: httpx.AsyncClient,
    url: str,
    *,
    json_body: dict[str, Any],
    timeout: float = DEFAULT_REQUEST_TIMEOUT,
) -> tuple[int, Any]:
    resp = await client.post(url, json=json_body, timeout=timeout)
    try:
        payload = resp.json() if resp.content else None
    except ValueError:
        payload = None
    return resp.status_code, payload


def _parse_crossex_sub_exchange_and_dex(row: dict[str, Any], raw_symbol: str) -> tuple[str, str | None]:
    ex_type = str(row.get("exchange_type") or "").strip().upper()
    sub_ex = _CROSSEX_SUB_EXCHANGE_MAP.get(ex_type, "")
    if not sub_ex:
        upper_sym = raw_symbol.strip().upper()
        for key_pfx in ("RH_LIGHTER_", "RH-LIGHTER_"):
            if upper_sym.startswith(key_pfx):
                sub_ex = "rh-lighter"
                break
        if not sub_ex:
            prefix = upper_sym.split("_", 1)[0]
            sub_ex = _CROSSEX_SUB_EXCHANGE_MAP.get(prefix, "gate_crossex")
    dex: str | None = None
    if sub_ex == "hyperliquid":
        from app.services.huice_v23.m08_cross_liq_stress_and_hl_subdex import resolve_crossex_hl_dex

        raw_tag = str(row.get("dex") or row.get("tag") or "").strip().lower()
        if raw_tag in ("future", "perp", "spot", "crossex"):
            raw_tag = ""
        dex = resolve_crossex_hl_dex(raw_symbol, raw_tag or None)
    return sub_ex, dex


def parse_gate_crossex_payloads(
    connection_id: str,
    account_label: str,
    account_payload: Any,
    positions_payload: Any,
    *,
    price_lookup: PriceLookupFn | None = None,
    now_ts: float | None = None,
    now_mono: float | None = None,
) -> tuple[AccountMarginSnapshot, list[VenuePositionRisk]]:
    """解析 Gate CrossEx /accounts 与 /positions（含单位自检、逐仓剥离与非稳定币检查）。"""
    ts = time.time() if now_ts is None else now_ts
    mono = time.monotonic() if now_mono is None else now_mono
    if not isinstance(account_payload, dict):
        return _error_snapshot(
            connection_id,
            "gate_crossex",
            account_label,
            status="error",
            error_message="Gate CrossEx 账户响应格式无效",
            now_ts=ts,
            now_mono=mono,
        )
    account_mode = str(account_payload.get("account_mode") or "").strip().upper()
    if account_mode != "CROSS_EXCHANGE":
        return _error_snapshot(
            connection_id,
            "gate_crossex",
            account_label,
            status="unsupported_account_mode",
            account_mode=account_mode,
            error_message=f"Gate CrossEx 账户模式不兼容 ({account_mode or '未知'})，需要 CROSS_EXCHANGE",
            now_ts=ts,
            now_mono=mono,
        )

    margin_balance = _f(account_payload.get("margin_balance"))
    maintenance_margin = _f(account_payload.get("maintenance_margin"))
    mmr_raw = _f(account_payload.get("maintenance_margin_rate"))
    if margin_balance is None or maintenance_margin is None or maintenance_margin < 0.0:
        return _error_snapshot(
            connection_id,
            "gate_crossex",
            account_label,
            status="error",
            account_mode=account_mode,
            error_message="Gate CrossEx 缺少有效 margin_balance / maintenance_margin",
            now_ts=ts,
            now_mono=mono,
        )

    if not isinstance(positions_payload, list):
        return _error_snapshot(
            connection_id,
            "gate_crossex",
            account_label,
            status="error",
            account_mode=account_mode,
            error_message="Gate CrossEx 持仓响应格式无效（非列表）",
            now_ts=ts,
            now_mono=mono,
        )

    # 单位交叉自检（P0-3）：仅在净值 > 0 且 MM > 0 时比对倍数；穿仓态（margin_balance <= 0）直接计 100% 触发极危 P0！
    if margin_balance > 0.0 and maintenance_margin > 0.0 and mmr_raw is not None:
        expected_ratio = margin_balance / maintenance_margin
        if mmr_raw <= 0.0 or abs(expected_ratio - mmr_raw) > max(0.01, abs(expected_ratio) * 0.01):
            return _error_snapshot(
                connection_id,
                "gate_crossex",
                account_label,
                status="unit_mismatch",
                account_mode=account_mode,
                error_message="Gate CrossEx maintenance_margin_rate 与 margin_balance/maintenance_margin 偏差超过 1%",
                now_ts=ts,
                now_mono=mono,
            )

    # 非稳定币抵押与负债
    non_stable_net_usd = 0.0
    has_unpriced_non_stable = False
    has_liabilities = False
    assets = account_payload.get("assets")
    if isinstance(assets, list):
        for row in assets:
            if not isinstance(row, dict):
                continue
            coin = str(row.get("coin") or row.get("currency") or "").strip().upper()
            if not coin:
                continue
            liability = _nonneg_f(row.get("liability")) or 0.0
            if liability > 0.0:
                has_liabilities = True
            if coin in STABLE_COINS:
                continue
            # 净非稳定币头寸：优先读取 USD 估值，否则按 coin 数量 * 现价估值
            usd_val = _f(row.get("equity_value") or row.get("usdt_value") or row.get("usd_value"))
            if usd_val is not None:
                if abs(usd_val) > 1e-6:
                    non_stable_net_usd += usd_val
                continue
            eq_qty = _f(row.get("equity"))
            if eq_qty is None:
                bal = _f(row.get("balance")) or 0.0
                eq_qty = bal - liability
            if abs(eq_qty) <= 1e-9:
                continue
            px = price_lookup(coin) if price_lookup is not None else None
            if px is not None and isfinite(px) and px > 0.0:
                non_stable_net_usd += eq_qty * px
            else:
                has_unpriced_non_stable = True

    positions: list[VenuePositionRisk] = []
    isolated_reserve_usd = 0.0
    has_cross_position = False
    rows = positions_payload if isinstance(positions_payload, list) else []
    for row in rows:
        if not isinstance(row, dict):
            continue
        raw_symbol = str(row.get("symbol") or "").strip()
        raw_qty = _f(row.get("position_qty"))
        if not raw_symbol or raw_qty is None or raw_qty == 0.0:
            continue
        side_raw = str(row.get("position_side") or "").strip().upper()
        if side_raw == "LONG":
            side = "long"
        elif side_raw == "SHORT":
            side = "short"
        else:
            side = "long" if raw_qty > 0.0 else "short"
        qty = abs(raw_qty)
        margin_mode_raw = str(row.get("margin_mode") or "CROSS").strip().upper()
        margin_mode = "isolated" if margin_mode_raw == "ISOLATED" else "cross"
        entry_px = _pos_f(row.get("entry_price") or row.get("avg_entry_price"))
        mark_px = _pos_f(row.get("mark_price"))
        notional = _pos_f(row.get("position_value") or row.get("notional"))
        if notional is None and mark_px is not None:
            notional = qty * mark_px
        upnl = _f(row.get("upnl") if "upnl" in row else row.get("unrealized_pnl"))
        leverage = _pos_f(row.get("leverage"))
        pos_mm = _nonneg_f(row.get("maintenance_margin") or row.get("position_mm"))
        pos_mmr_raw = _nonneg_f(row.get("maintenance_margin_rate") or row.get("mmr"))
        pos_mmr_pct: float | None = None
        if pos_mm is not None and notional is not None and notional > 0.0:
            pos_mmr_pct = round(pos_mm / notional * 100.0, 2)
        elif pos_mmr_raw is not None and pos_mmr_raw < 1.0:
            pos_mmr_pct = round(pos_mmr_raw * 100.0, 2)
            if pos_mm is None and notional is not None:
                pos_mm = notional * pos_mmr_raw

        isolated_margin = _nonneg_f(row.get("isolated_margin"))
        if margin_mode == "isolated":
            isolated_reserve_usd += (isolated_margin or 0.0) + max(0.0, upnl or 0.0)
            liq_px = _pos_f(row.get("liq_price") or row.get("liquidation_price"))
            liq_dist: float | None = None
            if liq_px is not None:
                liq_dist = compute_liq_dist_pct(side, mark_px, liq_px)
            elif isolated_margin is not None and mark_px is not None and notional is not None and notional > 0.0:
                # 无量纲逐仓强平解算（Huice v2.3 m08：默认 MMR=2.5%，消除 1.0% 低估爆仓距离）
                from app.services.huice_v23.m08_cross_liq_stress_and_hl_subdex import DEFAULT_EST_MMR_PCT

                est_mmr = (pos_mm / notional) if (pos_mm is not None and pos_mm > 0.0) else (DEFAULT_EST_MMR_PCT / 100.0)
                est_mmr = min(0.5, max(0.001, est_mmr))
                est_mm = notional * est_mmr
                buffer_usd = isolated_margin + (upnl or 0.0) - est_mm
                if buffer_usd <= 0.0:
                    liq_px = mark_px
                    liq_dist = 0.0
                elif side == "long":
                    denom = max(notional * (1.0 - est_mmr), notional * 0.5)
                    delta_ratio = buffer_usd / denom
                    liq_px = max(0.0, mark_px * (1.0 - delta_ratio))
                    liq_dist = round(min(100.0, delta_ratio * 100.0), 2)
                else:
                    delta_ratio = buffer_usd / (notional * (1.0 + est_mmr))
                    liq_px = mark_px * (1.0 + delta_ratio)
                    liq_dist = round(delta_ratio * 100.0, 2)
        else:
            has_cross_position = True
            # 全仓单腿严禁伪造单仓强平价，显式交由整户 MMR 与双情景测算接管
            liq_px = None
            liq_dist = None

        sub_ex, dex = _parse_crossex_sub_exchange_and_dex(row, raw_symbol)
        canonical_base, mult = extract_canonical_base_and_multiplier(raw_symbol)
        positions.append(
            VenuePositionRisk(
                connection_id=connection_id,
                exchange="gate_crossex",
                sub_exchange=sub_ex,
                raw_symbol=raw_symbol,
                canonical_base=canonical_base,
                multiplier=mult,
                dex=dex,
                side=side,
                margin_mode=margin_mode,
                qty=qty,
                entry_price=entry_px,
                mark_price=mark_px,
                notional_usd=round(notional, 2) if notional is not None else None,
                unrealized_pnl_usd=round(upnl, 2) if upnl is not None else None,
                leverage=leverage,
                liq_price=round(liq_px, 8) if liq_px is not None else None,
                liq_dist_pct=liq_dist,
                position_mm_usd=round(pos_mm, 4) if pos_mm is not None else None,
                position_mmr_pct=pos_mmr_pct,
                account_label=account_label,
                isolated_margin_usd=round(isolated_margin, 2) if isolated_margin is not None else None,
                inst_type="SWAP",
                fetched_at=ts,
            )
        )

    cross_equity_usd = max(0.0, margin_balance - isolated_reserve_usd)
    # 与 crossex_exec/accounts.py 一致：存在全仓持仓时保守保留全账户 MM 作分母；纯逐仓时全仓 MM 为 0
    cross_mm_usd = maintenance_margin if (has_cross_position or not positions) else 0.0
    mmr_usage_pct = _ratio_to_usage_pct(maintenance_margin, margin_balance)

    snapshot = AccountMarginSnapshot(
        connection_id=connection_id,
        exchange="gate_crossex",
        account_label=account_label,
        dex=None,
        account_mode=account_mode,
        equity_usd=round(margin_balance, 2),
        cross_equity_usd=round(cross_equity_usd, 2),
        maintenance_margin_usd=round(maintenance_margin, 2),
        cross_mm_usd=round(cross_mm_usd, 2),
        mmr_usage_pct=mmr_usage_pct,
        isolated_reserve_usd=round(isolated_reserve_usd, 2),
        non_stable_net_usd=round(non_stable_net_usd, 2),
        has_unpriced_non_stable=has_unpriced_non_stable,
        has_liabilities=has_liabilities,
        status="ok",
        error_message="",
        fetched_at=ts,
        fetched_mono=mono,
    )
    return snapshot, positions


async def fetch_gate_crossex_risk(
    client: httpx.AsyncClient,
    *,
    connection_id: str,
    account_label: str,
    creds: AccountConnectionSecretPayload,
    price_lookup: PriceLookupFn | None = None,
    timeout: float = DEFAULT_REQUEST_TIMEOUT,
) -> tuple[AccountMarginSnapshot, list[VenuePositionRisk]]:
    if not creds.api_key or not creds.api_secret:
        return _error_snapshot(
            connection_id, "gate_crossex", account_label, status="auth_error", error_message="缺少 API Key/Secret"
        )
    acct_path = "/api/v4/crossex/accounts"
    pos_path = "/api/v4/crossex/positions"
    try:
        acct_status, acct_payload = await _get_json(
            client,
            f"{GATE_API_BASE}/crossex/accounts",
            headers=gate_v4_sign_headers(creds.api_key, creds.api_secret, "GET", acct_path),
            timeout=timeout,
        )
        if acct_status in (401, 403):
            return _error_snapshot(
                connection_id, "gate_crossex", account_label, status="auth_error", error_message="Gate CrossEx 鉴权失败或无只读权限"
            )
        if acct_status == 429:
            return _error_snapshot(
                connection_id, "gate_crossex", account_label, status="rate_limited", error_message="Gate CrossEx 账户接口触发限频"
            )
        if acct_status >= 400:
            return _error_snapshot(
                connection_id, "gate_crossex", account_label, status="error", error_message=f"Gate CrossEx 账户接口 HTTP {acct_status}"
            )
        pos_status, pos_payload = await _get_json(
            client,
            f"{GATE_API_BASE}/crossex/positions",
            headers=gate_v4_sign_headers(creds.api_key, creds.api_secret, "GET", pos_path),
            timeout=timeout,
        )
        if pos_status in (401, 403):
            return _error_snapshot(
                connection_id, "gate_crossex", account_label, status="auth_error", error_message="Gate CrossEx 持仓接口无只读权限"
            )
        if pos_status == 429:
            return _error_snapshot(
                connection_id, "gate_crossex", account_label, status="rate_limited", error_message="Gate CrossEx 持仓接口触发限频"
            )
        if pos_status >= 400:
            return _error_snapshot(
                connection_id, "gate_crossex", account_label, status="error", error_message=f"Gate CrossEx 持仓接口 HTTP {pos_status}"
            )
    except (httpx.HTTPError, TimeoutError) as exc:
        return _error_snapshot(
            connection_id, "gate_crossex", account_label, status="error", error_message=f"Gate CrossEx 请求异常: {type(exc).__name__}"
        )
    return parse_gate_crossex_payloads(
        connection_id,
        account_label,
        acct_payload,
        pos_payload,
        price_lookup=price_lookup,
    )


def parse_binance_payloads(
    connection_id: str,
    account_label: str,
    account_payload: Any,
    position_risk_payload: Any,
    *,
    now_ts: float | None = None,
    now_mono: float | None = None,
) -> tuple[AccountMarginSnapshot, list[VenuePositionRisk]]:
    ts = time.time() if now_ts is None else now_ts
    mono = time.monotonic() if now_mono is None else now_mono
    if not isinstance(account_payload, dict):
        return _error_snapshot(
            connection_id, "binance", account_label, status="error", error_message="Binance 账户响应格式无效", now_ts=ts, now_mono=mono
        )
    err_code = account_payload.get("code")
    err_msg = str(account_payload.get("msg") or "")
    if isinstance(err_code, int) and err_code < 0:
        if err_code in _BINANCE_AUTH_CODES:
            return _error_snapshot(
                connection_id, "binance", account_label, status="auth_error", error_message=f"Binance 鉴权失败 (code={err_code})", now_ts=ts, now_mono=mono
            )
        if err_code in _BINANCE_PM_CODES or "portfolio" in err_msg.lower() or "papi" in err_msg.lower():
            return _error_snapshot(
                connection_id,
                "binance",
                account_label,
                status="unsupported_account_mode",
                account_mode="PORTFOLIO_MARGIN",
                error_message="Binance Portfolio Margin 账户模式暂不兼容 fapi 口径",
                now_ts=ts,
                now_mono=mono,
            )
        return _error_snapshot(
            connection_id, "binance", account_label, status="error", error_message=f"Binance 接口错误 (code={err_code})", now_ts=ts, now_mono=mono
        )

    total_margin_balance = _f(account_payload.get("totalMarginBalance"))
    total_maint_margin = _f(account_payload.get("totalMaintMargin"))
    if total_margin_balance is None or total_maint_margin is None:
        return _error_snapshot(
            connection_id,
            "binance",
            account_label,
            status="unsupported_account_mode",
            account_mode="UNKNOWN",
            error_message="Binance 响应缺少 totalMarginBalance / totalMaintMargin（可能为 Portfolio Margin 模式）",
            now_ts=ts,
            now_mono=mono,
        )

    # 从 /fapi/v2/account 的 positions 索引单仓 maintMargin 与 isolatedWallet
    acct_pos_meta: dict[tuple[str, str], dict[str, Any]] = {}
    acct_positions = account_payload.get("positions")
    if isinstance(acct_positions, list):
        for row in acct_positions:
            if not isinstance(row, dict):
                continue
            sym = str(row.get("symbol") or "").strip().upper()
            pside = str(row.get("positionSide") or "BOTH").strip().upper()
            if sym:
                acct_pos_meta[(sym, pside)] = row

    if not isinstance(position_risk_payload, list):
        p_code = position_risk_payload.get("code") if isinstance(position_risk_payload, dict) else None
        status = (
            "auth_error"
            if p_code in _BINANCE_AUTH_CODES
            else ("rate_limited" if p_code in (-1003, -1015) else "error")
        )
        return _error_snapshot(
            connection_id,
            "binance",
            account_label,
            status=status,
            error_message=f"Binance positionRisk 响应格式无效 (code={p_code})",
            now_ts=ts,
            now_mono=mono,
        )

    positions: list[VenuePositionRisk] = []
    isolated_reserve = 0.0
    rows = position_risk_payload
    for row in rows:
        if not isinstance(row, dict):
            continue
        raw_symbol = str(row.get("symbol") or "").strip().upper()
        amt = _f(row.get("positionAmt"))
        if not raw_symbol or amt is None or amt == 0.0:
            continue
        pside = str(row.get("positionSide") or "BOTH").strip().upper()
        if pside == "LONG":
            side = "long"
        elif pside == "SHORT":
            side = "short"
        else:
            side = "long" if amt > 0.0 else "short"
        qty = abs(amt)
        meta = acct_pos_meta.get((raw_symbol, pside), {})
        mtype_raw = str(row.get("marginType") or ("isolated" if meta.get("isolated") else "cross")).strip().lower()
        margin_mode = "isolated" if mtype_raw == "isolated" else "cross"
        entry_px = _pos_f(row.get("entryPrice"))
        mark_px = _pos_f(row.get("markPrice"))
        notional = _f(row.get("notional"))
        notional = abs(notional) if notional is not None else (qty * mark_px if mark_px is not None else None)
        upnl = _f(row.get("unRealizedProfit") if "unRealizedProfit" in row else row.get("unrealizedProfit"))
        leverage = _pos_f(row.get("leverage") or meta.get("leverage"))
        liq_px = _pos_f(row.get("liquidationPrice"))
        liq_dist = compute_liq_dist_pct(side, mark_px, liq_px)
        pos_mm = _nonneg_f(row.get("maintMargin") if "maintMargin" in row else meta.get("maintMargin"))
        pos_mmr_pct = round(pos_mm / notional * 100.0, 2) if (pos_mm is not None and notional and notional > 0.0) else None
        iso_wallet = _nonneg_f(row.get("isolatedWallet") or meta.get("isolatedWallet"))
        if margin_mode == "isolated":
            isolated_reserve += (iso_wallet or 0.0) + max(0.0, upnl or 0.0)

        base, mult = extract_canonical_base_and_multiplier(raw_symbol)
        positions.append(
            VenuePositionRisk(
                connection_id=connection_id,
                exchange="binance",
                sub_exchange="binance",
                raw_symbol=raw_symbol,
                canonical_base=base,
                multiplier=mult,
                dex=None,
                side=side,
                margin_mode=margin_mode,
                qty=qty,
                entry_price=entry_px,
                mark_price=mark_px,
                notional_usd=round(notional, 2) if notional is not None else None,
                unrealized_pnl_usd=round(upnl, 2) if upnl is not None else None,
                leverage=leverage,
                liq_price=round(liq_px, 8) if liq_px is not None else None,
                liq_dist_pct=liq_dist,
                position_mm_usd=round(pos_mm, 4) if pos_mm is not None else None,
                position_mmr_pct=pos_mmr_pct,
                account_label=account_label,
                isolated_margin_usd=round(iso_wallet, 2) if iso_wallet is not None else None,
                inst_type="SWAP",
                fetched_at=ts,
            )
        )

    cross_eq = max(0.0, total_margin_balance - isolated_reserve)
    mmr_usage_pct = _ratio_to_usage_pct(total_maint_margin, total_margin_balance)
    acct_mode = "MULTI_ASSETS" if account_payload.get("multiAssetsMargin") else "USDM_CLASSIC"
    return (
        AccountMarginSnapshot(
            connection_id=connection_id,
            exchange="binance",
            account_label=account_label,
            dex=None,
            account_mode=acct_mode,
            equity_usd=round(total_margin_balance, 2),
            cross_equity_usd=round(cross_eq, 2),
            maintenance_margin_usd=round(total_maint_margin, 2),
            cross_mm_usd=round(total_maint_margin, 2),
            mmr_usage_pct=mmr_usage_pct,
            isolated_reserve_usd=round(isolated_reserve, 2),
            status="ok",
            fetched_at=ts,
            fetched_mono=mono,
        ),
        positions,
    )


async def fetch_binance_risk(
    client: httpx.AsyncClient,
    *,
    connection_id: str,
    account_label: str,
    creds: AccountConnectionSecretPayload,
    timeout: float = DEFAULT_REQUEST_TIMEOUT,
) -> tuple[AccountMarginSnapshot, list[VenuePositionRisk]]:
    if not creds.api_key or not creds.api_secret:
        return _error_snapshot(connection_id, "binance", account_label, status="auth_error", error_message="缺少 API Key/Secret")
    try:
        qs1, hdr1 = _binance_signed_query(creds)
        st1, acct_payload = await _get_json(client, f"{BINANCE_FAPI_BASE}/fapi/v2/account?{qs1}", headers=hdr1, timeout=timeout)
        if st1 in (401, 403):
            return _error_snapshot(connection_id, "binance", account_label, status="auth_error", error_message="Binance 鉴权失败或 IP/只读权限受限")
        if st1 == 429:
            return _error_snapshot(connection_id, "binance", account_label, status="rate_limited", error_message="Binance account 触发 429 限频")
        if st1 >= 400:
            if isinstance(acct_payload, dict) and ("code" in acct_payload):
                return parse_binance_payloads(connection_id, account_label, acct_payload, [])
            return _error_snapshot(connection_id, "binance", account_label, status="error", error_message=f"Binance account HTTP {st1}")

        qs2, hdr2 = _binance_signed_query(creds)
        st2, pos_payload = await _get_json(client, f"{BINANCE_FAPI_BASE}/fapi/v3/positionRisk?{qs2}", headers=hdr2, timeout=timeout)
        if st2 in (401, 403):
            return _error_snapshot(connection_id, "binance", account_label, status="auth_error", error_message="Binance positionRisk 无只读权限")
        if st2 == 429:
            return _error_snapshot(connection_id, "binance", account_label, status="rate_limited", error_message="Binance positionRisk 触发 429 限频")
        if st2 >= 400:
            return _error_snapshot(connection_id, "binance", account_label, status="error", error_message=f"Binance positionRisk HTTP {st2}")
    except (httpx.HTTPError, TimeoutError) as exc:
        return _error_snapshot(connection_id, "binance", account_label, status="error", error_message=f"Binance 请求异常: {type(exc).__name__}")
    return parse_binance_payloads(connection_id, account_label, acct_payload, pos_payload)


def parse_okx_payloads(
    connection_id: str,
    account_label: str,
    balance_payload: Any,
    positions_payload: Any,
    *,
    now_ts: float | None = None,
    now_mono: float | None = None,
) -> tuple[AccountMarginSnapshot, list[VenuePositionRisk]]:
    """解析 OKX /api/v5/account/balance + /api/v5/account/positions（全品种不限死 SWAP）。"""
    ts = time.time() if now_ts is None else now_ts
    mono = time.monotonic() if now_mono is None else now_mono
    if not isinstance(balance_payload, dict) or str(balance_payload.get("code", "")) != "0":
        code = str(balance_payload.get("code", "")) if isinstance(balance_payload, dict) else ""
        status = "auth_error" if code.startswith("501") else "error"
        return _error_snapshot(connection_id, "okx", account_label, status=status, error_message=f"OKX 余额接口异常 (code={code})", now_ts=ts, now_mono=mono)

    bal_data = balance_payload.get("data")
    if not isinstance(bal_data, list) or not bal_data or not isinstance(bal_data[0], dict):
        return _error_snapshot(connection_id, "okx", account_label, status="error", error_message="OKX 余额响应缺少有效账户数据", now_ts=ts, now_mono=mono)
    acct = bal_data[0]
    total_eq = _f(acct.get("totalEq"))
    adj_eq = _f(acct.get("adjEq"))
    top_mmr = _nonneg_f(acct.get("mmr"))
    top_mgn_ratio = _pos_f(acct.get("mgnRatio"))

    mmr_usage_pct: float | None = None
    equity_used = adj_eq if adj_eq is not None else total_eq
    acct_mode = "MULTI_CCY_OR_PM"
    if top_mgn_ratio is not None:
        # OKX mgnRatio = adjEq / mmr（如 4.0 表示 400%，占用率 = 25%）
        mmr_usage_pct = round(100.0 / top_mgn_ratio, 2)
    elif top_mmr is not None and top_mmr > 0.0 and equity_used is not None:
        mmr_usage_pct = _ratio_to_usage_pct(top_mmr, equity_used)
    else:
        # 顶层 mgnRatio 为空（常见于单币种保证金模式）：聚合 details[] 最险币种占用率
        acct_mode = "SINGLE_CCY"
        details = acct.get("details")
        worst_usage: float | None = None
        sum_detail_mmr = 0.0
        if isinstance(details, list):
            for d in details:
                if not isinstance(d, dict):
                    continue
                d_mmr = _nonneg_f(d.get("mmr")) or 0.0
                d_eq = _f(d.get("eqUsd") or d.get("eq"))
                d_ratio = _pos_f(d.get("mgnRatio"))
                sum_detail_mmr += d_mmr
                usage: float | None = None
                if d_ratio is not None:
                    usage = round(100.0 / d_ratio, 2)
                elif d_mmr > 0.0 and d_eq is not None:
                    usage = _ratio_to_usage_pct(d_mmr, d_eq)
                if usage is not None:
                    worst_usage = usage if worst_usage is None else max(worst_usage, usage)
        if top_mmr is None and sum_detail_mmr > 0.0:
            top_mmr = sum_detail_mmr
        mmr_usage_pct = worst_usage if worst_usage is not None else (0.0 if (top_mmr in (None, 0.0)) else None)

    if equity_used is None or mmr_usage_pct is None:
        return _error_snapshot(connection_id, "okx", account_label, status="error", error_message="OKX 余额响应缺少有效权益或 MMR 数据", now_ts=ts, now_mono=mono)

    if not isinstance(positions_payload, dict) or str(positions_payload.get("code", "")) != "0":
        p_code = str(positions_payload.get("code", "")) if isinstance(positions_payload, dict) else ""
        p_status = "auth_error" if p_code.startswith("501") else ("rate_limited" if p_code == "50011" else "error")
        return _error_snapshot(connection_id, "okx", account_label, status=p_status, error_message=f"OKX 持仓接口异常 (code={p_code})", now_ts=ts, now_mono=mono)
    pos_data = positions_payload.get("data")
    if not isinstance(pos_data, list):
        return _error_snapshot(connection_id, "okx", account_label, status="error", error_message="OKX 持仓响应 data 非列表", now_ts=ts, now_mono=mono)

    positions: list[VenuePositionRisk] = []
    isolated_reserve = 0.0
    if isinstance(pos_data, list):
        for row in pos_data:
            if not isinstance(row, dict):
                continue
            raw_symbol = str(row.get("instId") or "").strip().upper()
            pos_val = _f(row.get("pos"))
            if not raw_symbol or pos_val is None or pos_val == 0.0:
                continue
            inst_type = str(row.get("instType") or "SWAP").strip().upper()
            pside = str(row.get("posSide") or "net").strip().lower()
            if pside in ("long", "short"):
                side = pside
            else:
                side = "long" if pos_val > 0.0 else "short"
            mgn_mode = "isolated" if str(row.get("mgnMode") or "").strip().lower() == "isolated" else "cross"
            qty = abs(pos_val)
            entry_px = _pos_f(row.get("avgPx"))
            mark_px = _pos_f(row.get("markPx"))
            notional = _pos_f(row.get("notionalUsd"))
            if notional is None and mark_px is not None:
                notional = qty * mark_px
            upnl = _f(row.get("upl"))
            leverage = _pos_f(row.get("lever"))
            liq_px = _pos_f(row.get("liqPx"))
            liq_dist = compute_liq_dist_pct(side, mark_px, liq_px)
            pos_mm = _nonneg_f(row.get("mmr"))
            pos_mmr_pct = round(pos_mm / notional * 100.0, 2) if (pos_mm is not None and notional and notional > 0.0) else None
            iso_margin = _nonneg_f(row.get("margin")) if mgn_mode == "isolated" else None
            if mgn_mode == "isolated":
                isolated_reserve += (iso_margin or 0.0) + max(0.0, upnl or 0.0)

            base, mult = extract_canonical_base_and_multiplier(raw_symbol)
            positions.append(
                VenuePositionRisk(
                    connection_id=connection_id,
                    exchange="okx",
                    sub_exchange="okx",
                    raw_symbol=raw_symbol,
                    canonical_base=base,
                    multiplier=mult,
                    dex=None,
                    side=side,
                    margin_mode=mgn_mode,
                    qty=qty,
                    entry_price=entry_px,
                    mark_price=mark_px,
                    notional_usd=round(notional, 2) if notional is not None else None,
                    unrealized_pnl_usd=round(upnl, 2) if upnl is not None else None,
                    leverage=leverage,
                    liq_price=round(liq_px, 8) if liq_px is not None else None,
                    liq_dist_pct=liq_dist,
                    position_mm_usd=round(pos_mm, 4) if pos_mm is not None else None,
                    position_mmr_pct=pos_mmr_pct,
                    account_label=account_label,
                    isolated_margin_usd=round(iso_margin, 2) if iso_margin is not None else None,
                    inst_type=inst_type,
                    fetched_at=ts,
                )
            )

    # OKX 交易账户非稳定币现货净持仓提取（0 新增私有请求，覆盖统一/交易账户不含资金/理财子账户）
    okx_spot_list: list[AccountSpotHolding] = []
    details_all = acct.get("details")
    if isinstance(details_all, list):
        for d in details_all:
            if not isinstance(d, dict):
                continue
            ccy = str(d.get("ccy") or "").strip().upper()
            if not ccy or ccy in STABLE_COINS:
                continue
            d_eq = _f(d.get("eq"))
            d_cash = _f(d.get("cashBal"))
            d_eq_usd = _f(d.get("eqUsd"))
            if (
                d_eq is not None
                and d_eq > 0.0
                and d_cash is not None
                and d_cash > 0.0
                and d_eq_usd is not None
                and d_eq_usd >= SPOT_HOLDING_MIN_USD
            ):
                okx_spot_list.append(
                    AccountSpotHolding(
                        coin=ccy,
                        net_qty=round(min(d_eq, d_cash), 8),
                        usd_value=round(d_eq_usd, 2),
                        account_mode=acct_mode,
                    )
                )
    okx_spot_list.sort(key=lambda item: item.usd_value, reverse=True)
    okx_spot_holdings = tuple(okx_spot_list[:SPOT_HOLDING_MAX_ENTRIES])

    cross_eq = max(0.0, (equity_used or 0.0) - isolated_reserve) if equity_used is not None else None
    return (
        AccountMarginSnapshot(
            connection_id=connection_id,
            exchange="okx",
            account_label=account_label,
            dex=None,
            account_mode=acct_mode,
            equity_usd=round(equity_used, 2) if equity_used is not None else None,
            cross_equity_usd=round(cross_eq, 2) if cross_eq is not None else None,
            maintenance_margin_usd=round(top_mmr, 2) if top_mmr is not None else None,
            cross_mm_usd=round(top_mmr, 2) if top_mmr is not None else None,
            mmr_usage_pct=mmr_usage_pct,
            isolated_reserve_usd=round(isolated_reserve, 2),
            status="ok",
            fetched_at=ts,
            fetched_mono=mono,
            spot_holdings=okx_spot_holdings,
        ),
        positions,
    )


async def fetch_okx_risk(
    client: httpx.AsyncClient,
    *,
    connection_id: str,
    account_label: str,
    creds: AccountConnectionSecretPayload,
    timeout: float = DEFAULT_REQUEST_TIMEOUT,
) -> tuple[AccountMarginSnapshot, list[VenuePositionRisk]]:
    if not creds.api_key or not creds.api_secret or not creds.passphrase:
        return _error_snapshot(connection_id, "okx", account_label, status="auth_error", error_message="缺少 OKX API Key/Secret/Passphrase")
    bal_path = "/api/v5/account/balance"
    # 严禁限死 instType=SWAP，以囊括交割/期权/永续真实全账户 MM
    pos_path = "/api/v5/account/positions"
    try:
        st1, bal_payload = await _get_json(client, f"{OKX_API_BASE}{bal_path}", headers=_okx_sign_headers(creds, "GET", bal_path), timeout=timeout)
        if st1 in (401, 403):
            return _error_snapshot(connection_id, "okx", account_label, status="auth_error", error_message="OKX 鉴权失败")
        if st1 == 429:
            return _error_snapshot(connection_id, "okx", account_label, status="rate_limited", error_message="OKX balance 触发 429 限频")
        if st1 >= 400:
            return _error_snapshot(connection_id, "okx", account_label, status="error", error_message=f"OKX balance HTTP {st1}")

        st2, pos_payload = await _get_json(client, f"{OKX_API_BASE}{pos_path}", headers=_okx_sign_headers(creds, "GET", pos_path), timeout=timeout)
        if st2 in (401, 403):
            return _error_snapshot(connection_id, "okx", account_label, status="auth_error", error_message="OKX positions 无权限")
        if st2 == 429:
            return _error_snapshot(connection_id, "okx", account_label, status="rate_limited", error_message="OKX positions 触发 429 限频")
        if st2 >= 400:
            return _error_snapshot(connection_id, "okx", account_label, status="error", error_message=f"OKX positions HTTP {st2}")
    except (httpx.HTTPError, TimeoutError) as exc:
        return _error_snapshot(connection_id, "okx", account_label, status="error", error_message=f"OKX 请求异常: {type(exc).__name__}")
    return parse_okx_payloads(connection_id, account_label, bal_payload, pos_payload)


def parse_bybit_payloads(
    connection_id: str,
    account_label: str,
    wallet_payload: Any,
    position_payloads: list[Any],
    *,
    account_type_used: str = "UNIFIED",
    now_ts: float | None = None,
    now_mono: float | None = None,
) -> tuple[AccountMarginSnapshot, list[VenuePositionRisk]]:
    ts = time.time() if now_ts is None else now_ts
    mono = time.monotonic() if now_mono is None else now_mono
    if not isinstance(wallet_payload, dict) or str(wallet_payload.get("retCode", "")) != "0":
        code = str(wallet_payload.get("retCode", "")) if isinstance(wallet_payload, dict) else ""
        status = "auth_error" if code in _BYBIT_AUTH_CODES else "error"
        return _error_snapshot(connection_id, "bybit", account_label, status=status, error_message=f"Bybit 钱包接口异常 (retCode={code})", now_ts=ts, now_mono=mono)

    result = wallet_payload.get("result")
    acct_list = result.get("list") if isinstance(result, dict) else None
    if not isinstance(acct_list, list) or not acct_list or not isinstance(acct_list[0], dict):
        return _error_snapshot(
            connection_id,
            "bybit",
            account_label,
            status="error",
            account_mode=account_type_used,
            error_message="Bybit 钱包响应 result.list 为空",
            now_ts=ts,
            now_mono=mono,
        )
    acct = acct_list[0]

    total_margin_balance = _f(acct.get("totalMarginBalance") or acct.get("totalEquity"))
    total_mm = _nonneg_f(acct.get("totalMaintenanceMargin"))
    account_mm_rate = _nonneg_f(acct.get("accountMMRate"))

    # Classic CONTRACT 账户可能只有 coin[] 列表，无顶层 totalMarginBalance
    if total_margin_balance is None and isinstance(acct.get("coin"), list):
        sum_eq = 0.0
        sum_mm = 0.0
        found_coin = False
        for c in acct["coin"]:
            if not isinstance(c, dict):
                continue
            eq = _f(c.get("usdValue") or c.get("equity"))
            mm = _nonneg_f(c.get("totalPositionMM")) or 0.0
            if eq is not None:
                sum_eq += eq
                found_coin = True
            sum_mm += mm
        if found_coin:
            total_margin_balance = sum_eq
            if total_mm is None:
                total_mm = sum_mm

    mmr_usage_pct: float | None
    if account_mm_rate is not None and account_type_used == "UNIFIED":
        mmr_usage_pct = round(account_mm_rate * 100.0, 2)
    else:
        mmr_usage_pct = _ratio_to_usage_pct(total_mm, total_margin_balance)
    if total_margin_balance is None or mmr_usage_pct is None:
        return _error_snapshot(
            connection_id,
            "bybit",
            account_label,
            status="error",
            account_mode=account_type_used,
            error_message="Bybit 钱包响应缺少有效权益或 MMR 比率",
            now_ts=ts,
            now_mono=mono,
        )

    positions: list[VenuePositionRisk] = []
    isolated_reserve = 0.0
    for payload in position_payloads:
        if not isinstance(payload, dict) or str(payload.get("retCode", "")) != "0":
            p_code = str(payload.get("retCode", "")) if isinstance(payload, dict) else ""
            p_status = (
                "auth_error"
                if p_code in _BYBIT_AUTH_CODES
                else ("rate_limited" if p_code in _BYBIT_RATE_LIMIT_CODES else "error")
            )
            return _error_snapshot(
                connection_id,
                "bybit",
                account_label,
                status=p_status,
                account_mode=account_type_used,
                error_message=f"Bybit 持仓接口异常 (retCode={p_code})",
                now_ts=ts,
                now_mono=mono,
            )
        res_obj = payload.get("result")
        rows = res_obj.get("list") if isinstance(res_obj, dict) else None
        if not isinstance(rows, list):
            return _error_snapshot(
                connection_id,
                "bybit",
                account_label,
                status="error",
                account_mode=account_type_used,
                error_message="Bybit 持仓响应 result.list 非列表",
                now_ts=ts,
                now_mono=mono,
            )
        for row in rows:
            if not isinstance(row, dict):
                continue
            raw_symbol = str(row.get("symbol") or "").strip().upper()
            size = _pos_f(row.get("size"))
            if not raw_symbol or size is None:
                continue
            side_raw = str(row.get("side") or "").strip().lower()
            if side_raw == "buy":
                side = "long"
            elif side_raw == "sell":
                side = "short"
            else:
                continue
            trade_mode = row.get("tradeMode")
            margin_mode = "isolated" if str(trade_mode) == "1" else "cross"
            entry_px = _pos_f(row.get("avgPrice"))
            mark_px = _pos_f(row.get("markPrice"))
            notional = _pos_f(row.get("positionValue"))
            if notional is None and mark_px is not None:
                notional = size * mark_px
            upnl = _f(row.get("unrealisedPnl"))
            leverage = _pos_f(row.get("leverage"))
            liq_px = _pos_f(row.get("liqPrice"))
            liq_dist = compute_liq_dist_pct(side, mark_px, liq_px)
            pos_mm = _nonneg_f(row.get("positionMM"))
            pos_mmr_pct = round(pos_mm / notional * 100.0, 2) if (pos_mm is not None and notional and notional > 0.0) else None
            iso_margin = _nonneg_f(row.get("positionBalance")) if margin_mode == "isolated" else None
            if margin_mode == "isolated":
                isolated_reserve += (iso_margin or 0.0) + max(0.0, upnl or 0.0)

            base, mult = extract_canonical_base_and_multiplier(raw_symbol)
            positions.append(
                VenuePositionRisk(
                    connection_id=connection_id,
                    exchange="bybit",
                    sub_exchange="bybit",
                    raw_symbol=raw_symbol,
                    canonical_base=base,
                    multiplier=mult,
                    dex=None,
                    side=side,
                    margin_mode=margin_mode,
                    qty=size,
                    entry_price=entry_px,
                    mark_price=mark_px,
                    notional_usd=round(notional, 2) if notional is not None else None,
                    unrealized_pnl_usd=round(upnl, 2) if upnl is not None else None,
                    leverage=leverage,
                    liq_price=round(liq_px, 8) if liq_px is not None else None,
                    liq_dist_pct=liq_dist,
                    position_mm_usd=round(pos_mm, 4) if pos_mm is not None else None,
                    position_mmr_pct=pos_mmr_pct,
                    account_label=account_label,
                    isolated_margin_usd=round(iso_margin, 2) if iso_margin is not None else None,
                    inst_type="SWAP",
                    fetched_at=ts,
                )
            )

    # Bybit 统一账户现货净持仓提取（P0-5：严格仅当 account_type_used=="UNIFIED" 且扣减 borrowAmount，严禁误纳 Classic CONTRACT）
    bybit_spot_list: list[AccountSpotHolding] = []
    if account_type_used == "UNIFIED" and isinstance(acct.get("coin"), list):
        for c in acct["coin"]:
            if not isinstance(c, dict):
                continue
            coin = str(c.get("coin") or "").strip().upper()
            if not coin or coin in STABLE_COINS:
                continue
            equity_qty = _f(c.get("equity"))
            if equity_qty is None:
                equity_qty = _f(c.get("walletBalance"))
            borrow_qty = _nonneg_f(c.get("borrowAmount")) or 0.0
            if equity_qty is None or equity_qty <= 0.0:
                continue
            net_qty = equity_qty - borrow_qty
            if net_qty <= 0.0:
                continue
            raw_usd = _f(c.get("usdValue"))
            if raw_usd is None or raw_usd <= 0.0:
                continue
            net_usd = raw_usd * (net_qty / equity_qty)
            if net_usd >= SPOT_HOLDING_MIN_USD:
                bybit_spot_list.append(
                    AccountSpotHolding(
                        coin=coin,
                        net_qty=round(net_qty, 8),
                        usd_value=round(net_usd, 2),
                        account_mode="UNIFIED",
                    )
                )
    bybit_spot_list.sort(key=lambda item: item.usd_value, reverse=True)
    bybit_spot_holdings = tuple(bybit_spot_list[:SPOT_HOLDING_MAX_ENTRIES])

    cross_eq = max(0.0, (total_margin_balance or 0.0) - isolated_reserve) if total_margin_balance is not None else None
    return (
        AccountMarginSnapshot(
            connection_id=connection_id,
            exchange="bybit",
            account_label=account_label,
            dex=None,
            account_mode=account_type_used,
            equity_usd=round(total_margin_balance, 2) if total_margin_balance is not None else None,
            cross_equity_usd=round(cross_eq, 2) if cross_eq is not None else None,
            maintenance_margin_usd=round(total_mm, 2) if total_mm is not None else None,
            cross_mm_usd=round(total_mm, 2) if total_mm is not None else None,
            mmr_usage_pct=mmr_usage_pct,
            isolated_reserve_usd=round(isolated_reserve, 2),
            status="ok",
            fetched_at=ts,
            fetched_mono=mono,
            spot_holdings=bybit_spot_holdings,
        ),
        positions,
    )


async def fetch_bybit_risk(
    client: httpx.AsyncClient,
    *,
    connection_id: str,
    account_label: str,
    creds: AccountConnectionSecretPayload,
    timeout: float = DEFAULT_REQUEST_TIMEOUT,
) -> tuple[AccountMarginSnapshot, list[VenuePositionRisk]]:
    if not creds.api_key or not creds.api_secret:
        return _error_snapshot(connection_id, "bybit", account_label, status="auth_error", error_message="缺少 Bybit API Key/Secret")
    try:
        acct_type = "UNIFIED"
        qs_w = "accountType=UNIFIED"
        st_w, w_payload = await _get_json(
            client,
            f"{BYBIT_API_BASE}/v5/account/wallet-balance?{qs_w}",
            headers=_bybit_sign_headers(creds, qs_w),
            timeout=timeout,
        )
        if st_w in (401, 403):
            return _error_snapshot(connection_id, "bybit", account_label, status="auth_error", error_message="Bybit 鉴权失败")
        if st_w == 429:
            return _error_snapshot(connection_id, "bybit", account_label, status="rate_limited", error_message="Bybit wallet 触发 429 限频")
        if st_w >= 500 or not isinstance(w_payload, dict):
            return _error_snapshot(connection_id, "bybit", account_label, status="error", error_message=f"Bybit wallet 服务异常 (HTTP {st_w})")
        ret_code = str(w_payload.get("retCode", ""))
        if ret_code in _BYBIT_AUTH_CODES:
            return _error_snapshot(connection_id, "bybit", account_label, status="auth_error", error_message=f"Bybit 鉴权失败 (retCode={ret_code})")
        if ret_code in _BYBIT_RATE_LIMIT_CODES:
            return _error_snapshot(connection_id, "bybit", account_label, status="rate_limited", error_message=f"Bybit wallet 限频 (retCode={ret_code})")
        if not ret_code or ret_code in _BYBIT_SERVER_CODES:
            return _error_snapshot(connection_id, "bybit", account_label, status="error", error_message=f"Bybit wallet 系统异常 (retCode={ret_code})")
        # 仅在 UNIFIED 明确非 5xx/非系统繁忙且无有效列表时，探测回退 Classic CONTRACT，并强校验 CONTRACT 列表非空
        acct_list = (w_payload.get("result") or {}).get("list") if isinstance(w_payload.get("result"), dict) else None
        if st_w >= 400 or ret_code != "0" or not acct_list:
            qs_c = "accountType=CONTRACT"
            st_c, c_payload = await _get_json(
                client,
                f"{BYBIT_API_BASE}/v5/account/wallet-balance?{qs_c}",
                headers=_bybit_sign_headers(creds, qs_c),
                timeout=timeout,
            )
            if st_c in (401, 403):
                return _error_snapshot(connection_id, "bybit", account_label, status="auth_error", error_message="Bybit CONTRACT 鉴权失败")
            if st_c == 429:
                return _error_snapshot(connection_id, "bybit", account_label, status="rate_limited", error_message="Bybit CONTRACT 触发 429 限频")
            c_ret = str(c_payload.get("retCode", "")) if isinstance(c_payload, dict) else ""
            if c_ret in _BYBIT_AUTH_CODES:
                return _error_snapshot(connection_id, "bybit", account_label, status="auth_error", error_message=f"Bybit CONTRACT 鉴权失败 (retCode={c_ret})")
            if c_ret in _BYBIT_RATE_LIMIT_CODES:
                return _error_snapshot(connection_id, "bybit", account_label, status="rate_limited", error_message=f"Bybit CONTRACT 限频 (retCode={c_ret})")
            c_list = (c_payload.get("result") or {}).get("list") if isinstance(c_payload, dict) and isinstance(c_payload.get("result"), dict) else None
            if st_c < 400 and isinstance(c_payload, dict) and c_ret == "0" and isinstance(c_list, list) and len(c_list) > 0:
                acct_type = "CONTRACT"
                w_payload = c_payload
            else:
                return _error_snapshot(
                    connection_id,
                    "bybit",
                    account_label,
                    status="error",
                    error_message=f"Bybit wallet 未返回有效账户数据 (UNIFIED retCode={ret_code}, CONTRACT retCode={c_ret})",
                )

        pos_payloads: list[Any] = []
        for settle in ("USDT", "USDC"):
            qs_p = f"category=linear&settleCoin={settle}&limit=200"
            st_p, p_payload = await _get_json(
                client,
                f"{BYBIT_API_BASE}/v5/position/list?{qs_p}",
                headers=_bybit_sign_headers(creds, qs_p),
                timeout=timeout,
            )
            if st_p in (401, 403):
                return _error_snapshot(connection_id, "bybit", account_label, status="auth_error", error_message="Bybit position 无权限")
            if st_p == 429:
                return _error_snapshot(connection_id, "bybit", account_label, status="rate_limited", error_message=f"Bybit {settle} position 触发 429 限频")
            if st_p >= 400:
                return _error_snapshot(connection_id, "bybit", account_label, status="error", error_message=f"Bybit {settle} position HTTP {st_p}")
            if not isinstance(p_payload, dict):
                return _error_snapshot(connection_id, "bybit", account_label, status="error", error_message=f"Bybit {settle} position 响应非 JSON")
            p_ret = str(p_payload.get("retCode", ""))
            if p_ret in _BYBIT_AUTH_CODES:
                return _error_snapshot(connection_id, "bybit", account_label, status="auth_error", error_message=f"Bybit position 鉴权失败 (retCode={p_ret})")
            if p_ret in _BYBIT_RATE_LIMIT_CODES:
                return _error_snapshot(connection_id, "bybit", account_label, status="rate_limited", error_message=f"Bybit position 限频 (retCode={p_ret})")
            if p_ret != "0":
                return _error_snapshot(connection_id, "bybit", account_label, status="error", error_message=f"Bybit {settle} position 异常 (retCode={p_ret})")
            pos_payloads.append(p_payload)
    except (httpx.HTTPError, TimeoutError) as exc:
        return _error_snapshot(connection_id, "bybit", account_label, status="error", error_message=f"Bybit 请求异常: {type(exc).__name__}")
    return parse_bybit_payloads(connection_id, account_label, w_payload, pos_payloads, account_type_used=acct_type)


def parse_bitget_uta_payloads(
    connection_id: str,
    account_label: str,
    assets_payload: Any,
    positions_payload: Any,
    *,
    now_ts: float | None = None,
    now_mono: float | None = None,
) -> tuple[AccountMarginSnapshot, list[VenuePositionRisk]]:
    ts = time.time() if now_ts is None else now_ts
    mono = time.monotonic() if now_mono is None else now_mono
    if not isinstance(assets_payload, dict) or str(assets_payload.get("code", "")) != "00000":
        code = str(assets_payload.get("code", "")) if isinstance(assets_payload, dict) else ""
        status = "auth_error" if code in _BITGET_AUTH_CODES else "error"
        return _error_snapshot(connection_id, "bitget", account_label, status=status, error_message=f"Bitget UTA 资产异常 (code={code})", now_ts=ts, now_mono=mono)

    data = assets_payload.get("data")
    acct = data if isinstance(data, dict) else (data[0] if isinstance(data, list) and data and isinstance(data[0], dict) else None)
    if acct is None:
        return _error_snapshot(connection_id, "bitget", account_label, status="error", account_mode="UTA", error_message="Bitget UTA 资产响应 data 为空", now_ts=ts, now_mono=mono)
    eff_equity = _f(acct.get("effEquity") or acct.get("accountEquity"))
    mmr_usd = _nonneg_f(acct.get("mmr"))
    mmr_usage_pct = _ratio_to_usage_pct(mmr_usd, eff_equity)
    if eff_equity is None or mmr_usage_pct is None:
        return _error_snapshot(connection_id, "bitget", account_label, status="error", account_mode="UTA", error_message="Bitget UTA 缺少有效 effEquity/mmr 数据", now_ts=ts, now_mono=mono)

    if not isinstance(positions_payload, dict) or str(positions_payload.get("code", "")) != "00000":
        p_code = str(positions_payload.get("code", "")) if isinstance(positions_payload, dict) else ""
        p_status = (
            "auth_error"
            if p_code in _BITGET_AUTH_CODES
            else ("rate_limited" if p_code in _BITGET_RATE_LIMIT_CODES else "error")
        )
        return _error_snapshot(connection_id, "bitget", account_label, status=p_status, account_mode="UTA", error_message=f"Bitget UTA 持仓异常 (code={p_code})", now_ts=ts, now_mono=mono)

    pos_data = positions_payload.get("data")
    rows = pos_data.get("list") if isinstance(pos_data, dict) else (pos_data if isinstance(pos_data, list) else None)
    if not isinstance(rows, list):
        return _error_snapshot(connection_id, "bitget", account_label, status="error", account_mode="UTA", error_message="Bitget UTA 持仓响应 data 格式无效", now_ts=ts, now_mono=mono)

    positions: list[VenuePositionRisk] = []
    isolated_reserve = 0.0
    for row in rows:
        if not isinstance(row, dict):
            continue
        raw_symbol = str(row.get("symbol") or "").strip().upper()
        total = _pos_f(row.get("total"))
        if not raw_symbol or total is None:
            continue
        side_raw = str(row.get("posSide") or row.get("holdSide") or "").strip().lower()
        if side_raw not in ("long", "short"):
            continue
        margin_mode = "isolated" if str(row.get("marginMode") or "").strip().lower() == "isolated" else "cross"
        entry_px = _pos_f(row.get("openPriceAvg") or row.get("avgPrice"))
        mark_px = _pos_f(row.get("markPrice"))
        notional = _pos_f(row.get("positionValue"))
        if notional is None and mark_px is not None:
            notional = total * mark_px
        upnl = _f(row.get("unrealisedPnl") if "unrealisedPnl" in row else row.get("unrealizedPL"))
        leverage = _pos_f(row.get("leverage"))
        liq_px = _pos_f(row.get("liqPrice") or row.get("liquidationPrice"))
        liq_dist = compute_liq_dist_pct(side_raw, mark_px, liq_px)
        keep_rate = _nonneg_f(row.get("mmr") or row.get("keepMarginRate"))
        pos_mm = _nonneg_f(row.get("positionMM"))
        pos_mmr_pct: float | None = None
        if pos_mm is not None and notional and notional > 0.0:
            pos_mmr_pct = round(pos_mm / notional * 100.0, 2)
        elif keep_rate is not None and keep_rate < 1.0:
            pos_mmr_pct = round(keep_rate * 100.0, 2)
            if notional is not None:
                pos_mm = notional * keep_rate
        iso_margin = _nonneg_f(row.get("marginSize")) if margin_mode == "isolated" else None
        if margin_mode == "isolated":
            isolated_reserve += (iso_margin or 0.0) + max(0.0, upnl or 0.0)

        base, mult = extract_canonical_base_and_multiplier(raw_symbol)
        positions.append(
            VenuePositionRisk(
                connection_id=connection_id,
                exchange="bitget",
                sub_exchange="bitget",
                raw_symbol=raw_symbol,
                canonical_base=base,
                multiplier=mult,
                dex=None,
                side=side_raw,
                margin_mode=margin_mode,
                qty=total,
                entry_price=entry_px,
                mark_price=mark_px,
                notional_usd=round(notional, 2) if notional is not None else None,
                unrealized_pnl_usd=round(upnl, 2) if upnl is not None else None,
                leverage=leverage,
                liq_price=round(liq_px, 8) if liq_px is not None else None,
                liq_dist_pct=liq_dist,
                position_mm_usd=round(pos_mm, 4) if pos_mm is not None else None,
                position_mmr_pct=pos_mmr_pct,
                account_label=account_label,
                isolated_margin_usd=round(iso_margin, 2) if iso_margin is not None else None,
                inst_type="SWAP",
                fetched_at=ts,
            )
        )

    cross_eq = max(0.0, (eff_equity or 0.0) - isolated_reserve) if eff_equity is not None else None
    return (
        AccountMarginSnapshot(
            connection_id=connection_id,
            exchange="bitget",
            account_label=account_label,
            dex=None,
            account_mode="UTA",
            equity_usd=round(eff_equity, 2) if eff_equity is not None else None,
            cross_equity_usd=round(cross_eq, 2) if cross_eq is not None else None,
            maintenance_margin_usd=round(mmr_usd, 2) if mmr_usd is not None else None,
            cross_mm_usd=round(mmr_usd, 2) if mmr_usd is not None else None,
            mmr_usage_pct=mmr_usage_pct,
            isolated_reserve_usd=round(isolated_reserve, 2),
            status="ok",
            fetched_at=ts,
            fetched_mono=mono,
        ),
        positions,
    )


def parse_bitget_classic_payloads(
    connection_id: str,
    account_label: str,
    accounts_payload: Any,
    positions_payload: Any,
    *,
    now_ts: float | None = None,
    now_mono: float | None = None,
) -> tuple[AccountMarginSnapshot, list[VenuePositionRisk]]:
    ts = time.time() if now_ts is None else now_ts
    mono = time.monotonic() if now_mono is None else now_mono
    if not isinstance(accounts_payload, dict) or str(accounts_payload.get("code", "")) != "00000":
        code = str(accounts_payload.get("code", "")) if isinstance(accounts_payload, dict) else ""
        status = "auth_error" if code in _BITGET_AUTH_CODES else "error"
        return _error_snapshot(connection_id, "bitget", account_label, status=status, error_message=f"Bitget Classic 账户异常 (code={code})", now_ts=ts, now_mono=mono)

    data = accounts_payload.get("data")
    acct = data[0] if isinstance(data, list) and data and isinstance(data[0], dict) else (data if isinstance(data, dict) else None)
    if acct is None:
        return _error_snapshot(connection_id, "bitget", account_label, status="error", account_mode="CLASSIC_V2", error_message="Bitget Classic 账户响应 data 为空", now_ts=ts, now_mono=mono)
    equity = _f(acct.get("accountEquity") or acct.get("usdtEquity"))
    if equity is None:
        return _error_snapshot(connection_id, "bitget", account_label, status="error", account_mode="CLASSIC_V2", error_message="Bitget Classic 账户缺少有效权益数据", now_ts=ts, now_mono=mono)
    crossed_risk_rate = _nonneg_f(acct.get("crossedRiskRate"))

    if not isinstance(positions_payload, dict) or str(positions_payload.get("code", "")) != "00000":
        p_code = str(positions_payload.get("code", "")) if isinstance(positions_payload, dict) else ""
        p_status = (
            "auth_error"
            if p_code in _BITGET_AUTH_CODES
            else ("rate_limited" if p_code in _BITGET_RATE_LIMIT_CODES else "error")
        )
        return _error_snapshot(connection_id, "bitget", account_label, status=p_status, account_mode="CLASSIC_V2", error_message=f"Bitget Classic 持仓异常 (code={p_code})", now_ts=ts, now_mono=mono)

    pos_rows = positions_payload.get("data")
    if not isinstance(pos_rows, list):
        return _error_snapshot(connection_id, "bitget", account_label, status="error", account_mode="CLASSIC_V2", error_message="Bitget Classic 持仓响应 data 非列表", now_ts=ts, now_mono=mono)

    positions: list[VenuePositionRisk] = []
    isolated_reserve = 0.0
    sum_cross_mm = 0.0
    if isinstance(pos_rows, list):
        for row in pos_rows:
            if not isinstance(row, dict):
                continue
            raw_symbol = str(row.get("symbol") or "").strip().upper()
            total = _pos_f(row.get("total"))
            if not raw_symbol or total is None:
                continue
            side_raw = str(row.get("holdSide") or "").strip().lower()
            if side_raw not in ("long", "short"):
                continue
            margin_mode = "isolated" if str(row.get("marginMode") or "").strip().lower() == "isolated" else "cross"
            entry_px = _pos_f(row.get("openPriceAvg"))
            mark_px = _pos_f(row.get("markPrice"))
            notional = total * mark_px if mark_px is not None else None
            upnl = _f(row.get("unrealizedPL"))
            leverage = _pos_f(row.get("leverage"))
            liq_px = _pos_f(row.get("liquidationPrice"))
            liq_dist = compute_liq_dist_pct(side_raw, mark_px, liq_px)
            keep_rate = _nonneg_f(row.get("keepMarginRate"))
            pos_mm = notional * keep_rate if (notional is not None and keep_rate is not None) else None
            pos_mmr_pct = round(keep_rate * 100.0, 2) if keep_rate is not None else None
            iso_margin = _nonneg_f(row.get("marginSize")) if margin_mode == "isolated" else None
            if margin_mode == "isolated":
                isolated_reserve += (iso_margin or 0.0) + max(0.0, upnl or 0.0)
            elif pos_mm is not None:
                sum_cross_mm += pos_mm

            base, mult = extract_canonical_base_and_multiplier(raw_symbol)
            positions.append(
                VenuePositionRisk(
                    connection_id=connection_id,
                    exchange="bitget",
                    sub_exchange="bitget",
                    raw_symbol=raw_symbol,
                    canonical_base=base,
                    multiplier=mult,
                    dex=None,
                    side=side_raw,
                    margin_mode=margin_mode,
                    qty=total,
                    entry_price=entry_px,
                    mark_price=mark_px,
                    notional_usd=round(notional, 2) if notional is not None else None,
                    unrealized_pnl_usd=round(upnl, 2) if upnl is not None else None,
                    leverage=leverage,
                    liq_price=round(liq_px, 8) if liq_px is not None else None,
                    liq_dist_pct=liq_dist,
                    position_mm_usd=round(pos_mm, 4) if pos_mm is not None else None,
                    position_mmr_pct=pos_mmr_pct,
                    account_label=account_label,
                    isolated_margin_usd=round(iso_margin, 2) if iso_margin is not None else None,
                    inst_type="SWAP",
                    fetched_at=ts,
                )
            )

    cross_eq = max(0.0, (equity or 0.0) - isolated_reserve) if equity is not None else None
    mmr_usage_pct = (
        round(crossed_risk_rate * 100.0, 2)
        if crossed_risk_rate is not None
        else _ratio_to_usage_pct(sum_cross_mm, cross_eq)
    )
    return (
        AccountMarginSnapshot(
            connection_id=connection_id,
            exchange="bitget",
            account_label=account_label,
            dex=None,
            account_mode="CLASSIC_V2",
            equity_usd=round(equity, 2) if equity is not None else None,
            cross_equity_usd=round(cross_eq, 2) if cross_eq is not None else None,
            maintenance_margin_usd=round(sum_cross_mm, 2),
            cross_mm_usd=round(sum_cross_mm, 2),
            mmr_usage_pct=mmr_usage_pct,
            isolated_reserve_usd=round(isolated_reserve, 2),
            status="ok",
            fetched_at=ts,
            fetched_mono=mono,
        ),
        positions,
    )


async def fetch_bitget_risk(
    client: httpx.AsyncClient,
    *,
    connection_id: str,
    account_label: str,
    creds: AccountConnectionSecretPayload,
    timeout: float = DEFAULT_REQUEST_TIMEOUT,
) -> tuple[AccountMarginSnapshot, list[VenuePositionRisk]]:
    if not creds.api_key or not creds.api_secret or not creds.passphrase:
        return _error_snapshot(connection_id, "bitget", account_label, status="auth_error", error_message="缺少 Bitget API Key/Secret/Passphrase")
    uta_acct_path = "/api/v3/account/assets"
    uta_pos_path = "/api/v3/position/current-position?category=USDT-FUTURES"
    classic_acct_path = "/api/v2/mix/account/accounts?productType=USDT-FUTURES"
    classic_pos_path = "/api/v2/mix/position/all-position?productType=USDT-FUTURES&marginCoin=USDT"
    try:
        st_u, uta_acct = await _get_json(
            client,
            f"{BITGET_API_BASE}{uta_acct_path}",
            headers=_bitget_sign_headers(creds, "GET", uta_acct_path),
            timeout=timeout,
        )
        if st_u in (401, 403):
            return _error_snapshot(connection_id, "bitget", account_label, status="auth_error", error_message="Bitget 鉴权失败")
        if st_u == 429:
            return _error_snapshot(connection_id, "bitget", account_label, status="rate_limited", error_message="Bitget UTA 触发 429 限频")
        if st_u >= 500 or not isinstance(uta_acct, dict):
            return _error_snapshot(connection_id, "bitget", account_label, status="error", error_message=f"Bitget UTA 账户接口异常 (HTTP {st_u})")
        u_code = str(uta_acct.get("code", ""))
        if u_code in _BITGET_AUTH_CODES:
            return _error_snapshot(connection_id, "bitget", account_label, status="auth_error", error_message=f"Bitget 鉴权失败 (code={u_code})")
        if u_code in _BITGET_RATE_LIMIT_CODES:
            return _error_snapshot(connection_id, "bitget", account_label, status="rate_limited", error_message=f"Bitget 限频 (code={u_code})")
        if not u_code or u_code.startswith("5"):
            return _error_snapshot(connection_id, "bitget", account_label, status="error", error_message=f"Bitget UTA 系统错误 (code={u_code})")

        if st_u < 400 and u_code == "00000" and isinstance(uta_acct.get("data"), (dict, list)):
            uta_pos_usdc_path = "/api/v3/position/current-position?category=USDC-FUTURES"
            (st_up, uta_pos), usdc_res = await asyncio.gather(
                _get_json(
                    client,
                    f"{BITGET_API_BASE}{uta_pos_path}",
                    headers=_bitget_sign_headers(creds, "GET", uta_pos_path),
                    timeout=timeout,
                ),
                _get_json(
                    client,
                    f"{BITGET_API_BASE}{uta_pos_usdc_path}",
                    headers=_bitget_sign_headers(creds, "GET", uta_pos_usdc_path),
                    timeout=timeout,
                ),
                return_exceptions=True,
            )
            if st_up in (401, 403):
                return _error_snapshot(connection_id, "bitget", account_label, status="auth_error", account_mode="UTA", error_message="Bitget UTA 持仓无权限")
            if st_up == 429:
                return _error_snapshot(connection_id, "bitget", account_label, status="rate_limited", account_mode="UTA", error_message="Bitget UTA 持仓触发 429 限频")
            up_code = str(uta_pos.get("code", "")) if isinstance(uta_pos, dict) else ""
            if up_code in _BITGET_AUTH_CODES:
                return _error_snapshot(connection_id, "bitget", account_label, status="auth_error", account_mode="UTA", error_message=f"Bitget UTA 持仓鉴权失败 (code={up_code})")
            if up_code in _BITGET_RATE_LIMIT_CODES:
                return _error_snapshot(connection_id, "bitget", account_label, status="rate_limited", account_mode="UTA", error_message=f"Bitget UTA 持仓限频 (code={up_code})")
            if st_up >= 400:
                return _error_snapshot(connection_id, "bitget", account_label, status="error", account_mode="UTA", error_message=f"Bitget UTA 持仓 HTTP {st_up}")
            # 并行合并 Bitget USDC-FUTURES 持仓（零盲区，容错失败不影响 USDT-FUTURES 主链路）
            if (
                isinstance(uta_pos, dict)
                and isinstance(uta_pos.get("data"), list)
                and isinstance(usdc_res, tuple)
                and len(usdc_res) == 2
                and isinstance(usdc_res[1], dict)
                and str(usdc_res[1].get("code", "")) == "00000"
                and isinstance(usdc_res[1].get("data"), list)
            ):
                uta_pos = {**uta_pos, "data": [*uta_pos["data"], *usdc_res[1]["data"]]}
            # UTA 账户已确认成功，直接由 UTA 解析器校验 code==00000 与 data 结构，绝不误切 Classic
            return parse_bitget_uta_payloads(connection_id, account_label, uta_acct, uta_pos)

        # 仅当 UTA 明确返回非鉴权/非限频/非 5xx 的 4xx 业务拒绝（非 UTA 账号）时，才探测回退 Classic v2
        if not (400 <= st_u < 500 or u_code.startswith("4")):
            return _error_snapshot(connection_id, "bitget", account_label, status="error", error_message=f"Bitget UTA 响应异常 (HTTP {st_u}, code={u_code})")
        st_ca, c_acct = await _get_json(
            client,
            f"{BITGET_API_BASE}{classic_acct_path}",
            headers=_bitget_sign_headers(creds, "GET", classic_acct_path),
            timeout=timeout,
        )
        if st_ca in (401, 403):
            return _error_snapshot(connection_id, "bitget", account_label, status="auth_error", error_message="Bitget Classic 鉴权失败")
        if st_ca == 429:
            return _error_snapshot(connection_id, "bitget", account_label, status="rate_limited", error_message="Bitget Classic 触发 429 限频")
        if st_ca >= 400:
            return _error_snapshot(connection_id, "bitget", account_label, status="error", error_message=f"Bitget Classic HTTP {st_ca}")
        st_cp, c_pos = await _get_json(
            client,
            f"{BITGET_API_BASE}{classic_pos_path}",
            headers=_bitget_sign_headers(creds, "GET", classic_pos_path),
            timeout=timeout,
        )
        if st_cp in (401, 403):
            return _error_snapshot(connection_id, "bitget", account_label, status="auth_error", error_message="Bitget Classic 持仓无权限")
        if st_cp == 429:
            return _error_snapshot(connection_id, "bitget", account_label, status="rate_limited", error_message="Bitget Classic 持仓触发 429 限频")
        if st_cp >= 400:
            return _error_snapshot(connection_id, "bitget", account_label, status="error", error_message=f"Bitget Classic 持仓 HTTP {st_cp}")
    except (httpx.HTTPError, TimeoutError) as exc:
        return _error_snapshot(connection_id, "bitget", account_label, status="error", error_message=f"Bitget 请求异常: {type(exc).__name__}")
    return parse_bitget_classic_payloads(connection_id, account_label, c_acct, c_pos)


def _is_gate_unified_account(futures_acct: Any) -> bool:
    if not isinstance(futures_acct, dict):
        return False
    if bool(futures_acct.get("enable_evolved_classic")) or bool(futures_acct.get("enable_credit")):
        return True
    if bool(futures_acct.get("is_unified")) or bool(futures_acct.get("unified_account")):
        return True
    return False


def parse_gate_native_payloads(
    connection_id: str,
    account_label: str,
    futures_account_payload: Any,
    positions_payload: Any,
    *,
    unified_account_payload: Any = None,
    now_ts: float | None = None,
    now_mono: float | None = None,
) -> tuple[AccountMarginSnapshot, list[VenuePositionRisk]]:
    ts = time.time() if now_ts is None else now_ts
    mono = time.monotonic() if now_mono is None else now_mono
    if not isinstance(positions_payload, list):
        return _error_snapshot(
            connection_id,
            "gate",
            account_label,
            status="error",
            error_message="Gate 持仓响应格式无效（非列表）",
            now_ts=ts,
            now_mono=mono,
        )
    is_unified = isinstance(unified_account_payload, dict) and (
        "unified_account_total_equity" in unified_account_payload
        or "total_margin_balance" in unified_account_payload
        or "total_maintenance_margin" in unified_account_payload
    )
    if _is_gate_unified_account(futures_account_payload) and not is_unified:
        return _error_snapshot(
            connection_id,
            "gate",
            account_label,
            status="error",
            account_mode="UNIFIED",
            error_message="Gate 统一账户模式下缺少有效 /unified/accounts 响应，禁止回退经典合约口径",
            now_ts=ts,
            now_mono=mono,
        )

    positions: list[VenuePositionRisk] = []
    isolated_reserve_unified = 0.0
    isolated_reserve_classic = 0.0
    sum_cross_mm = 0.0

    rows = positions_payload
    for row in rows:
        if not isinstance(row, dict):
            continue
        raw_symbol = str(row.get("contract") or "").strip().upper()
        size = _f(row.get("size"))
        if not raw_symbol or size is None or size == 0.0:
            continue
        mode_str = str(row.get("mode") or "").strip().lower()
        if mode_str.endswith("short"):
            side = "short"
        elif mode_str.endswith("long"):
            side = "long"
        else:
            side = "long" if size > 0.0 else "short"
        # 优先按显式 margin_mode 字段判定，再回退 Gate 经典 leverage==0（统一账户下 leverage>0 仍可能为全仓）
        lev_val = _f(row.get("leverage"))
        cross_lev = _pos_f(row.get("cross_leverage_limit"))
        explicit_mm = str(row.get("margin_mode") or row.get("pos_margin_mode") or "").strip().lower()
        if explicit_mm in ("cross", "crossed"):
            margin_mode = "cross"
        elif explicit_mm == "isolated":
            margin_mode = "isolated"
        elif is_unified:
            margin_mode = "cross" if (lev_val is None or lev_val == 0.0 or cross_lev is not None) else "isolated"
        else:
            margin_mode = "cross" if (lev_val is None or lev_val == 0.0) else "isolated"
        eff_lev = cross_lev if (margin_mode == "cross" and cross_lev is not None) else lev_val
        entry_px = _pos_f(row.get("entry_price"))
        mark_px = _pos_f(row.get("mark_price"))
        notional = _f(row.get("value"))
        notional = abs(notional) if notional is not None else None
        upnl = _f(row.get("unrealised_pnl") if "unrealised_pnl" in row else row.get("unrealized_pnl"))
        liq_px = _pos_f(row.get("liq_price"))
        liq_dist = compute_liq_dist_pct(side, mark_px, liq_px)
        maint_rate = _nonneg_f(row.get("maintenance_rate"))
        pos_mm = _nonneg_f(row.get("maintenance_margin"))
        if pos_mm is None and notional is not None and maint_rate is not None:
            pos_mm = notional * maint_rate
        pos_mmr_pct = (
            round(maint_rate * 100.0, 2)
            if maint_rate is not None
            else (round(pos_mm / notional * 100.0, 2) if (pos_mm is not None and notional and notional > 0.0) else None)
        )
        iso_margin = _nonneg_f(row.get("margin")) if margin_mode == "isolated" else None
        if margin_mode == "isolated":
            isolated_reserve_unified += (iso_margin or 0.0) + max(0.0, upnl or 0.0)
            # 经典合约 margin_bal = total + unrealised_pnl 已扣除逐仓负浮亏，仅剥离正剩余逐仓权益防双扣（P2-1）
            isolated_reserve_classic += max(0.0, (iso_margin or 0.0) + (upnl or 0.0))
        elif pos_mm is not None:
            sum_cross_mm += pos_mm

        base, mult = extract_canonical_base_and_multiplier(raw_symbol)
        positions.append(
            VenuePositionRisk(
                connection_id=connection_id,
                exchange="gate",
                sub_exchange="gate",
                raw_symbol=raw_symbol,
                canonical_base=base,
                multiplier=mult,
                dex=None,
                side=side,
                margin_mode=margin_mode,
                qty=abs(size),
                entry_price=entry_px,
                mark_price=mark_px,
                notional_usd=round(notional, 2) if notional is not None else None,
                unrealized_pnl_usd=round(upnl, 2) if upnl is not None else None,
                leverage=eff_lev,
                liq_price=round(liq_px, 8) if liq_px is not None else None,
                liq_dist_pct=liq_dist,
                position_mm_usd=round(pos_mm, 4) if pos_mm is not None else None,
                position_mmr_pct=pos_mmr_pct,
                account_label=account_label,
                isolated_margin_usd=round(iso_margin, 2) if iso_margin is not None else None,
                inst_type="SWAP",
                fetched_at=ts,
            )
        )

    if is_unified:
        u_eq = _f(
            unified_account_payload.get("total_margin_balance")
            or unified_account_payload.get("unified_account_total_equity")
            or unified_account_payload.get("unified_account_total")
        )
        u_mm = _nonneg_f(unified_account_payload.get("total_maintenance_margin"))
        u_mmr_raw = _pos_f(unified_account_payload.get("total_maintenance_margin_rate"))
        if u_eq is not None and u_eq > 0.0 and u_mm is not None and u_mm > 0.0 and u_mmr_raw is not None:
            expected_ratio = u_eq / u_mm
            if abs(expected_ratio - u_mmr_raw) > max(0.01, abs(expected_ratio) * 0.01):
                return _error_snapshot(
                    connection_id,
                    "gate",
                    account_label,
                    status="unit_mismatch",
                    account_mode="UNIFIED",
                    error_message="Gate 统一账户 total_maintenance_margin_rate 单位校验偏差超过 1%",
                    now_ts=ts,
                    now_mono=mono,
                )
        mmr_usage_pct = _ratio_to_usage_pct(u_mm, u_eq)
        if mmr_usage_pct is None and u_mmr_raw is not None:
            mmr_usage_pct = round(100.0 / u_mmr_raw, 2)
        cross_eq = max(0.0, (u_eq or 0.0) - isolated_reserve_unified) if u_eq is not None else None
        return (
            AccountMarginSnapshot(
                connection_id=connection_id,
                exchange="gate",
                account_label=account_label,
                dex=None,
                account_mode="UNIFIED",
                equity_usd=round(u_eq, 2) if u_eq is not None else None,
                cross_equity_usd=round(cross_eq, 2) if cross_eq is not None else None,
                maintenance_margin_usd=round(u_mm, 2) if u_mm is not None else None,
                cross_mm_usd=round(u_mm, 2) if u_mm is not None else None,
                mmr_usage_pct=mmr_usage_pct,
                isolated_reserve_usd=round(isolated_reserve_unified, 2),
                status="ok",
                fetched_at=ts,
                fetched_mono=mono,
            ),
            positions,
        )

    if not isinstance(futures_account_payload, dict):
        return _error_snapshot(
            connection_id, "gate", account_label, status="error", error_message="Gate 合约账户响应无效", now_ts=ts, now_mono=mono
        )
    total = _f(futures_account_payload.get("total"))
    upnl_acct = _f(futures_account_payload.get("unrealised_pnl")) or 0.0
    margin_bal = (total + upnl_acct) if total is not None else _f(futures_account_payload.get("cross_margin_balance"))
    acct_mm = _nonneg_f(futures_account_payload.get("cross_maintenance_margin"))
    if acct_mm is None:
        acct_mm = sum_cross_mm
    cross_eq = max(0.0, (margin_bal or 0.0) - isolated_reserve_classic) if margin_bal is not None else None
    mmr_usage_pct = _ratio_to_usage_pct(acct_mm, cross_eq)
    return (
        AccountMarginSnapshot(
            connection_id=connection_id,
            exchange="gate",
            account_label=account_label,
            dex=None,
            account_mode="CLASSIC_FUTURES",
            equity_usd=round(margin_bal, 2) if margin_bal is not None else None,
            cross_equity_usd=round(cross_eq, 2) if cross_eq is not None else None,
            maintenance_margin_usd=round(acct_mm, 2),
            cross_mm_usd=round(acct_mm, 2),
            mmr_usage_pct=mmr_usage_pct,
            isolated_reserve_usd=round(isolated_reserve_classic, 2),
            status="ok",
            fetched_at=ts,
            fetched_mono=mono,
        ),
        positions,
    )


async def fetch_gate_native_risk(
    client: httpx.AsyncClient,
    *,
    connection_id: str,
    account_label: str,
    creds: AccountConnectionSecretPayload,
    timeout: float = DEFAULT_REQUEST_TIMEOUT,
) -> tuple[AccountMarginSnapshot, list[VenuePositionRisk]]:
    if not creds.api_key or not creds.api_secret:
        return _error_snapshot(connection_id, "gate", account_label, status="auth_error", error_message="缺少 Gate API Key/Secret")
    acct_path = "/api/v4/futures/usdt/accounts"
    pos_path = "/api/v4/futures/usdt/positions"
    pos_query = "holding=true"
    unified_path = "/api/v4/unified/accounts"
    try:
        st_a, acct_payload = await _get_json(
            client,
            f"{GATE_API_BASE}/futures/usdt/accounts",
            headers=gate_v4_sign_headers(creds.api_key, creds.api_secret, "GET", acct_path),
            timeout=timeout,
        )
        if st_a in (401, 403):
            return _error_snapshot(connection_id, "gate", account_label, status="auth_error", error_message="Gate 鉴权失败")
        if st_a == 429:
            return _error_snapshot(connection_id, "gate", account_label, status="rate_limited", error_message="Gate accounts 触发 429 限频")
        if st_a >= 400:
            return _error_snapshot(connection_id, "gate", account_label, status="error", error_message=f"Gate accounts HTTP {st_a}")

        st_p, pos_payload = await _get_json(
            client,
            f"{GATE_API_BASE}/futures/usdt/positions?{pos_query}",
            headers=gate_v4_sign_headers(creds.api_key, creds.api_secret, "GET", pos_path, query=pos_query),
            timeout=timeout,
        )
        if st_p in (401, 403):
            return _error_snapshot(connection_id, "gate", account_label, status="auth_error", error_message="Gate positions 无权限")
        if st_p == 429:
            return _error_snapshot(connection_id, "gate", account_label, status="rate_limited", error_message="Gate positions 触发 429 限频")
        if st_p >= 400:
            return _error_snapshot(connection_id, "gate", account_label, status="error", error_message=f"Gate positions HTTP {st_p}")

        unified_payload = None
        if _is_gate_unified_account(acct_payload):
            st_u, u_payload = await _get_json(
                client,
                f"{GATE_API_BASE}/unified/accounts",
                headers=gate_v4_sign_headers(creds.api_key, creds.api_secret, "GET", unified_path),
                timeout=timeout,
            )
            if st_u in (401, 403):
                return _error_snapshot(connection_id, "gate", account_label, status="auth_error", account_mode="UNIFIED", error_message="Gate 统一账户接口无权限或鉴权失败")
            if st_u == 429:
                return _error_snapshot(connection_id, "gate", account_label, status="rate_limited", account_mode="UNIFIED", error_message="Gate 统一账户接口触发 429 限频")
            if st_u >= 400 or not isinstance(u_payload, dict):
                return _error_snapshot(connection_id, "gate", account_label, status="error", account_mode="UNIFIED", error_message=f"Gate 统一账户接口失败 (HTTP {st_u})")
            unified_payload = u_payload
    except (httpx.HTTPError, TimeoutError) as exc:
        return _error_snapshot(connection_id, "gate", account_label, status="error", error_message=f"Gate 请求异常: {type(exc).__name__}")
    return parse_gate_native_payloads(
        connection_id,
        account_label,
        acct_payload,
        pos_payload,
        unified_account_payload=unified_payload,
    )


def parse_hyperliquid_clearinghouse(
    connection_id: str,
    account_label: str,
    dex: str,
    payload: Any,
    *,
    hl_mark_lookup: HlMarkLookupFn | None = None,
    now_ts: float | None = None,
    now_mono: float | None = None,
) -> tuple[AccountMarginSnapshot, list[VenuePositionRisk]]:
    """解析 Hyperliquid clearinghouseState（绝不依赖 metaAndAssetCtxs，防纯逐仓除零）。"""
    ts = time.time() if now_ts is None else now_ts
    mono = time.monotonic() if now_mono is None else now_mono
    norm_dex = (dex or "main").strip().lower() or "main"
    if not isinstance(payload, dict):
        return _error_snapshot(
            connection_id, "hyperliquid", account_label, dex=norm_dex, status="error", error_message="Hyperliquid clearinghouseState 返回无效", now_ts=ts, now_mono=mono
        )

    margin_summary = payload.get("marginSummary") if isinstance(payload.get("marginSummary"), dict) else {}
    cross_summary = payload.get("crossMarginSummary") if isinstance(payload.get("crossMarginSummary"), dict) else {}
    total_equity = _f(margin_summary.get("accountValue"))
    cross_equity = _f(cross_summary.get("accountValue"))
    cross_mm = _nonneg_f(payload.get("crossMaintenanceMarginUsed")) or 0.0

    # 分母判零：纯逐仓账户 crossMarginSummary.accountValue 可能为 0 且 crossMaintenanceMarginUsed 为 0
    if cross_mm == 0.0:
        mmr_usage_pct: float | None = 0.0
    elif cross_equity is not None and cross_equity > 0.0:
        mmr_usage_pct = round(cross_mm / cross_equity * 100.0, 2)
    elif cross_equity is not None:
        mmr_usage_pct = 100.0
    else:
        mmr_usage_pct = None

    positions: list[VenuePositionRisk] = []
    isolated_reserve = 0.0
    rows = payload.get("assetPositions")
    if not isinstance(rows, list):
        return _error_snapshot(
            connection_id,
            "hyperliquid",
            account_label,
            dex=norm_dex,
            status="error",
            error_message="Hyperliquid clearinghouseState 缺少 assetPositions 列表",
            now_ts=ts,
            now_mono=mono,
        )
    if isinstance(rows, list):
        for row in rows:
            if not isinstance(row, dict):
                continue
            item = row.get("position") if isinstance(row.get("position"), dict) else row
            raw_coin = str(item.get("coin") or "").strip()
            signed_size = _f(item.get("szi"))
            if not raw_coin or signed_size is None or signed_size == 0.0:
                continue
            side = "short" if signed_size < 0.0 else "long"
            qty = abs(signed_size)
            lev_obj = item.get("leverage")
            if isinstance(lev_obj, dict):
                lev_type = str(lev_obj.get("type") or "cross").strip().lower()
                leverage = _pos_f(lev_obj.get("value"))
            else:
                lev_type = "cross"
                leverage = _pos_f(lev_obj)
            margin_mode = "isolated" if lev_type == "isolated" else "cross"
            entry_px = _pos_f(item.get("entryPx"))
            pos_val = _f(item.get("positionValue"))
            notional = abs(pos_val) if pos_val is not None else None
            # Huice v2.3 m08 P0-C3：优先同瞬时同币种 abs(positionValue)/abs(szi)，严禁混入乘过 FX 的 row.bid
            from app.services.huice_v23.m08_cross_liq_stress_and_hl_subdex import resolve_hl_mark_price

            raw_lookup_px = hl_mark_lookup(norm_dex, raw_coin) if hl_mark_lookup is not None else None
            mark_px = resolve_hl_mark_price(
                position_value_usd=pos_val,
                signed_size=signed_size,
                raw_unfx_mark_price=raw_lookup_px,
            )
            if notional is None and mark_px is not None:
                notional = qty * mark_px
            upnl = _f(item.get("unrealizedPnl"))
            liq_px = _pos_f(item.get("liquidationPx"))
            liq_dist = compute_liq_dist_pct(side, mark_px, liq_px)
            max_lev = _pos_f(item.get("maxLeverage"))
            pos_mmr_pct: float | None = round(50.0 / max_lev, 2) if max_lev is not None else None
            pos_mm = (notional * pos_mmr_pct / 100.0) if (notional is not None and pos_mmr_pct is not None) else None
            iso_margin = _nonneg_f(item.get("marginUsed")) if margin_mode == "isolated" else None
            if margin_mode == "isolated":
                isolated_reserve += (iso_margin or 0.0) + max(0.0, upnl or 0.0)

            base, mult = extract_canonical_base_and_multiplier(raw_coin)
            positions.append(
                VenuePositionRisk(
                    connection_id=connection_id,
                    exchange="hyperliquid",
                    sub_exchange="hyperliquid",
                    raw_symbol=raw_coin,
                    canonical_base=base,
                    multiplier=mult,
                    dex=norm_dex,
                    side=side,
                    margin_mode=margin_mode,
                    qty=qty,
                    entry_price=entry_px,
                    mark_price=round(mark_px, 8) if mark_px is not None else None,
                    notional_usd=round(notional, 2) if notional is not None else None,
                    unrealized_pnl_usd=round(upnl, 2) if upnl is not None else None,
                    leverage=leverage,
                    liq_price=round(liq_px, 8) if liq_px is not None else None,
                    liq_dist_pct=liq_dist,
                    position_mm_usd=round(pos_mm, 4) if pos_mm is not None else None,
                    position_mmr_pct=pos_mmr_pct,
                    account_label=account_label,
                    isolated_margin_usd=round(iso_margin, 2) if iso_margin is not None else None,
                    inst_type="SWAP",
                    fetched_at=ts,
                )
            )

    return (
        AccountMarginSnapshot(
            connection_id=connection_id,
            exchange="hyperliquid",
            account_label=account_label,
            dex=norm_dex,
            account_mode="HL_CLEARINGHOUSE",
            equity_usd=round(total_equity, 2) if total_equity is not None else None,
            cross_equity_usd=round(max(0.0, cross_equity), 2) if cross_equity is not None else None,
            maintenance_margin_usd=round(cross_mm, 2),
            cross_mm_usd=round(cross_mm, 2),
            mmr_usage_pct=mmr_usage_pct,
            isolated_reserve_usd=round(isolated_reserve, 2),
            status="ok",
            fetched_at=ts,
            fetched_mono=mono,
        ),
        positions,
    )


async def fetch_hyperliquid_risk(
    client: httpx.AsyncClient,
    *,
    connection_id: str,
    account_label: str,
    public_address: str,
    dex: str = "main",
    hl_mark_lookup: HlMarkLookupFn | None = None,
    on_rate_limit: Callable[[], None] | None = None,
    timeout: float = DEFAULT_REQUEST_TIMEOUT,
) -> tuple[AccountMarginSnapshot, list[VenuePositionRisk]]:
    norm_dex = (dex or "main").strip().lower() or "main"
    if not public_address:
        return _error_snapshot(
            connection_id, "hyperliquid", account_label, dex=norm_dex, status="auth_error", error_message="缺少 Hyperliquid 公开地址"
        )
    body: dict[str, Any] = {"type": "clearinghouseState", "user": public_address}
    if norm_dex != "main":
        body["dex"] = norm_dex
    try:
        status_code, payload = await _post_json(client, HYPERLIQUID_INFO_URL, json_body=body, timeout=timeout)
        if status_code == 429:
            if on_rate_limit is not None:
                on_rate_limit()
            return _error_snapshot(
                connection_id, "hyperliquid", account_label, dex=norm_dex, status="rate_limited", error_message="Hyperliquid 触发 429 限频"
            )
        if status_code >= 400:
            return _error_snapshot(
                connection_id, "hyperliquid", account_label, dex=norm_dex, status="error", error_message=f"Hyperliquid HTTP {status_code}"
            )
    except (httpx.HTTPError, TimeoutError) as exc:
        return _error_snapshot(
            connection_id, "hyperliquid", account_label, dex=norm_dex, status="error", error_message=f"Hyperliquid 请求异常: {type(exc).__name__}"
        )
    return parse_hyperliquid_clearinghouse(
        connection_id,
        account_label,
        norm_dex,
        payload,
        hl_mark_lookup=hl_mark_lookup,
    )
