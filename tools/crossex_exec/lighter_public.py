"""Lighter 公开目录、动态 market_id 路由、精确资费单位换算与 WAF 退避熔断（纯 Decimal，零 I/O）。

已实测验证的协议约束：
1. `orderBookDetails` 提供批量目录、精度、24h quote 成交额与 OI；动态 `market_id` 仅存于运行时路由表，
   绝不写入 `Market.raw_symbol` 或持仓身份（持仓身份固定使用标准 `LIGHTER_FUTURE_<BASE>_USDC`）。
2. REST `orderBookOrders` 缺少交易所时间戳 -> 严禁用于开仓决策（调用即抛出 `lighter_rest_book_forbidden_for_open`）。
3. 资金费率单位严格换算：
   - `/api/v1/funding-rates`（仅过滤 `exchange == "lighter"`，支持按 `expected_market_id` 强绑定路由）：
     原始为 **8h 小数**，必须 `÷ 8` 得到 1h 小数费率；
   - `/api/v1/fundings?resolution=1h`：原始为 **无符号 1h 百分比**，必须 `÷ 100` 并按 `direction`（`long`=+ / `short`=-）赋符号，
     并按近 24 个已完成整点集合逐点核对对齐与连续性。
"""
from decimal import Decimal
import math

from tools.fill_sim.core import Market, Spec, dec
from .baseline import supported_base
from .policy import mapped_instrument


LIGHTER_WS_URL = "wss://mainnet.zklighter.elliot.ai/stream"
LIGHTER_API_BASE = "https://mainnet.zklighter.elliot.ai/api/v1"
LIGHTER_ORDER_BOOK_DETAILS_URL = f"{LIGHTER_API_BASE}/orderBookDetails"
LIGHTER_FUNDING_RATES_URL = f"{LIGHTER_API_BASE}/funding-rates"
LIGHTER_FUNDINGS_HISTORY_URL = f"{LIGHTER_API_BASE}/fundings"

_TEN = Decimal(10)
_EIGHT = Decimal(8)
_HUNDRED = Decimal(100)
_MAX_TIME_S = Decimal("1e11")


def _strict_int(value, *, label="invalid_lighter_int") -> int:
    if isinstance(value, bool):
        raise ValueError(label)
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        s = value.strip()
        if s and s.isascii() and (s.isdigit() or (s[0] == "-" and s[1:].isdigit())):
            return int(s)
    raise ValueError(label)


def _finite_dec(value, *, label="invalid_lighter_number") -> Decimal:
    if value is None or isinstance(value, bool):
        raise ValueError(label)
    try:
        d = dec(value)
    except Exception:
        raise ValueError(label) from None
    if not d.is_finite():
        raise ValueError(label)
    return d


def _finite_time_s(now, *, label="lighter_time_invalid") -> tuple[Decimal, float]:
    d = _finite_dec(now, label=label)
    if d <= 0 or d >= _MAX_TIME_S:
        raise ValueError(label)
    try:
        f = float(d)
    except OverflowError:
        raise ValueError(label) from None
    if not math.isfinite(f):
        raise ValueError(label)
    return d, f


def forbid_lighter_rest_book_for_open(*_args, **_kwargs):
    """Lighter REST orderBookOrders 缺少交易所时间戳，严禁用于开仓评估（仅可用于人工离线诊断）。"""
    raise ValueError("lighter_rest_book_forbidden_for_open")


