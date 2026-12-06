"""Hyperliquid 主所（HL-main）公有目录、L2 盘口、OI 与 1h 资金费解析（零侵入 fill_sim）。

严格安全边界：
- 仅准入 HL 主所永续（无 `:`、未下架、非 onlyIsolated）∩ CrossEx rule（`state=="live"`,
  `business_type=="FUTURE"`, `exchange_type=="HYPERLIQUID"`, `support_cross=="true"`,
  显式 `tag==""`, `delist_time=="0"`, `symbol=="HYPERLIQUID_FUTURE_<BASE>_USDC"`）；
- 彻底拦截全部 HIP-3 子 DEX（`xyz:`/`para:`/`io:`）与外仓 `HYPERLIQUID_FUTURE_io:OAI_USDC`；
- 严格区分 CrossEx `max_limit_size` 为 `None`（HL 合法无原生上限，由程序有限风控约束）
  与字段缺失/非法值（fail-closed 拒入目录）。
"""
from datetime import datetime, timezone
from decimal import Decimal
import json
import math
from urllib.request import Request, urlopen

from tools.fill_sim.core import Book, Market, Spec, dec
from .baseline import supported_base
from .policy import Instrument, mapped_instrument

HL_INFO_URL = "https://api.hyperliquid.xyz/info"
HL_WS_URL = "wss://api.hyperliquid.xyz/ws"
HL_FUNDING_INTERVAL = 3600
HL_HISTORY_WINDOW_SECONDS = 48 * 3600  # 48h 保障 24h 左锚完整覆盖。


def post_hl_info(payload: dict, *, url: str = HL_INFO_URL, timeout: float = 10.0):
    """向 Hyperliquid POST /info 发送只读公有请求。"""
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    req = Request(url, data=body, headers={"Content-Type": "application/json", "User-Agent": "crossex-exec/2.1"})
    with urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def hl_meta_and_ctxs_payload() -> dict:
    return {"type": "metaAndAssetCtxs"}


def hl_l2_book_payload(coin: str) -> dict:
    return {"type": "l2Book", "coin": coin}


def hl_funding_history_payload(coin: str, now: float, *, lookback_seconds: int = HL_HISTORY_WINDOW_SECONDS) -> dict:
    if lookback_seconds < 30 * 3600:
        raise ValueError("hl_history_window_too_short")
    return {
        "type": "fundingHistory",
        "coin": coin,
        "startTime": int((now - lookback_seconds) * 1000),
    }


def _next_utc_hour(now: float) -> float:
    dt = datetime.fromtimestamp(float(now), tz=timezone.utc)
    base_hour = dt.replace(minute=0, second=0, microsecond=0).timestamp()
    return base_hour + 3600.0


def parse_hl_meta_and_ctxs(data, now: float) -> dict:
    """解析 metaAndAssetCtxs，返回 HL-main 合规永续字典（raw_symbol -> 规格与实时上下文）。"""
    if (not isinstance(data, list) or len(data) != 2
            or not isinstance(data[0], dict) or not isinstance(data[1], list)):
        raise ValueError("hl_meta_invalid")
    universe = data[0].get("universe")
    ctxs = data[1]
    if not isinstance(universe, list) or len(universe) != len(ctxs):
        raise ValueError("hl_meta_length_mismatch")
    # 先对完整 universe 统计重名，防止损坏 ctx 条目掩盖同名歧义。
    name_counts = {}
    for meta in universe:
        if isinstance(meta, dict):
            name = meta.get("name")
            if isinstance(name, str) and name:
                name_counts[name] = name_counts.get(name, 0) + 1

    result = {}
    for meta, ctx in zip(universe, ctxs):
        if not isinstance(meta, dict) or not isinstance(ctx, dict):
            continue
        coin = meta.get("name")
        if (not isinstance(coin, str) or not coin or ":" in coin
                or not supported_base(coin) or name_counts.get(coin) != 1):
            continue
        # 严格校验可选布尔与保证金模式字段：仅允许缺省/False/明确支持全仓，拒绝 "true" / strictIsolated / noCross / 未知模式。
        is_delisted = meta.get("isDelisted")
        only_isolated = meta.get("onlyIsolated")
        margin_mode = meta.get("marginMode")
        if is_delisted is not None and is_delisted is not False:
            continue
        if only_isolated is not None and only_isolated is not False:
            continue
        if margin_mode is not None and margin_mode not in ("", "normal", "cross"):
            continue
        sz_dec = meta.get("szDecimals")
        if type(sz_dec) is not int or not 0 <= sz_dec <= 6:
            continue
        try:
            mark_px = dec(ctx["markPx"])
            oi_base = dec(ctx["openInterest"])
            day_vlm = dec(ctx["dayNtlVlm"])
            funding_1h = dec(ctx["funding"])
            mid_raw = ctx.get("midPx")
            mid_px = dec(mid_raw) if mid_raw is not None else mark_px
            if mark_px <= 0 or mid_px <= 0 or oi_base < 0 or day_vlm < 0:
                continue
        except (KeyError, TypeError, ValueError, ArithmeticError):
            continue
        oi_usd = oi_base * mark_px
        result[coin] = {
            "coin": coin,
            "sz_decimals": sz_dec,
            "max_leverage": meta.get("maxLeverage"),
            "mark_px": str(mark_px),
            "mid_px": str(mid_px),
            "day_ntl_vlm": str(day_vlm),
            "open_interest_base": str(oi_base),
            "open_interest_usd": str(oi_usd),
            "funding_1h": str(funding_1h),
            "captured_at": float(now),
        }
    return result


