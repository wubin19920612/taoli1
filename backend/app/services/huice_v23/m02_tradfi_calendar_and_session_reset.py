# module: m02_tradfi_calendar_and_session_reset
# huice-module: m02
"""Huice v2.3 m02: 全 8 所 TradFi RTH(修 2026-07-02) + 四时段分所缩仓 + :58~:01 黑洞 + S6 1h/4h 解耦（纯标准库）。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

NY_TZ = ZoneInfo("America/New_York")
KST_TZ = ZoneInfo("Asia/Seoul")
JST_TZ = ZoneInfo("Asia/Tokyo")

SESSION_SIZE_MULT: dict[str, dict[str, float]] = {
    "binance":     {"US_RTH": 1.00, "EU_LONDON": 0.90, "ASIA": 0.85, "OFF_PEAK": 0.70},
    "bybit":       {"US_RTH": 1.00, "EU_LONDON": 0.90, "ASIA": 0.85, "OFF_PEAK": 0.70},
    "okx":         {"US_RTH": 0.90, "EU_LONDON": 0.80, "ASIA": 0.75, "OFF_PEAK": 0.50},
    "bitget":      {"US_RTH": 1.00, "EU_LONDON": 0.80, "ASIA": 0.75, "OFF_PEAK": 0.50},
    "gate":        {"US_RTH": 0.85, "EU_LONDON": 0.80, "ASIA": 0.70, "OFF_PEAK": 0.50},
    "hyperliquid": {"US_RTH": 1.00, "EU_LONDON": 1.00, "ASIA": 0.95, "OFF_PEAK": 0.80},
    "aster":       {"US_RTH": 0.80, "EU_LONDON": 0.75, "ASIA": 0.65, "OFF_PEAK": 0.50},
    "lighter":     {"US_RTH": 1.00, "EU_LONDON": 1.00, "ASIA": 0.95, "OFF_PEAK": 0.90},
}

POST_RESET_HIGH_RISK_EX = frozenset({"bitget", "aster", "gate", "okx", "bybit"})
ENABLE_S6_PRE_HOUR_SNIPE_DEFAULT = False
MARK_LAG_GUARD_SECONDS = 60


@dataclass(frozen=True, slots=True)
class SessionResetGuard:
    session: str
    settle_tier: str            # "8H_MAJOR" | "4H_MID" | "1H_MINOR"
    size_multiplier: float
    slip_multiplier: float
    extra_edge_pad_bp: float
    force_maker_only: bool
    maker_max_ttl_sec: int | None
    block_open_reason: str | None
    block_close_reason: str | None


def _nth_weekday(year: int, month: int, weekday: int, nth: int) -> date:
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + 7 * (nth - 1))


def nyse_early_close_dates(year: int) -> set[date]:
    """修复 market_sessions.py:L90-96：仅当 7/4 落在周二~周五时 7/3 为半日市（2026-07-02 恢复全日市）。"""
    out: set[date] = set()
    july4 = date(year, 7, 4)
    if july4.weekday() in (1, 2, 3, 4):
        out.add(date(year, 7, 3))
    thanksgiving = _nth_weekday(year, 11, 3, 4)
    out.add(thanksgiving + timedelta(days=1))
    dec24 = date(year, 12, 24)
    if dec24.weekday() in (0, 1, 2, 3, 4):
        out.add(dec24)
    return out


def is_tradfi_us_rth_open(ts_utc: datetime, *, close_buffer_min: int = 30, idx_range_60m_bp: float | None = None) -> bool:
    """全 8 所 TradFi 永续统一 US_RTH 门禁 + 60m 指数振幅 <1.5bp 休市兜底。"""
    if idx_range_60m_bp is not None and idx_range_60m_bp < 1.5:
        return False
    dt_ny = ts_utc.astimezone(NY_TZ)
    if dt_ny.weekday() >= 5:
        return False
    cur_min = dt_ny.hour * 60 + dt_ny.minute
    close_min = 13 * 60 if dt_ny.date() in nyse_early_close_dates(dt_ny.year) else 16 * 60
    return (9 * 60 + 30) <= cur_min < (close_min - max(0, int(close_buffer_min)))


def is_krx_or_tse_open(
    ts_utc: datetime,
    market: str,
    *,
    close_buffer_min: int = 30,
    idx_range_60m_bp: float | None = None,
) -> bool:
    """补齐 KRX (09:00-15:30 KST) 与 TSE (09:00-11:30 / 12:30-15:30 JST) 交易时段门禁 + 60m <1.5bp 节假日休市兜底。"""
    if idx_range_60m_bp is not None and idx_range_60m_bp < 1.5:
        return False
    mkt = market.strip().upper()
    buf = max(0, int(close_buffer_min))
    if mkt == "KRX":
        dt_k = ts_utc.astimezone(KST_TZ)
        if dt_k.weekday() >= 5:
            return False
        cur = dt_k.hour * 60 + dt_k.minute
        return (9 * 60) <= cur < (15 * 60 + 30 - buf)
    if mkt == "TSE":
        dt_j = ts_utc.astimezone(JST_TZ)
        if dt_j.weekday() >= 5:
            return False
        cur = dt_j.hour * 60 + dt_j.minute
        in_am = (9 * 60) <= cur < (11 * 60 + 30)
        in_pm = (12 * 60 + 30) <= cur < (15 * 60 + 30 - buf)
        return in_am or in_pm
    return False


def evaluate_session_and_reset_guard(
    *,
    ts_utc: datetime,
    buy_exchange: str,
    sell_exchange: str,
    min_depth20_u: float,
    target_notional_u: float,
    any_leg_settling_this_hour: bool,
    is_longtail: bool = False,
) -> SessionResetGuard:
    """四时段分所缩仓乘数 + 整点 :58~:01 禁入黑洞 + :07/:12 黄金拍后平仓护栏。"""
    dt_utc = ts_utc.astimezone(timezone.utc)
    dt_ny = dt_utc.astimezone(NY_TZ)
    ny_min = dt_ny.hour * 60 + dt_ny.minute
    utc_min = dt_utc.hour * 60 + dt_utc.minute

    if 9 * 60 + 30 <= ny_min < 16 * 60:
        sess = "US_RTH"
    elif 0 <= utc_min < 8 * 60:
        sess = "ASIA"
    elif 8 * 60 <= utc_min < 14 * 60 + 30:
        sess = "EU_LONDON"
    else:
        sess = "OFF_PEAK"

    m = dt_utc.minute
    nh = (dt_utc.hour + 1) % 24 if m >= 30 else dt_utc.hour
    tier = "8H_MAJOR" if nh % 8 == 0 else ("4H_MID" if nh % 4 == 0 else "1H_MINOR")

    b_ex, s_ex = buy_exchange.lower(), sell_exchange.lower()
    size_mult = min(
        SESSION_SIZE_MULT.get(b_ex, {}).get(sess, 0.70),
        SESSION_SIZE_MULT.get(s_ex, {}).get(sess, 0.70),
    )

    force_maker = (
        ("gate" in (b_ex, s_ex) and (is_longtail or target_notional_u > 1000.0))
        or ("aster" in (b_ex, s_ex) and (is_longtail or target_notional_u > 1000.0))
        or ("okx" in (b_ex, s_ex) and (is_longtail or (sess == "OFF_PEAK" and min_depth20_u < 20_000.0)))
        or ("bitget" in (b_ex, s_ex) and sess == "OFF_PEAK" and target_notional_u > 1500.0)
        or (is_longtail and sess == "OFF_PEAK" and target_notional_u > 1000.0)
    )

    slip_mult, pad_bp, maker_ttl, block_open, block_close = 1.0, 0.0, None, None, None
    if m in (0, 1):
        slip_mult = {"8H_MAJOR": 1.65, "4H_MID": 1.40, "1H_MINOR": 1.25}[tier]
        pad_bp = 15.0
        if any_leg_settling_this_hour or (b_ex in POST_RESET_HIGH_RISK_EX or s_ex in POST_RESET_HIGH_RISK_EX):
            block_open = f"POST_RESET_STAMPEDE_BLACKOUT(:{m:02d},{tier})"
            block_close = f"POST_RESET_VACUUM_DELAY_EXIT_TO_07(:{m:02d},{tier})"
    elif m in (58, 59):
        slip_mult = {"8H_MAJOR": 1.25, "4H_MID": 1.18, "1H_MINOR": 1.10}[tier]
        pad_bp = 8.0
        if any_leg_settling_this_hour or "lighter" in (b_ex, s_ex):
            block_open = f"PRE_RESET_FREEZE_NO_NEW_OPEN(:{m:02d},{tier})"
    elif m in (2, 3):
        slip_mult = {"8H_MAJOR": 1.35, "4H_MID": 1.22, "1H_MINOR": 1.15}[tier]
        pad_bp = 8.0
        if tier == "8H_MAJOR" and is_longtail:
            block_open = f"POST_8H_AFTERSHOCK_LONGTAIL_BLOCK(:{m:02d})"
    elif m in (55, 56, 57):
        slip_mult = {"8H_MAJOR": 1.12, "4H_MID": 1.08, "1H_MINOR": 1.05}[tier]
        pad_bp = 3.0
        maker_ttl = 45
    elif m in (4, 5, 6) and tier == "8H_MAJOR":
        slip_mult = 1.18 if m == 5 else 1.12
        pad_bp = 3.0

    if sess == "OFF_PEAK" and "hyperliquid" in (b_ex, s_ex):
        slip_mult = round(slip_mult * 1.12, 3)

    return SessionResetGuard(
        sess, tier, round(size_mult, 2), round(slip_mult, 3), pad_bp,
        force_maker, maker_ttl, block_open, block_close,
    )


def evaluate_sentinel_s6_window(
    minute_of_hour: int,
    *,
    dom_interval_hours: int = 1,
    whitelist_passed: bool = False,
    settle_tier: str = "1H_MINOR",
    s6_feature_enabled: bool = ENABLE_S6_PRE_HOUR_SNIPE_DEFAULT,
) -> str:
    """C-03 统一裁决：默认关闭 S6；1h 白名单落 :46~:48 (最晚不超 :54)；4h 走独立 :15~:35；:55~:59 硬静默。"""
    if 55 <= minute_of_hour <= 59:
        return "S6_CHASE_BANNED_FREEZE_ZONE"
    if minute_of_hour in (0, 1):
        return "SUPPRESS_NON_EMERGENCY_CLOSE"
    if (settle_tier == "8H_MAJOR" and minute_of_hour == 12) or (settle_tier != "8H_MAJOR" and minute_of_hour == 7):
        return "S6c_POST_RESET_EXIT_READY"
    if not whitelist_passed:
        return "IDLE"
    if dom_interval_hours == 4 and 15 <= minute_of_hour <= 35:
        return "MODE2_LOCKED_TWAP_4H_ALLOW"
    if dom_interval_hours == 1 and 46 <= minute_of_hour <= 48:
        return "S6_PRE_HOUR_SNIPE_ALLOW"
    if s6_feature_enabled and dom_interval_hours == 1 and 46 <= minute_of_hour <= 54:
        return "S6_PRE_HOUR_SNIPE_ALLOW"
    return "IDLE"


@dataclass(frozen=True, slots=True)
class PostSettleExitClockDecision:
    action: str                 # "FORBID_MARK_PRICE_WAIT" | "HOLD_WAIT_OPTIMAL_WINDOW" | "EXIT_OPTIMAL_WINDOW" | "FORCE_EXIT_PRE_SETTLE"
    forbid_mark_price: bool
    optimal_window_min: tuple[int, int]
    detail: str


def evaluate_post_settle_exit_clock(
    *,
    seconds_since_settle: float,
    regime: str,                # "NORMAL" | "HIGH_FR_1H_SCE" | "CAP_EXPANDED" | "ACCEL_SWITCH" | "DECEL_SWITCH"
) -> PostSettleExitClockDecision:
    """v2.2 §3.3/§3.4 结算后 +60s 禁 mark_price 滞后保护 + 5 体制分钟级平仓时钟（对接 semi_signal_engine.py:L8680）。"""
    r = regime.strip().upper()
    if r == "DECEL_SWITCH":
        return PostSettleExitClockDecision("FORCE_EXIT_PRE_SETTLE", False, (0, 0), "减速切频（1h->4h/8h）须在结算前强平锁利")
    if 0.0 <= seconds_since_settle < float(MARK_LAG_GUARD_SECONDS):
        return PostSettleExitClockDecision("FORBID_MARK_PRICE_WAIT", True, (1, 2), "结算后 [0s,+60s] 严禁引用滞后 mark_price 触发平仓，仅信 BBO")
    mins = seconds_since_settle / 60.0
    if r == "HIGH_FR_1H_SCE":
        if mins < 2.0:
            return PostSettleExitClockDecision("HOLD_WAIT_OPTIMAL_WINDOW", False, (9, 12), "极高息/1h/SCE 严禁 +0~2m 真空踩踏")
        if 9.0 <= mins <= 12.0:
            return PostSettleExitClockDecision("EXIT_OPTIMAL_WINDOW", False, (9, 12), "命中极高息/1h/SCE 黄金平仓窗 (+9~12m)")
        return PostSettleExitClockDecision("HOLD_WAIT_OPTIMAL_WINDOW", False, (9, 12), "等待 +9~12m 黄金平仓窗")
    if r == "CAP_EXPANDED":
        if 14.0 <= mins <= 60.0:
            return PostSettleExitClockDecision("EXIT_OPTIMAL_WINDOW", False, (14, 60), "命中超扩上限平仓窗 (+14~60m)")
        return PostSettleExitClockDecision("HOLD_WAIT_OPTIMAL_WINDOW", False, (14, 60), "等待 +14~60m 超扩上限回归")
    if r == "ACCEL_SWITCH":
        if 5.0 <= mins <= 6.0:
            return PostSettleExitClockDecision("EXIT_OPTIMAL_WINDOW", False, (5, 6), "命中加速切频黄金平仓窗 (+5~6m)")
        return PostSettleExitClockDecision("HOLD_WAIT_OPTIMAL_WINDOW", False, (5, 6), "等待 +5~6m 加速切频回归")
    if 1.0 <= mins <= 2.0:
        return PostSettleExitClockDecision("EXIT_OPTIMAL_WINDOW", False, (1, 2), "命中常态黄金平仓窗 (+1~2m)")
    return PostSettleExitClockDecision("HOLD_WAIT_OPTIMAL_WINDOW", False, (1, 2), "常态时钟窗口外")


def run_module_selftest() -> bool:
    assert date(2026, 7, 2) not in nyse_early_close_dates(2026)
    assert is_krx_or_tse_open(datetime(2026, 10, 1, 1, 30, tzinfo=timezone.utc), "KRX") is True   # 10:30 KST
    assert is_krx_or_tse_open(datetime(2026, 10, 1, 3, 0, tzinfo=timezone.utc), "TSE") is False   # 12:00 JST 午休
    assert is_krx_or_tse_open(datetime(2026, 10, 1, 4, 30, tzinfo=timezone.utc), "TSE") is True   # 13:30 JST
    g00 = evaluate_session_and_reset_guard(
        ts_utc=datetime(2026, 10, 1, 8, 0, tzinfo=timezone.utc),
        buy_exchange="binance", sell_exchange="gate", min_depth20_u=25000.0,
        target_notional_u=1500.0, any_leg_settling_this_hour=True,
    )
    assert g00.block_open_reason is not None and g00.slip_multiplier == 1.65
    g_off = evaluate_session_and_reset_guard(
        ts_utc=datetime(2026, 10, 1, 22, 30, tzinfo=timezone.utc),
        buy_exchange="binance", sell_exchange="gate", min_depth20_u=25000.0,
        target_notional_u=1500.0, any_leg_settling_this_hour=False,
    )
    assert g_off.session == "OFF_PEAK" and g_off.size_multiplier == 0.50
    assert evaluate_sentinel_s6_window(56, whitelist_passed=True) == "S6_CHASE_BANNED_FREEZE_ZONE"
    assert evaluate_sentinel_s6_window(7, settle_tier="1H_MINOR") == "S6c_POST_RESET_EXIT_READY"
    assert evaluate_sentinel_s6_window(20, dom_interval_hours=4, whitelist_passed=True) == "MODE2_LOCKED_TWAP_4H_ALLOW"
    clk0 = evaluate_post_settle_exit_clock(seconds_since_settle=30.0, regime="HIGH_FR_1H_SCE")
    assert clk0.forbid_mark_price and clk0.action == "FORBID_MARK_PRICE_WAIT"
    clk10 = evaluate_post_settle_exit_clock(seconds_since_settle=600.0, regime="HIGH_FR_1H_SCE")
    assert clk10.action == "EXIT_OPTIMAL_WINDOW"
    return True