def parse_lighter_order_book_details(payload, now) -> dict[str, dict]:
    """两阶段解析 Lighter `orderBookDetails`：全表先检测重复 symbol / market_id（任一重复即双双剔除）。"""
    if not isinstance(payload, dict) or payload.get("code") != 200:
        raise ValueError("lighter_catalog_invalid")
    rows = payload.get("order_book_details")
    if not isinstance(rows, list):
        raise ValueError("lighter_catalog_invalid")
    _, now_f = _finite_time_s(now)

    # 第一遍：统计全表 symbol 与 market_id 出现次数（含非 active 行，防止同名/同 ID 冲突）。
    sym_counts: dict[str, int] = {}
    mid_counts: dict[int, int] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        sym = row.get("symbol")
        if isinstance(sym, str) and sym:
            sym_counts[sym] = sym_counts.get(sym, 0) + 1
        try:
            mid = _strict_int(row.get("market_id"))
            mid_counts[mid] = mid_counts.get(mid, 0) + 1
        except ValueError:
            pass

    catalog: dict[str, dict] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        sym = row.get("symbol")
        if not isinstance(sym, str) or ":" in sym or not supported_base(sym):
            continue
        if sym_counts.get(sym, 0) != 1:
            continue
        # 严格要求显式 market_type == "perp" 及显式 min_quote_amount，绝不默认填补未知字段。
        if row.get("market_type") != "perp" or row.get("status") != "active":
            continue
        if "min_quote_amount" not in row or row.get("min_quote_amount") is None:
            continue
        try:
            mid = _strict_int(row.get("market_id"))
            if mid < 0 or mid_counts.get(mid, 0) != 1:
                continue
            sz_dec = _strict_int(row.get("supported_size_decimals"))
            px_dec = _strict_int(row.get("supported_price_decimals"))
            if not (0 <= sz_dec <= 8 and 0 <= px_dec <= 8):
                continue
            min_qty = _finite_dec(row.get("min_base_amount"))
            min_notional = _finite_dec(row.get("min_quote_amount"))
            last_px = _finite_dec(row.get("last_trade_price"))
            vol_usd = _finite_dec(row.get("daily_quote_token_volume"))
            oi_base = _finite_dec(row.get("open_interest"))
            if min_qty <= 0 or min_notional < 0 or last_px <= 0 or vol_usd < 0 or oi_base < 0:
                continue
            oi_usd = oi_base * last_px
            if not oi_usd.is_finite():
                continue
        except (ValueError, ArithmeticError, OverflowError):
            continue
        qty_step = _TEN ** (-sz_dec)
        native_tick = _TEN ** (-px_dec)
        catalog[sym] = {
            "symbol": sym,
            "market_id": mid,
            "size_decimals": sz_dec,
            "price_decimals": px_dec,
            "qty_step": str(qty_step),
            "native_tick": str(native_tick),
            "min_qty": str(min_qty),
            "min_notional": str(min_notional),
            "last_trade_price": str(last_px),
            "daily_quote_volume_usd": str(vol_usd),
            "open_interest_base": str(oi_base),
            "open_interest_usd": str(oi_usd),
            "valuation_basis": "last_trade_price",
            "received_at": now_f,
        }
    return catalog


def build_lighter_market_routing(catalog: dict[str, dict]) -> dict[str, dict]:
    """构建动态 `market_id <-> raw_symbol` 双向路由表，严格隔离于持仓身份。"""
    by_symbol: dict[str, int] = {}
    by_market_id: dict[int, str] = {}
    for sym, info in catalog.items():
        mid = info["market_id"]
        if mid in by_market_id or sym in by_symbol:
            raise ValueError("lighter_routing_conflict")
        by_symbol[sym] = mid
        by_market_id[mid] = sym
    return {"by_symbol": by_symbol, "by_market_id": by_market_id}


def lighter_catalog_instruments(details_payload, crossex_rules, now):
    """将 Lighter 主目录与 CrossEx `LIGHTER_FUTURE_<BASE>_USDC` 规则严格交集映射。"""
    catalog = parse_lighter_order_book_details(details_payload, now)
    instruments = {}
    mapped_catalog = {}
    for sym, info in catalog.items():
        market = Market("lighter", "future", sym)
        spec = Spec(
            base=sym,
            quote="USDC",
            contract_size="1",
            qty_step=info["qty_step"],
            min_qty=info["min_qty"],
            min_notional=info["min_notional"],
            price_multiplier="1",
            max_qty=None,
        )
        try:
            inst = mapped_instrument(market, spec, info["native_tick"], crossex_rules)
        except ValueError:
            continue
        instruments[inst.market.key] = inst
        mapped_catalog[sym] = info
    return instruments, build_lighter_market_routing(mapped_catalog)


def lighter_ticker_quotes(details_payload, now) -> dict[str, dict]:
    """提取 Lighter 24h 成交额与最新成交参考价（显式标明 price_basis='last_trade_price'，非盘口中价）。"""
    catalog = parse_lighter_order_book_details(details_payload, now)
    _, now_f = _finite_time_s(now)
    return {
        f"lighter|future|{sym}": {
            "last_trade_price": info["last_trade_price"],
            "price_basis": "last_trade_price",
            "volume": info["daily_quote_volume_usd"],
            "received_at": now_f,
            "volume_basis": "quote_volume",
            "quote": "USDC",
        }
        for sym, info in catalog.items()
    }