def hl_catalog_instruments(meta_data, rules, now: float) -> dict:
    """构造 HL-main ∩ CrossEx 规则的可交易 Instrument 映射（market.key -> Instrument）。"""
    if not isinstance(rules, list):
        raise ValueError("crossex_rules_unavailable")
    parsed = parse_hl_meta_and_ctxs(meta_data, now)
    by_symbol = {}
    ambiguous_symbols = set()
    for row in rules:
        if not isinstance(row, dict):
            continue
        sym = row.get("symbol")
        if not isinstance(sym, str):
            continue
        if sym in by_symbol or sym in ambiguous_symbols:
            ambiguous_symbols.add(sym)
            by_symbol.pop(sym, None)
            continue
        by_symbol[sym] = row

    instruments = {}
    for coin, ctx in parsed.items():
        symbol = f"HYPERLIQUID_FUTURE_{coin}_USDC"
        rule = by_symbol.get(symbol)
        if rule is None:
            continue
        # 严守主所全仓边界：显式 tag==""（绝不允许 None/非空子 DEX）、无冒号、live、support_cross=="true"。
        if (rule.get("exchange_type") != "HYPERLIQUID"
                or rule.get("business_type") != "FUTURE"
                or rule.get("state") != "live"
                or str(rule.get("delist_time")) != "0"
                or rule.get("tag") != ""
                or rule.get("support_cross") != "true"
                or ":" in symbol):
            continue
        sz_dec = ctx["sz_decimals"]
        native_step = str(Decimal(10) ** (-sz_dec))
        # HL 永续主格点为动态规则，native_tick 取 10^-(6-sz_dec) 下界与 CrossEx tick_size 求交。
        native_tick = str(Decimal(10) ** (-(6 - sz_dec)))
        market = Market("hyperliquid", "future", coin)
        spec = Spec(
            base=coin,
            quote="USDC",
            contract_size="1",
            qty_step=native_step,
            min_qty=native_step,
            min_notional="10",
            price_multiplier="1",
            max_qty=None,
        )
        try:
            inst = mapped_instrument(market, spec, native_tick, [rule], sz_decimals=sz_dec)
        except (ValueError, KeyError, TypeError):
            continue
        instruments[inst.market.key] = inst
    return instruments


