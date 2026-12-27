# module: m09_guardian_r6_r7_r8_and_feedback_loop
# huice-module: m09
"""Huice v2.3 m09: 持仓期 R6/R7/R8 退出护栏(含 4h T_settle+90m 余震盾) + 60m 有界环形窗 + feedback CLOSE 回写（纯标准库）。"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

MODE2_FADE_NET_FR_HOURLY_PCT = 0.015
MODE2_HL_FADE_NET_FR_HOURLY_PCT = 0.002
MODE2_CARRY_PEAK_MIN_HOURLY_PCT = 0.025
MODE3_SLOWLEG_RETREAT_WINDOW_MS = 60 * 60 * 1000
S2B_SQUEEZE_MIN_ADVERSE_PCT = 1.80
S2B_NEVER_RELAXED_FLOOR_PCT = 0.50
S2B_MAX_RETRACE_RATIO = 0.20
S2B_MIN_SPAN_MINUTES = 55.0
S4_HARD_CAP_FF_PCT = 3.50
S4_HARD_CAP_SF_PCT = 3.00
LOCKED_TWAP_4H_GUARD_POST_SETTLE_MIN = 90.0


@dataclass(slots=True)
class AdverseDevRollingWindow:
    ring: deque[tuple[float, float]] = field(default_factory=lambda: deque(maxlen=240))
    window_seconds: float = 3600.0

    def push(self, mono_s: float, adverse_dev_pct: float) -> None:
        self.ring.append((float(mono_s), float(adverse_dev_pct)))
        cutoff = float(mono_s) - self.window_seconds
        while len(self.ring) > 1 and self.ring[0][0] < cutoff:
            self.ring.popleft()

    def stats(self) -> tuple[float | None, float | None, float]:
        if not self.ring:
            return None, None, 0.0
        vals = [v for _, v in self.ring]
        return min(vals), max(vals), round(max(0.0, (self.ring[-1][0] - self.ring[0][0]) / 60.0), 2)


@dataclass(frozen=True, slots=True)
class GuardianEvidenceItem:
    rule_code: str
    severity: str       # "yellow" | "red"
    title: str
    detail: str


@dataclass(frozen=True, slots=True)
class GuardianEvalInputV23:
    holding: bool
    pair_type: str
    is_spot_a: bool
    is_spot_b: bool
    canon_a: str
    canon_b: str
    funding_interval_h_a: float | None = None
    funding_interval_h_b: float | None = None
    opened_at_ms: int | None = None
    locked_first_settle_ms: int | None = None   # v2.3 W5 修正：4h 余震盾精确锚定 T_settle + 90m
    open_signal_strategy: str | None = None
    open_signal_trigger_mode: str | None = None
    interval_transition_a_phase: str | None = None
    interval_transition_a_switch_at_ms: int | None = None
    interval_transition_b_phase: str | None = None
    interval_transition_b_switch_at_ms: int | None = None
    adverse_60m_min_pct: float | None = None
    adverse_60m_peak_pct: float | None = None
    adverse_60m_span_minutes: float = 0.0
    peak_hourly_net_fr_pct: float | None = None


def evaluate_v23_post_entry_exit_rules(
    *,
    inp: GuardianEvalInputV23,
    f24_pct: float | None,
    adverse_dev: float | None,
    now_ms: int,
) -> tuple[list[GuardianEvidenceItem], bool]:
    out: list[GuardianEvidenceItem] = []
    fast_red = False
    if not inp.holding:
        return out, fast_red

    strat = (inp.open_signal_strategy or "").upper()
    tmode = (inp.open_signal_trigger_mode or "").upper()
    is_mode2 = ("CONFLUENCE" in strat) or ("CARRY" in strat) or ("MODE2" in tmode)
    is_hl = inp.canon_a.lower() == "hyperliquid" or inp.canon_b.lower() == "hyperliquid"
    iv_a, iv_b = inp.funding_interval_h_a, inp.funding_interval_h_b
    dom_iv = max(v for v in (iv_a, iv_b) if v is not None) if (iv_a is not None or iv_b is not None) else None

    # R6-MODE2-FADE
    if f24_pct is not None:
        hr_net = f24_pct / 24.0
        had_carry = is_mode2 or (inp.peak_hourly_net_fr_pct is not None and inp.peak_hourly_net_fr_pct >= MODE2_CARRY_PEAK_MIN_HOURLY_PCT)
        fade_th = MODE2_HL_FADE_NET_FR_HOURLY_PCT if (is_hl and not is_mode2) else MODE2_FADE_NET_FR_HOURLY_PCT
        if had_carry and (-0.40 < f24_pct) and (hr_net < fade_th):
            out.append(GuardianEvidenceItem("R6-MODE2-FADE", "yellow", "Mode② 资费退潮切轨", f"净资费 {hr_net*100:+.2f}bp/h < +{fade_th*100:.1f}bp/h"))

    # R7-MODE3-SLOWLEG (单拍直通红警)
    if (not inp.is_spot_a) and (not inp.is_spot_b) and iv_a is not None and iv_b is not None and abs(iv_a - iv_b) >= 2.0:
        slow_phase, slow_sw = (inp.interval_transition_a_phase, inp.interval_transition_a_switch_at_ms) if iv_a > iv_b else (inp.interval_transition_b_phase, inp.interval_transition_b_switch_at_ms)
        if slow_phase in ("ESCALATING", "JUST_ESCALATED"):
            rem_ms = (slow_sw - now_ms) if slow_sw is not None else None
            if slow_phase == "JUST_ESCALATED" or (rem_ms is not None and rem_ms <= MODE3_SLOWLEG_RETREAT_WINDOW_MS):
                fast_red = True
                out.append(GuardianEvidenceItem("R7-MODE3-SLOWLEG", "red", "Mode③ 慢腿 <=1h 升频撤退", "60s 内 Safe Close"))

    # R8-S4-CAP & R8-S2B-SQUEEZE（4h 拍前锁息精确锚定 T_settle + 90m 豁免 S2-B，永久保留 S4）
    guard_anchor_ms = inp.locked_first_settle_ms if inp.locked_first_settle_ms else inp.opened_at_ms
    in_4h_twap_guard = (
        ("LOCKED_TWAP" in tmode)
        and (dom_iv is not None and dom_iv >= 4.0)
        and (guard_anchor_ms is not None and now_ms < guard_anchor_ms + int(LOCKED_TWAP_4H_GUARD_POST_SETTLE_MIN * 60_000))
    )
    if adverse_dev is not None and adverse_dev > 0.0:
        s4_cap = S4_HARD_CAP_SF_PCT if (inp.is_spot_a or inp.is_spot_b or "SF" in inp.pair_type.upper()) else S4_HARD_CAP_FF_PCT
        if adverse_dev >= s4_cap:
            fast_red = True
            out.append(GuardianEvidenceItem("R8-S4-CAP", "red", "触及 S4 灾难封顶", f"+{adverse_dev:.2f}% >= +{s4_cap:.2f}%"))
        elif (
            not in_4h_twap_guard
            and adverse_dev >= S2B_SQUEEZE_MIN_ADVERSE_PCT
            and inp.adverse_60m_span_minutes >= S2B_MIN_SPAN_MINUTES
            and inp.adverse_60m_min_pct is not None
            and inp.adverse_60m_peak_pct is not None
            and inp.adverse_60m_peak_pct > 0.0
        ):
            retrace = (inp.adverse_60m_peak_pct - adverse_dev) / max(inp.adverse_60m_peak_pct, 1e-6)
            if inp.adverse_60m_min_pct >= S2B_NEVER_RELAXED_FLOOR_PCT and retrace <= S2B_MAX_RETRACE_RATIO:
                out.append(GuardianEvidenceItem("R8-S2B-SQUEEZE", "red", "60m 零回撤挤压断臂", f"+{adverse_dev:.2f}%"))

    return out, fast_red


def build_feedback_close_payload(
    *,
    card_id: str,
    open_snapshot_id: int,
    exit_rule: str,
    realized_pnl_usdt: float,
    opened_at_ms: int,
    closed_at_ms: int,
    open_signal_strategy: str | None = None,
    open_signal_trigger_mode: str | None = None,
) -> dict[str, Any]:
    return {
        "event": "CLOSE",
        "card_id": card_id,
        "open_snapshot_id": int(open_snapshot_id),
        "exit_rule": exit_rule or "MANUAL_OR_TARGET_CLOSE",
        "realized_pnl_usdt": round(float(realized_pnl_usdt), 4),
        "hold_minutes": round(max(0.0, (closed_at_ms - opened_at_ms) / 60_000.0), 2),
        "open_signal_strategy": open_signal_strategy,
        "open_signal_trigger_mode": open_signal_trigger_mode,
        "closed_at_utc": datetime.fromtimestamp(closed_at_ms / 1000.0, tz=timezone.utc).isoformat(),
    }


def run_module_selftest() -> bool:
    t_settle = 1_790_000_000_000
    # 4h 锁息单在 T_settle + 60m (余震峰) 自动豁免 R8-S2B，但触 S4-350bp 仍单拍直通红警
    inp = GuardianEvalInputV23(
        holding=True, pair_type="FF", is_spot_a=False, is_spot_b=False, canon_a="binance", canon_b="gate",
        funding_interval_h_a=4.0, funding_interval_h_b=4.0,
        opened_at_ms=t_settle - 45 * 60_000, locked_first_settle_ms=t_settle,
        open_signal_trigger_mode="MODE2_UNPRICED_LOCKED_TWAP",
        adverse_60m_min_pct=0.80, adverse_60m_peak_pct=2.20, adverse_60m_span_minutes=60.0,
    )
    items_s2b, _ = evaluate_v23_post_entry_exit_rules(inp=inp, f24_pct=0.50, adverse_dev=2.10, now_ms=t_settle + 60 * 60_000)
    assert not any(i.rule_code == "R8-S2B-SQUEEZE" for i in items_s2b)
    items_s4, fast_red = evaluate_v23_post_entry_exit_rules(inp=inp, f24_pct=0.50, adverse_dev=3.60, now_ms=t_settle + 60 * 60_000)
    assert fast_red and any(i.rule_code == "R8-S4-CAP" for i in items_s4)
    cb = build_feedback_close_payload(
        card_id="c1", open_snapshot_id=42, exit_rule="R7-MODE3-SLOWLEG",
        realized_pnl_usdt=12.5, opened_at_ms=1_790_000_000_000, closed_at_ms=1_790_003_600_000,
    )
    assert cb["event"] == "CLOSE" and cb["hold_minutes"] == 60.0
    return True