def lighter_open_interest_record(details_payload, inst, now) -> dict:
    """强校验合约身份后返回 Lighter OI（按 `open_interest * last_trade_price` 估值并显式标注基准）。"""
    if (inst.market.exchange != "lighter" or inst.market.market_type != "future"
            or inst.spec.quote != "USDC" or inst.market.raw_symbol != inst.spec.base
            or ":" in inst.market.raw_symbol):
        raise ValueError("lighter_oi_identity_mismatch")
    _, now_f = _finite_time_s(now)
    catalog = parse_lighter_order_book_details(details_payload, now)
    info = catalog.get(inst.market.raw_symbol)
    if info is None:
        raise ValueError("lighter_oi_missing")
    try:
        oi_base = _finite_dec(info["open_interest_base"], label="lighter_oi_invalid")
        last_px = _finite_dec(info["last_trade_price"], label="lighter_oi_invalid")
        oi_usd = oi_base * last_px
        if oi_base <= 0 or last_px <= 0 or not oi_usd.is_finite():
            raise ValueError("lighter_oi_invalid")
    except ArithmeticError:
        raise ValueError("lighter_oi_invalid") from None
    return {
        "market_key": inst.market.key,
        "symbol": inst.market.raw_symbol,
        "oi_usd": str(oi_usd),
        "oi_base": str(oi_base),
        "last_trade_price": str(last_px),
        "valuation_basis": "last_trade_price",
        "received_at": now_f,
        "quote": "USDC",
        "market_id": info["market_id"],
    }