def parse_hl_l2_book(raw_symbol: str, data, received_at: float, *, max_levels: int = 20) -> Book:
    """解析 HL REST 或 WS `l2Book` 数据为标准 Book（正数、单调有序、非交叉、毫秒戳校验）。"""
    if not isinstance(data, dict):
        raise ValueError("hl_book_invalid")
    payload = data["data"] if data.get("channel") == "l2Book" and isinstance(data.get("data"), dict) else data
    if payload.get("coin") != raw_symbol:
        raise ValueError("hl_book_symbol_mismatch")
    raw_time = payload.get("time")
    if isinstance(raw_time, bool) or not isinstance(raw_time, (int, str)):
        raise ValueError("hl_book_time_invalid")
    stamp_ms = int(raw_time)
    if stamp_ms <= 0:
        raise ValueError("hl_book_time_invalid")
    levels = payload.get("levels")
    if not isinstance(levels, list) or len(levels) != 2:
        raise ValueError("hl_book_levels_invalid")
    raw_bids, raw_asks = levels
    if not isinstance(raw_bids, list) or not isinstance(raw_asks, list) or not raw_bids or not raw_asks:
        raise ValueError("hl_book_empty")

    def _parse_side(rows, *, descending: bool):
        out = []
        prev = None
        for row in rows[:max_levels]:
            if not isinstance(row, dict):
                raise ValueError("hl_book_level_shape")
            px = dec(row["px"])
            sz = dec(row["sz"])
            if px <= 0 or sz <= 0:
                raise ValueError("hl_book_level_invalid")
            if prev is not None and (px >= prev if descending else px <= prev):
                raise ValueError("hl_book_unsorted")
            prev = px
            out.append([str(+px), str(+sz)])
        return out

    bids = _parse_side(raw_bids, descending=True)
    asks = _parse_side(raw_asks, descending=False)
    if dec(bids[0][0]) >= dec(asks[0][0]):
        raise ValueError("hl_book_crossed")
    return Book(bids, asks, float(received_at), stamp_ms / 1000.0)


def parse_hl_funding_history(raw_symbol: str, rows, now: float):
    """解析 HL `fundingHistory`（30-48h 1h 结算记录），返回有序 ((ts_sec, Decimal_rate), ...)。"""
    if not isinstance(rows, list):
        raise ValueError("hl_funding_history_invalid")
    entries = {}
    now_d = dec(now)
    for row in rows:
        if not isinstance(row, dict) or row.get("coin") != raw_symbol:
            raise ValueError("history_identity_mismatch")
        ts_raw = row.get("time")
        if isinstance(ts_raw, bool) or ts_raw is None:
            raise ValueError("history_invalid")
        ts = dec(ts_raw) / 1000
        rate = dec(row["fundingRate"])
        if ts <= 0 or ts > now_d + 5:
            raise ValueError("history_invalid")
        if ts in entries and entries[ts] != rate:
            raise ValueError("history_invalid")
        entries[ts] = rate
    return tuple(sorted(entries.items()))


def hl_current_funding_snapshot(ctx: dict, now: float) -> dict:
    """将 metaAndAssetCtxs 中的单小时资费上下文转为标准 funding 快照。"""
    rate = dec(ctx["funding_1h"])
    if not rate.is_finite():
        raise ValueError("hl_funding_invalid")
    return {
        "rate": str(rate),
        "interval": HL_FUNDING_INTERVAL,
        "next": _next_utc_hour(now),
        "captured_at": float(ctx.get("captured_at", now)),
    }


def hl_open_interest_record(inst: Instrument, ctx: dict, now: float) -> dict:
    """生成带原生 USDC 单位与合约身份核验的 HL 持仓量记录。"""
    if (inst.market.exchange != "hyperliquid" or inst.market.market_type != "future"
            or inst.spec.quote != "USDC" or inst.market.raw_symbol != inst.spec.base
            or ":" in inst.market.raw_symbol or ctx.get("coin") != inst.market.raw_symbol):
        raise ValueError("hl_oi_identity_mismatch")
    oi_usd = dec(ctx["open_interest_usd"])
    if oi_usd < 0:
        raise ValueError("hl_oi_invalid")
    at = float(ctx.get("captured_at", now))
    if not math.isfinite(at) or at <= 0:
        raise ValueError("hl_oi_invalid")
    return {
        "unit_verified": True,
        "market_key": inst.market.key,
        "at": at,
        "usd": str(oi_usd),
        "quote": "USDC",
        "source": "hl_meta_and_asset_ctxs",
    }


def hl_ticker_quotes(instruments, meta_data, now: float) -> dict:
    """从单次 metaAndAssetCtxs 批量构建 HL-main 的 ticker（mid + 24h USDC volume）。"""
    parsed = parse_hl_meta_and_ctxs(meta_data, now)
    out = {}
    for inst in instruments:
        if inst.market.exchange != "hyperliquid":
            continue
        ctx = parsed.get(inst.market.raw_symbol)
        if ctx is None:
            continue
        out[inst.market.key] = {
            "mid": ctx["mid_px"],
            "volume": ctx["day_ntl_vlm"],
            "at": ctx["captured_at"],
            "received_at": float(now),
            "volume_basis": "quote_volume",
            "quote": "USDC",
            "market_key": inst.market.key,
        }
    return out
