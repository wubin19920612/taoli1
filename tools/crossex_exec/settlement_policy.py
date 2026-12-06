"""1h 分级资金费截止策略与逐腿独立 T_i - W_i 结算守卫（纯 Decimal，零 I/O）。

确认规则：
- 4h / 8h（interval > 3600）或缺失/非法/高费率 1h（|rate| > 10bp）：维持严格 1800s 开仓前避让 / 300s 强制平仓；
- 1h 低费率（0 < interval <= 3600 且 |rate| <= 10bp = 0.0010）：600s 开仓前避让 / 180s 强制平仓；
- 跨结算免强平开关初期强制关闭（cross_settlement_exempt 固定 False）；
- 持仓期间保留持久化最早未结算截止时间 min(persisted_deadline, old_deadline, new_deadline)，
  防止越过整点或刷新缺失字段把严格截止冲掉或放宽。
"""
from decimal import Decimal

from tools.fill_sim.core import dec


STANDARD_OPEN_BUFFER_SECONDS = 1800
STANDARD_EXIT_BUFFER_SECONDS = 300
HOURLY_INTERVAL_SECONDS = dec("3600")
HOURLY_LOW_RATE_CAP = dec("0.0010")  # 10 bp
HOURLY_OPEN_BUFFER_SECONDS = 600
HOURLY_EXIT_BUFFER_SECONDS = 180


def _finite_dec(value, *, label="funding_unknown_or_near") -> Decimal:
    if value is None or isinstance(value, bool):
        raise ValueError(label)
    try:
        d = dec(value)
    except Exception:
        raise ValueError(label) from None
    if not d.is_finite():
        raise ValueError(label)
    return d


def _is_low_rate_hourly(schedule, *, require_history_ok: bool) -> bool:
    if not isinstance(schedule, dict):
        return False
    if require_history_ok and schedule.get("history_ok") is not True:
        return False
    raw_interval = schedule.get("interval")
    raw_rate = schedule.get("rate")
    if (raw_interval is None or raw_rate is None
            or isinstance(raw_interval, bool) or isinstance(raw_rate, bool)):
        return False
    try:
        interval = dec(raw_interval)
        rate = dec(raw_rate)
    except Exception:
        return False
    if not (interval.is_finite() and rate.is_finite() and interval > 0):
        return False
    return interval <= HOURLY_INTERVAL_SECONDS and abs(rate) <= HOURLY_LOW_RATE_CAP


def open_buffer_seconds(schedule, *, cross_settlement_exempt: bool = False) -> int:
    """返回单腿开仓避让窗口（秒）：1h 低费率 600s，其余（高费率 1h / 4h / 8h / 缺字段）1800s。"""
    if cross_settlement_exempt:
        raise ValueError("cross_settlement_exempt_not_supported")
    if _is_low_rate_hourly(schedule, require_history_ok=True):
        return HOURLY_OPEN_BUFFER_SECONDS
    return STANDARD_OPEN_BUFFER_SECONDS


def exit_buffer_seconds(schedule, *, cross_settlement_exempt: bool = False) -> int:
    """返回单腿持仓强制平仓避让窗口（秒）：1h 低费率 180s，其余（高费率 1h / 4h / 8h / 缺字段）300s。"""
    if cross_settlement_exempt:
        raise ValueError("cross_settlement_exempt_not_supported")
    if _is_low_rate_hourly(schedule, require_history_ok=False):
        return HOURLY_EXIT_BUFFER_SECONDS
    return STANDARD_EXIT_BUFFER_SECONDS


def leg_open_deadline(schedule) -> Decimal:
    if not isinstance(schedule, dict):
        raise ValueError("funding_unknown_or_near")
    nxt = _finite_dec(schedule.get("next"))
    return nxt - open_buffer_seconds(schedule)


def leg_exit_deadline(schedule) -> Decimal:
    if not isinstance(schedule, dict):
        raise ValueError("funding_unknown_or_near")
    nxt = _finite_dec(schedule.get("next"))
    return nxt - exit_buffer_seconds(schedule)


def earliest_exit_deadline(funding_list, *, persisted_deadline=None) -> Decimal:
    """逐腿独立校验并计算 T_i - W_i 取最早值，再与持久化最早未结算截止取 min；非有限/空列表必抛错。"""
    if not isinstance(funding_list, (list, tuple)) or not funding_list:
        raise ValueError("funding_unknown_or_near")
    computed = min(leg_exit_deadline(s) for s in funding_list)
    if persisted_deadline is not None:
        return min(_finite_dec(persisted_deadline), computed)
    return computed


def min_next_funding_seconds(funding_list, now) -> Decimal:
    """安全校验两腿有限 next 并返回 min(next - now)；坏数据抛出 funding_unknown_or_near。"""
    if not isinstance(funding_list, (list, tuple)) or not funding_list:
        raise ValueError("funding_unknown_or_near")
    now_d = _finite_dec(now)
    return min(_finite_dec(s.get("next") if isinstance(s, dict) else None) - now_d for s in funding_list)


def is_funding_near_open(funding_list, now) -> bool:
    """任一腿剩余结算时间严格小于该腿 open_buffer_seconds（或数据损坏）即禁止开仓。"""
    try:
        if not isinstance(funding_list, (list, tuple)) or not funding_list:
            return True
        now_d = _finite_dec(now)
        for s in funding_list:
            if not isinstance(s, dict):
                return True
            nxt = _finite_dec(s.get("next"))
            if nxt - now_d < open_buffer_seconds(s):
                return True
        return False
    except Exception:
        return True


def is_funding_near_exit(funding_list, now, *, persisted_deadline=None) -> bool:
    """任一腿或持久化最早未结算截止已进入强制退出窗口（now > T_i - W_i）；坏数据一律 fail-closed 触发退出。"""
    try:
        deadline = earliest_exit_deadline(funding_list, persisted_deadline=persisted_deadline)
        now_d = _finite_dec(now)
        return now_d > deadline
    except Exception:
        return True


def merge_refreshed_funding(old_funding, new_funding, *, persisted_deadline=None) -> tuple[list[dict], float]:
    """持仓刷新资金费时合并双腿数据：
    - next 取 min(old, new)，防止越过整点后滚推隐藏过期；
    - rate / interval 严格以新响应为准（若新响应缺失字段则置 None 走严格 300s 档，绝不沿用陈旧低费率）；
    - 持久化截止取 min(persisted_deadline, 刷新前逐腿截止, 刷新后逐腿截止)，只收紧不放宽。
    """
    if (not isinstance(old_funding, (list, tuple)) or not isinstance(new_funding, (list, tuple))
            or len(old_funding) != len(new_funding) or not old_funding):
        raise ValueError("funding_unavailable")
    old_deadline = earliest_exit_deadline(old_funding, persisted_deadline=persisted_deadline)
    merged = []
    for old, new in zip(old_funding, new_funding):
        if not isinstance(old, dict) or not isinstance(new, dict):
            raise ValueError("funding_unavailable")
        old_next = _finite_dec(old.get("next"), label="funding_unavailable")
        new_next = _finite_dec(new.get("next"), label="funding_unavailable")
        row = dict(old)
        row["next"] = float(min(old_next, new_next))
        # 严格以新响应为准；缺字段则显式置 None，强制退回 300s 严格档。
        row["rate"] = new.get("rate")
        row["interval"] = new.get("interval")
        if "captured_at" in new and new.get("captured_at") is not None:
            row["captured_at"] = new["captured_at"]
        merged.append(row)
    new_deadline = earliest_exit_deadline(merged, persisted_deadline=old_deadline)
    return merged, float(new_deadline)