def parse_lighter_current_funding(payload, symbol: str, now, *, expected_market_id: int | None = None) -> dict:
    """解析 `/api/v1/funding-rates`：仅取 `exchange == 'lighter'`，校验路由 ID 并将 8h 小数 ÷ 8 换算为 1h 费率。"""
    if not isinstance(symbol, str) or not supported_base(symbol):
        raise ValueError("lighter_funding_symbol_invalid")
    if expected_market_id is not None and (type(expected_market_id) is not int or expected_market_id < 0):
        raise ValueError("lighter_funding_market_id_invalid")
    if not isinstance(payload, dict) or payload.get("code") != 200:
        raise ValueError("lighter_funding_invalid")
    rows = payload.get("funding_rates")
    if not isinstance(rows, list):
        raise ValueError("lighter_funding_invalid")
    matches = [
        r for r in rows
        if isinstance(r, dict) and r.get("exchange") == "lighter" and r.get("symbol") == symbol
    ]
    if len(matches) != 1:
        raise ValueError("lighter_funding_missing_or_ambiguous")
    row = matches[0]
    raw_8h = _finite_dec(row.get("rate"), label="lighter_funding_rate_invalid")
    mid = _strict_int(row.get("market_id"), label="lighter_funding_market_id_invalid")
    if mid < 0:
        raise ValueError("lighter_funding_market_id_invalid")
    if expected_market_id is not None and mid != expected_market_id:
        raise ValueError("lighter_funding_market_id_mismatch")
    try:
        rate_1h = raw_8h / _EIGHT
        if not rate_1h.is_finite():
            raise ValueError("lighter_funding_rate_invalid")
    except ArithmeticError:
        raise ValueError("lighter_funding_rate_invalid") from None
    now_d, now_f = _finite_time_s(now)
    next_ts = float((int(now_d) // 3600 + 1) * 3600)
    return {
        "rate": str(rate_1h),
        "raw_rate_8h": str(raw_8h),
        "interval": 3600,
        "next": next_ts,
        "captured_at": now_f,
        "market_id": mid,
    }


def parse_lighter_funding_history(payload, now, *, min_points_24h: int = 24) -> dict:
    """解析 `/api/v1/fundings?resolution=1h`：无符号 1h 百分比 ÷ 100 + direction 赋符号，按整点集合核对 24h 连续覆盖。"""
    if type(min_points_24h) is not int or not 1 <= min_points_24h <= 24:
        raise ValueError("lighter_funding_min_points_invalid")
    if not isinstance(payload, dict) or payload.get("code") != 200:
        raise ValueError("lighter_funding_history_invalid")
    if payload.get("resolution") != "1h":
        raise ValueError("lighter_funding_resolution_invalid")
    rows = payload.get("fundings")
    if not isinstance(rows, list):
        raise ValueError("lighter_funding_history_invalid")
    now_d, now_f = _finite_time_s(now)
    last_hour = int(now_d) // 3600 * 3600
    expected_24h = {last_hour - h * 3600 for h in range(24)}
    cutoff_48h = last_hour - 48 * 3600

    by_ts: dict[int, Decimal] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("lighter_funding_history_invalid")
        ts = _strict_int(row.get("timestamp"), label="lighter_funding_ts_invalid")
        if ts <= 0 or ts >= 10**12:
            raise ValueError("lighter_funding_ts_invalid")
        if ts > int(now_d) + 60:
            raise ValueError("lighter_funding_future_ts")
        if ts % 3600 != 0:
            raise ValueError("lighter_funding_ts_unaligned")
        direction = row.get("direction")
        if direction == "long":
            sign = Decimal(1)
        elif direction == "short":
            sign = Decimal(-1)
        else:
            raise ValueError("lighter_funding_direction_invalid")
        raw_pct = _finite_dec(row.get("rate"), label="lighter_funding_rate_invalid")
        if raw_pct < 0:
            raise ValueError("lighter_funding_rate_sign_invalid")
        try:
            signed_1h = sign * (raw_pct / _HUNDRED)
            if not signed_1h.is_finite():
                raise ValueError("lighter_funding_rate_invalid")
        except ArithmeticError:
            raise ValueError("lighter_funding_rate_invalid") from None
        if ts in by_ts:
            if by_ts[ts] != signed_1h:
                raise ValueError("lighter_funding_duplicate_conflict")
            continue
        by_ts[ts] = signed_1h

    recent_48h = sorted((ts, rate) for ts, rate in by_ts.items() if cutoff_48h <= ts <= last_hour)
    covered_24h = sorted((ts, by_ts[ts]) for ts in expected_24h if ts in by_ts)
    max_abs_24h = max((abs(r) for _, r in covered_24h), default=Decimal(0))
    # 严格核对最近 24 个已完成整点的精确覆盖与尾部新鲜度（必须含最近 2 个整点之一）。
    fresh_tail = (last_hour in by_ts) or ((last_hour - 3600) in by_ts)
    history_ok = len(covered_24h) >= min_points_24h and fresh_tail
    return {
        "history_ok": history_ok,
        "max_abs_24h": str(max_abs_24h),
        "count_24h": len(covered_24h),
        "count_48h": len(recent_48h),
        "samples": [(ts, str(r)) for ts, r in recent_48h],
        "captured_at": now_f,
    }


class LighterWafCircuitBreaker:
    """Lighter 403/429/WAF 独立退避与熔断器：故障严格隔离在 Lighter 通道，绝不拖累 HL-main 或 CEX。"""

    def __init__(self, *, base_backoff_s: float = 5.0, max_backoff_s: float = 300.0):
        if (isinstance(base_backoff_s, bool) or isinstance(max_backoff_s, bool)
                or not (math.isfinite(float(base_backoff_s)) and math.isfinite(float(max_backoff_s))
                        and 0 < float(base_backoff_s) <= float(max_backoff_s))):
            raise ValueError("invalid_backoff_bounds")
        self.base_backoff_s = float(base_backoff_s)
        self.max_backoff_s = float(max_backoff_s)
        self.consecutive_failures = 0
        self.blocked_until = 0.0
        self.last_status_code: int | None = None
        self.last_reason: str | None = None

    @staticmethod
    def _checked_now(now) -> float:
        if isinstance(now, bool):
            raise ValueError("invalid_clock")
        now_f = float(now)
        if not math.isfinite(now_f):
            raise ValueError("invalid_clock")
        return now_f

    def is_open(self, now: float) -> bool:
        try:
            now_f = self._checked_now(now)
        except (TypeError, ValueError):
            # 非法时钟输入（如 NaN）一律 fail-closed 视为熔断开启。
            return True
        return now_f < self.blocked_until

    def record_success(self):
        self.consecutive_failures = 0
        self.blocked_until = 0.0
        self.last_status_code = None
        self.last_reason = None

    def record_failure(self, now: float, *, status_code: int | None = None,
                       retry_after_s: float | None = None, reason: str = "waf_or_rate_limit") -> float:
        now_f = self._checked_now(now)
        parsed_retry = None
        if retry_after_s is not None and not isinstance(retry_after_s, bool):
            try:
                cand = float(retry_after_s)
                if math.isfinite(cand) and cand > 0:
                    parsed_retry = cand
            except (TypeError, ValueError, OverflowError):
                parsed_retry = None
        # 先校验全部参数后再原子更新状态；上限仅约束本地指数退避，绝不截短合法服务端 Retry-After！
        next_failures = self.consecutive_failures + 1
        exp_delay = min(self.max_backoff_s, self.base_backoff_s * (2 ** min(next_failures - 1, 10)))
        delay = max(exp_delay, parsed_retry) if parsed_retry is not None else exp_delay
        self.consecutive_failures = next_failures
        self.last_status_code = status_code
        self.last_reason = reason
        self.blocked_until = max(self.blocked_until, now_f + delay)
        return self.blocked_until

    def status(self, now: float) -> dict:
        try:
            now_f = self._checked_now(now)
            open_now = now_f < self.blocked_until
            rem = round(max(0.0, self.blocked_until - now_f), 3)
        except (TypeError, ValueError):
            open_now = True
            rem = None
        return {
            "open": open_now,
            "remaining_s": rem,
            "consecutive_failures": self.consecutive_failures,
            "last_status_code": self.last_status_code,
            "last_reason": self.last_reason,
        }
