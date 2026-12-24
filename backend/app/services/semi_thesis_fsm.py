"""半自动机会队列重构（P0-b）：论点存续状态机（防 180s 蒸发/GAP 瞬断抗抖/锚点漂移/跨结算核验）与独立推送策略器。

所有内存容器严格有界并登记至 backend/app/runtime/cache_census.py。
"""
from __future__ import annotations

from collections import OrderedDict, deque
from dataclasses import dataclass, field
from datetime import UTC, datetime
from math import isfinite
from typing import Any
from uuid import uuid4

from app.services.semi_queue_valuator import (
    H_STAR_SWITCH_CONFIRM_TICKS,
    H_STAR_SWITCH_MARGIN_PCT,
    PRIMARY_MIN_HOLD_SECONDS,
    PRIMARY_SWITCH_CONFIRM_TICKS,
    required_primary_switch_delta,
)

# ========== 论点状态机常量 ==========
MAX_ACTIVE_GROUPS = 512
MAX_RECENTLY_CLOSED_GROUPS = 256
MAX_PREV_LEG_MIDS = 4_000
MAX_AUX_STREAKS = 512
MAX_PUSH_GROUPS = 512

REVIVE_WINDOW_SECONDS = 600.0  # CLOSED 后 10m 内重入复活原 wave（不重推）
MIN_GRACE_SECONDS = 30.0
WEAK_MAX_DURATION_SECONDS = 90.0
COOL_MAX_DURATION_SECONDS = 1_800.0  # 30m 未复苏转 CLOSED
HIGH_SPREAD_CONFIRM_THRESHOLD_PCT = 5.0

# 家族硬寿命（秒）
FAMILY_MAX_LIFETIME_S: dict[str, float] = {
    "PULSE": 7_200.0,         # 2h
    "HYBRID": 43_200.0,       # 12h
    "CARRY": 172_800.0,       # 48h
    "WINDOW": 28_800.0,       # 结算前 2m 强制收口
    "CYCLE": 28_800.0,        # 周期边界 +1 期
    "SINGLE_CARRY": 28_800.0, # 结算前 5m 不变
}
PULSE_ANCHOR_DRIFT_START_M = 15.0
PULSE_ANCHOR_DRIFT_HALF_LIFE_M = 20.0
UPGRADE_CONFIRM_TICKS = 2

# 推送策略器常量
PUSH_GROUP_COOLDOWN_SECONDS = 1_800.0  # 同组 30m 冷却
PUSH_GLOBAL_10M_LIMIT = 4
PUSH_GLOBAL_DAILY_LIMIT = 40
PUSH_MATERIAL_REL_RATIO = 0.40
PUSH_MATERIAL_ABS_DELTA_PCT = 0.30
PUSH_QUIET_HOURS_MIN_V_STAR = 1.50


@dataclass
class WaveThesisState:
    symbol: str
    wave_id: str
    group_key: str
    tier: str  # S | J | O
    state: str  # ACTIVE | WEAK | GAP | COOL | CLOSED
    family: str
    h_star: str
    v_star: float
    primary_route_key: str
    primary_since_ms: int
    entered_at_ms: int
    last_seen_ms: int
    initial_anchor_pct: float
    last_open_spread_pct: float
    signal_id: str
    weak_since_ms: int | None = None
    gap_since_ms: int | None = None
    cool_since_ms: int | None = None
    exit_streak: int = 0
    frontier_keys: set[str] = field(default_factory=set)
    # 跨结算实结核验（CARRY / HYBRID）
    last_settled_ts_ms: int | None = None
    next_expected_settle_ms: int | None = None
    expected_settle_cf_pct: float = 0.0
    settle_miss_streak: int = 0
    revived_from_close: bool = False
    last_pushed_v_star: float | None = None
    last_pushed_ms: int | None = None
    pushed_once: bool = False
    source_version: int = 1


@dataclass(frozen=True)
class ThesisTransition:
    group_key: str
    wave_id: str
    prev_state: str
    new_state: str
    prev_tier: str
    new_tier: str
    events: tuple[str, ...]  # e.g. ("ENTER",), ("PRIMARY_SWITCH",), ("SETTLE",), ("TIER_CHANGE",), ("CLOSE",)
    should_increment_ver: bool
    reason: str = ""
    primary_switched: bool = False
    revived: bool = False


class SemiThesisStateMachine:
    """按 group_key = symbol:wave_id 维护论点存续、GAP 高位瞬断抗抖、锚点漂移、跨结算核验与粘性切路。"""

    def __init__(self) -> None:
        self._groups: OrderedDict[str, WaveThesisState] = OrderedDict()  # symbol -> active WaveThesisState
        self._recently_closed: OrderedDict[str, tuple[int, WaveThesisState]] = OrderedDict()  # symbol -> (closed_ms, state)
        self._prev_leg_mids: OrderedDict[tuple[str, str, str], tuple[int, float]] = OrderedDict()
        self._h_star_streaks: OrderedDict[str, tuple[str, int]] = OrderedDict()
        self._switch_streaks: OrderedDict[str, tuple[str, int]] = OrderedDict()
        self._upgrade_streaks: OrderedDict[str, tuple[str, int]] = OrderedDict()
        self._frontier_dom_streaks: OrderedDict[str, dict[str, int]] = OrderedDict()

    def get_active(self, symbol: str) -> WaveThesisState | None:
        return self._groups.get(symbol.strip().upper())

    def active_frontier_dom_streaks(self, symbol: str) -> dict[str, int]:
        sym = symbol.strip().upper()
        cur = self._frontier_dom_streaks.get(sym)
        if cur is None:
            while len(self._frontier_dom_streaks) >= MAX_AUX_STREAKS:
                self._frontier_dom_streaks.popitem(last=False)
            cur = {}
            self._frontier_dom_streaks[sym] = cur
        else:
            self._frontier_dom_streaks.move_to_end(sym)
        return cur

    def check_and_record_bad_tick(
        self,
        *,
        buy_key: tuple[str, str, str],
        buy_mid: float | None,
        sell_key: tuple[str, str, str],
        sell_mid: float | None,
        now_ms: int,
    ) -> bool:
        """检测单拍单腿跳变 >30% 且对侧未同向的坏 tick（同时更新有界 _prev_leg_mids）。"""
        b_jump = 0.0
        s_jump = 0.0
        prev_b = self._prev_leg_mids.get(buy_key)
        prev_s = self._prev_leg_mids.get(sell_key)
        if prev_b is not None and buy_mid is not None and isfinite(buy_mid) and buy_mid > 0 and prev_b[1] > 0:
            if 0 < (now_ms - prev_b[0]) <= 60_000:
                b_jump = (buy_mid - prev_b[1]) / prev_b[1] * 100.0
        if prev_s is not None and sell_mid is not None and isfinite(sell_mid) and sell_mid > 0 and prev_s[1] > 0:
            if 0 < (now_ms - prev_s[0]) <= 60_000:
                s_jump = (sell_mid - prev_s[1]) / prev_s[1] * 100.0

        bad_buy = abs(b_jump) > BAD_TICK_JUMP_PCT_LOCAL and (b_jump * s_jump <= 0 or abs(s_jump) < 5.0)
        bad_sell = abs(s_jump) > BAD_TICK_JUMP_PCT_LOCAL and (b_jump * s_jump <= 0 or abs(b_jump) < 5.0)
        is_bad = bad_buy or bad_sell

        if not is_bad:
            for k, v in ((buy_key, buy_mid), (sell_key, sell_mid)):
                if v is not None and isfinite(v) and v > 0:
                    while len(self._prev_leg_mids) >= MAX_PREV_LEG_MIDS and k not in self._prev_leg_mids:
                        self._prev_leg_mids.popitem(last=False)
                    self._prev_leg_mids[k] = (now_ms, float(v))
                    self._prev_leg_mids.move_to_end(k)
        return is_bad

    def detect_gap_condition(
        self,
        wave: WaveThesisState,
        *,
        buy_age_s: float | None,
        sell_age_s: float | None,
        slot_seconds: float,
        live_open_spread_pct: float | None,
        bad_tick: bool,
        counterparty_unchanged: bool = True,
    ) -> bool:
        """高位瞬断（GAP）判据：腿报价超龄、单拍跳变 >30% 且对侧未动、或价差 1 拍内从 >=5% 归零且对侧未动。"""
        max_age = max(15.0, 2.0 * float(slot_seconds))
        if (buy_age_s is not None and buy_age_s > max_age) or (sell_age_s is not None and sell_age_s > max_age):
            return True
        if bad_tick:
            return True
        if (
            wave.last_open_spread_pct >= HIGH_SPREAD_CONFIRM_THRESHOLD_PCT
            and live_open_spread_pct is not None
            and live_open_spread_pct <= 0.05
            and counterparty_unchanged
        ):
            return True
        return False

    def effective_drifted_anchor(
        self,
        wave: WaveThesisState,
        *,
        current_spread_pct: float,
        now_ms: int,
    ) -> float:
        """PULSE / HYBRID 在列 15m 后，anchor 按 20m 半衰期向现价差漂移防死高原。"""
        if wave.family not in {"PULSE", "HYBRID"}:
            return wave.initial_anchor_pct
        age_m = max(0.0, (now_ms - wave.entered_at_ms) / 60_000.0)
        if age_m <= PULSE_ANCHOR_DRIFT_START_M:
            return wave.initial_anchor_pct
        elapsed_drift_m = age_m - PULSE_ANCHOR_DRIFT_START_M
        decay = 0.5 ** (elapsed_drift_m / PULSE_ANCHOR_DRIFT_HALF_LIFE_M)
        return float(current_spread_pct) + (wave.initial_anchor_pct - float(current_spread_pct)) * decay

    def resolve_h_star_debounced(
        self,
        symbol: str,
        *,
        current_h_star: str,
        v_by_horizon: dict[str, float],
        candidate_h_star: str,
    ) -> str:
        """H* 切换需高出 >=0.10% 连续 3 拍防抖。"""
        sym = symbol.strip().upper()
        if candidate_h_star == current_h_star:
            self._h_star_streaks.pop(sym, None)
            return current_h_star
        cur_v = v_by_horizon.get(current_h_star, -1e9)
        cand_v = v_by_horizon.get(candidate_h_star, -1e9)
        if (cand_v - cur_v) < H_STAR_SWITCH_MARGIN_PCT:
            self._h_star_streaks.pop(sym, None)
            return current_h_star
        prev_h, prev_cnt = self._h_star_streaks.get(sym, ("", 0))
        cnt = (prev_cnt + 1) if prev_h == candidate_h_star else 1
        if cnt >= H_STAR_SWITCH_CONFIRM_TICKS:
            self._h_star_streaks.pop(sym, None)
            return candidate_h_star
        while len(self._h_star_streaks) >= MAX_AUX_STREAKS and sym not in self._h_star_streaks:
            self._h_star_streaks.popitem(last=False)
        self._h_star_streaks[sym] = (candidate_h_star, cnt)
        self._h_star_streaks.move_to_end(sym)
        return current_h_star

    def should_switch_primary(
        self,
        wave: WaveThesisState,
        *,
        challenger_route_key: str,
        challenger_v_star: float,
        challenger_depth_verified: bool,
        incumbent_still_valid: bool,
        incumbent_v_star: float | None,
        now_ms: int,
    ) -> bool:
        """封顶主推粘性仲裁：V*(b) >= V*(a) + max(0.15%, min(0.20*V*(a), 0.40%))、连 3 拍、已验深且驻留 >=5m（原主推入 WEAK/硬拒豁免）。"""
        sym = wave.symbol
        if challenger_route_key == wave.primary_route_key:
            self._switch_streaks.pop(sym, None)
            return False
        # 原主推命中硬垃圾或进入 WEAK：立即豁免粘性切至健康路线
        if (not incumbent_still_valid) or wave.state == "WEAK":
            self._switch_streaks.pop(sym, None)
            return True
        if not challenger_depth_verified:
            self._switch_streaks.pop(sym, None)
            return False
        hold_s = max(0.0, (now_ms - wave.primary_since_ms) / 1000.0)
        if hold_s < PRIMARY_MIN_HOLD_SECONDS:
            return False
        ref_v = incumbent_v_star if incumbent_v_star is not None else wave.v_star
        req_delta = required_primary_switch_delta(ref_v)
        if challenger_v_star < ref_v + req_delta:
            self._switch_streaks.pop(sym, None)
            return False
        prev_k, prev_cnt = self._switch_streaks.get(sym, ("", 0))
        cnt = (prev_cnt + 1) if prev_k == challenger_route_key else 1
        if cnt >= PRIMARY_SWITCH_CONFIRM_TICKS:
            self._switch_streaks.pop(sym, None)
            return True
        while len(self._switch_streaks) >= MAX_AUX_STREAKS and sym not in self._switch_streaks:
            self._switch_streaks.popitem(last=False)
        self._switch_streaks[sym] = (challenger_route_key, cnt)
        self._switch_streaks.move_to_end(sym)
        return False

    def open_or_revive_wave(
        self,
        *,
        symbol: str,
        tier: str,
        family: str,
        h_star: str,
        v_star: float,
        primary_route_key: str,
        initial_anchor_pct: float,
        open_spread_pct: float,
        frontier_keys: set[str],
        next_settle_ms: int | None,
        expected_settle_cf_pct: float,
        now_ms: int,
    ) -> tuple[WaveThesisState, ThesisTransition]:
        """新入队或 10m 内复活原 wave（复活不重新弹推）。"""
        sym = symbol.strip().upper()
        self._prune_recently_closed(now_ms)
        closed_entry = self._recently_closed.get(sym)
        revived = False
        if closed_entry is not None and (now_ms - closed_entry[0]) <= int(REVIVE_WINDOW_SECONDS * 1000):
            _, old_wave = self._recently_closed.pop(sym)
            wave = old_wave
            wave.tier = tier
            wave.state = "ACTIVE"
            wave.family = family
            wave.h_star = h_star
            wave.v_star = v_star
            wave.primary_route_key = primary_route_key
            wave.primary_since_ms = now_ms
            wave.last_seen_ms = now_ms
            wave.last_open_spread_pct = open_spread_pct
            wave.weak_since_ms = None
            wave.gap_since_ms = None
            wave.cool_since_ms = None
            wave.exit_streak = 0
            wave.frontier_keys = set(frontier_keys)
            wave.revived_from_close = True
            if next_settle_ms is not None:
                wave.next_expected_settle_ms = next_settle_ms
                wave.expected_settle_cf_pct = expected_settle_cf_pct
            revived = True
        else:
            wave_id = uuid4().hex[:10]
            wave = WaveThesisState(
                symbol=sym,
                wave_id=wave_id,
                group_key=f"{sym}:{wave_id}",
                tier=tier,
                state="ACTIVE",
                family=family,
                h_star=h_star,
                v_star=v_star,
                primary_route_key=primary_route_key,
                primary_since_ms=now_ms,
                entered_at_ms=now_ms,
                last_seen_ms=now_ms,
                initial_anchor_pct=initial_anchor_pct,
                last_open_spread_pct=open_spread_pct,
                signal_id=uuid4().hex[:16],
                frontier_keys=set(frontier_keys),
                next_expected_settle_ms=next_settle_ms,
                expected_settle_cf_pct=expected_settle_cf_pct,
            )

        while len(self._groups) >= MAX_ACTIVE_GROUPS and sym not in self._groups:
            self._groups.popitem(last=False)
        self._groups[sym] = wave
        self._groups.move_to_end(sym)
        return wave, ThesisTransition(
            group_key=wave.group_key,
            wave_id=wave.wave_id,
            prev_state="CLOSED" if revived else "NEW",
            new_state="ACTIVE",
            prev_tier="CLOSED" if revived else "NEW",
            new_tier=tier,
            events=("ENTER",),
            should_increment_ver=True,
            reason="10m 内复活原波次" if revived else "新论点入队",
            revived=revived,
        )

    def advance_wave(
        self,
        wave: WaveThesisState,
        *,
        proposed_tier: str,  # S | J | O | DROPPED
        v_star: float,
        v_by_horizon: dict[str, float],
        candidate_h_star: str,
        family: str,
        open_spread_pct: float | None,
        new_primary_route_key: str,
        challenger_depth_verified: bool,
        incumbent_still_valid: bool,
        incumbent_v_star: float | None,
        frontier_keys: set[str],
        hard_rejected_reason: str | None,
        gap_detected: bool,
        both_legs_fresh: bool,
        slot_seconds: float,
        realized_settle_cf_pct: float | None = None,
        next_settle_ms: int | None = None,
        expected_settle_cf_pct: float | None = None,
        minutes_to_window_settle: float | None = None,
        now_ms: int,
    ) -> ThesisTransition:
        """推进在途波次 1 拍状态机：处理硬拒、GAP 抗抖、硬寿命、跨结算 SETTLE、升层确认、主推切换与 WEAK/COOL 收口。"""
        sym = wave.symbol
        prev_state = wave.state
        prev_tier = wave.tier
        prev_v = wave.v_star
        prev_frontier = set(wave.frontier_keys)
        events: list[str] = []
        primary_switched = False
        reason = ""

        # 1) 命中硬垃圾清单：1 拍直接 CLOSED（无需防抖）
        if hard_rejected_reason:
            return self._close_wave(wave, now_ms=now_ms, reason=f"命中硬垃圾清单({hard_rejected_reason})")

        # 2) GAP 行情瞬断冻结：绝不误撤，仅超 T_gap 才转 WEAK/CLOSED
        if gap_detected:
            if wave.state != "GAP":
                wave.state = "GAP"
                wave.gap_since_ms = now_ms
            t_gap_s = 45.0 if wave.family == "PULSE" else 120.0
            if wave.v_star >= 1.50:
                t_gap_s += 60.0
            gap_elapsed_s = max(0.0, (now_ms - (wave.gap_since_ms or now_ms)) / 1000.0)
            if gap_elapsed_s >= t_gap_s:
                return self._close_wave(wave, now_ms=now_ms, reason=f"行情瞬断超宽限({int(gap_elapsed_s)}s >= {int(t_gap_s)}s)")
            return ThesisTransition(
                group_key=wave.group_key,
                wave_id=wave.wave_id,
                prev_state=prev_state,
                new_state="GAP",
                prev_tier=prev_tier,
                new_tier=wave.tier,
                events=(),
                should_increment_ver=False,
                reason="行情瞬断冻结保护(GAP)",
            )
        else:
            if wave.state == "GAP":
                wave.state = "ACTIVE"
                wave.gap_since_ms = None

        # 3) 硬寿命与窗口强制收口
        age_s = max(0.0, (now_ms - wave.entered_at_ms) / 1000.0)
        max_life_s = FAMILY_MAX_LIFETIME_S.get(wave.family, 43_200.0)
        if age_s >= max_life_s:
            return self._close_wave(wave, now_ms=now_ms, reason=f"{wave.family} 达硬寿命上限({int(max_life_s // 3600)}h)")
        if wave.family == "WINDOW" and minutes_to_window_settle is not None and minutes_to_window_settle <= 2.0:
            return self._close_wave(wave, now_ms=now_ms, reason="WINDOW 距结算 <= 2m 强制收口")
        if wave.family == "SINGLE_CARRY" and minutes_to_window_settle is not None and minutes_to_window_settle <= 5.0:
            return self._close_wave(wave, now_ms=now_ms, reason="SINGLE_CARRY 距结算 <= 5m 收口")

        # 4) 跨 8h/周期结算：单 wave 延续 + 自动记录 SETTLE 快照 + CARRY/HYBRID 实结核验
        if (
            wave.next_expected_settle_ms is not None
            and now_ms >= wave.next_expected_settle_ms
            and (wave.last_settled_ts_ms is None or wave.next_expected_settle_ms > wave.last_settled_ts_ms)
        ):
            wave.last_settled_ts_ms = wave.next_expected_settle_ms
            events.append("SETTLE")
            if wave.family in {"CARRY", "HYBRID"} and realized_settle_cf_pct is not None and wave.expected_settle_cf_pct > 0.0:
                if realized_settle_cf_pct < 0.50 * wave.expected_settle_cf_pct:
                    wave.settle_miss_streak += 1
                else:
                    wave.settle_miss_streak = 0
            if next_settle_ms is not None and next_settle_ms > now_ms:
                wave.next_expected_settle_ms = next_settle_ms
                if expected_settle_cf_pct is not None:
                    wave.expected_settle_cf_pct = expected_settle_cf_pct
            else:
                wave.next_expected_settle_ms = None
        elif wave.next_expected_settle_ms is None and next_settle_ms is not None and next_settle_ms > now_ms:
            wave.next_expected_settle_ms = next_settle_ms
            if expected_settle_cf_pct is not None:
                wave.expected_settle_cf_pct = expected_settle_cf_pct

        # CARRY/HYBRID 连续 2 期结算实结 < 预测 50%：强迫降层
        if wave.family in {"CARRY", "HYBRID"} and wave.settle_miss_streak >= 2:
            if proposed_tier == "S":
                proposed_tier = "J"
            elif proposed_tier == "J":
                proposed_tier = "O"
            reason = "连续 2 期结算实结低于预测 50% 自动降层"

        # 5) H* 防抖更新
        resolved_h = self.resolve_h_star_debounced(
            sym,
            current_h_star=wave.h_star,
            v_by_horizon=v_by_horizon,
            candidate_h_star=candidate_h_star,
        )
        wave.h_star = resolved_h
        if wave.family not in {"WINDOW", "CYCLE", "SINGLE_CARRY"}:
            wave.family = "PULSE" if resolved_h == "1h" else ("HYBRID" if resolved_h == "4h" else "CARRY")
        else:
            wave.family = family

        # 6) 升层需连续 2 拍确认（O→J / J→S）
        tier_rank = {"DROPPED": 0, "O": 1, "J": 2, "S": 3}
        effective_tier = proposed_tier
        if tier_rank.get(proposed_tier, 0) > tier_rank.get(wave.tier, 0):
            prev_up, prev_cnt = self._upgrade_streaks.get(sym, ("", 0))
            cnt = (prev_cnt + 1) if prev_up == proposed_tier else 1
            if cnt >= UPGRADE_CONFIRM_TICKS:
                self._upgrade_streaks.pop(sym, None)
                effective_tier = proposed_tier
            else:
                while len(self._upgrade_streaks) >= MAX_AUX_STREAKS and sym not in self._upgrade_streaks:
                    self._upgrade_streaks.popitem(last=False)
                self._upgrade_streaks[sym] = (proposed_tier, cnt)
                self._upgrade_streaks.move_to_end(sym)
                effective_tier = wave.tier
        else:
            self._upgrade_streaks.pop(sym, None)

        # 7) 存续跌破判定（WEAK / N_exit / min_grace / 高位双腿新鲜确认 / COOL 30m）
        if effective_tier == "DROPPED" or tier_rank.get(effective_tier, 0) < tier_rank.get(wave.tier, 0):
            n_exit = 4 if slot_seconds <= 10.0 else 3
            if wave.last_open_spread_pct >= HIGH_SPREAD_CONFIRM_THRESHOLD_PCT:
                n_exit += 2
            # 保护：未过 min_grace=30s 或高位且双腿未同步新鲜时暂不计撤除
            if age_s < MIN_GRACE_SECONDS:
                wave.state = "WEAK"
                wave.weak_since_ms = wave.weak_since_ms or now_ms
                wave.last_seen_ms = now_ms
                wave.v_star = v_star
                return ThesisTransition(
                    group_key=wave.group_key,
                    wave_id=wave.wave_id,
                    prev_state=prev_state,
                    new_state="WEAK",
                    prev_tier=prev_tier,
                    new_tier=wave.tier,
                    events=tuple(events),
                    should_increment_ver=False,
                    reason="最短驻留宽限期内暂保持 WEAK",
                )
            if wave.last_open_spread_pct >= HIGH_SPREAD_CONFIRM_THRESHOLD_PCT and not both_legs_fresh:
                wave.state = "GAP"
                wave.gap_since_ms = wave.gap_since_ms or now_ms
                return ThesisTransition(
                    group_key=wave.group_key,
                    wave_id=wave.wave_id,
                    prev_state=prev_state,
                    new_state="GAP",
                    prev_tier=prev_tier,
                    new_tier=wave.tier,
                    events=tuple(events),
                    should_increment_ver=False,
                    reason="高位(>=5%)撤除缺双腿新鲜确认，冻结 GAP",
                )

            wave.state = "WEAK"
            wave.weak_since_ms = wave.weak_since_ms or now_ms
            wave.exit_streak += 1
            weak_dur_s = max(0.0, (now_ms - wave.weak_since_ms) / 1000.0)
            if wave.exit_streak >= n_exit or weak_dur_s >= WEAK_MAX_DURATION_SECONDS:
                wave.exit_streak = 0
                wave.weak_since_ms = None
                if effective_tier == "DROPPED":
                    return self._close_wave(wave, now_ms=now_ms, reason="跌破存续水位确认收口")
                wave.tier = effective_tier
                events.append("TIER_CHANGE")
                if effective_tier == "O":
                    wave.state = "COOL"
                    wave.cool_since_ms = now_ms
                else:
                    wave.state = "ACTIVE"
        else:
            wave.exit_streak = 0
            wave.weak_since_ms = None
            if effective_tier != wave.tier:
                wave.tier = effective_tier
                events.append("TIER_CHANGE")
            if wave.state == "COOL":
                if wave.tier in {"S", "J"}:
                    wave.state = "ACTIVE"
                    wave.cool_since_ms = None
                else:
                    cool_elapsed_s = max(0.0, (now_ms - (wave.cool_since_ms or now_ms)) / 1000.0)
                    if cool_elapsed_s >= COOL_MAX_DURATION_SECONDS:
                        return self._close_wave(wave, now_ms=now_ms, reason="COOL 钝化 30m 未复苏收口")
            else:
                wave.state = "ACTIVE"

        # 8) 主推封顶粘性切换（切路线不撤旧卡、不弹推）
        if new_primary_route_key and self.should_switch_primary(
            wave,
            challenger_route_key=new_primary_route_key,
            challenger_v_star=v_star,
            challenger_depth_verified=challenger_depth_verified,
            incumbent_still_valid=incumbent_still_valid,
            incumbent_v_star=incumbent_v_star,
            now_ms=now_ms,
        ):
            wave.primary_route_key = new_primary_route_key
            wave.primary_since_ms = now_ms
            primary_switched = True
            events.append("PRIMARY_SWITCH")

        # 9) 实质变动判定（控制 ver / SQLite 写放大：tier/主推/前沿成员变化或 V* ±20%）
        v_changed_20pct = (
            abs(v_star - prev_v) >= 0.20 * max(0.20, abs(prev_v))
        )
        frontier_changed = frontier_keys != prev_frontier
        should_inc_ver = bool(
            (wave.tier != prev_tier)
            or primary_switched
            or frontier_changed
            or v_changed_20pct
        )
        if v_changed_20pct and not events:
            events.append("MATERIAL")

        wave.v_star = v_star
        wave.last_seen_ms = now_ms
        if open_spread_pct is not None and isfinite(open_spread_pct):
            wave.last_open_spread_pct = float(open_spread_pct)
        wave.frontier_keys = set(frontier_keys)
        if should_inc_ver:
            wave.source_version += 1
        self._groups.move_to_end(sym)

        return ThesisTransition(
            group_key=wave.group_key,
            wave_id=wave.wave_id,
            prev_state=prev_state,
            new_state=wave.state,
            prev_tier=prev_tier,
            new_tier=wave.tier,
            events=tuple(events),
            should_increment_ver=should_inc_ver,
            reason=reason,
            primary_switched=primary_switched,
        )

    def _close_wave(self, wave: WaveThesisState, *, now_ms: int, reason: str) -> ThesisTransition:
        sym = wave.symbol
        prev_state = wave.state
        prev_tier = wave.tier
        wave.state = "CLOSED"
        wave.last_seen_ms = now_ms
        self._groups.pop(sym, None)
        self._switch_streaks.pop(sym, None)
        self._upgrade_streaks.pop(sym, None)
        self._h_star_streaks.pop(sym, None)
        self._frontier_dom_streaks.pop(sym, None)
        while len(self._recently_closed) >= MAX_RECENTLY_CLOSED_GROUPS and sym not in self._recently_closed:
            self._recently_closed.popitem(last=False)
        self._recently_closed[sym] = (now_ms, wave)
        self._recently_closed.move_to_end(sym)
        return ThesisTransition(
            group_key=wave.group_key,
            wave_id=wave.wave_id,
            prev_state=prev_state,
            new_state="CLOSED",
            prev_tier=prev_tier,
            new_tier="DROPPED",
            events=("CLOSE",),
            should_increment_ver=True,
            reason=reason,
        )

    def _prune_recently_closed(self, now_ms: int) -> None:
        cutoff = now_ms - int(REVIVE_WINDOW_SECONDS * 1000)
        for sym in [k for k, (ts, _) in self._recently_closed.items() if ts < cutoff]:
            self._recently_closed.pop(sym, None)


BAD_TICK_JUMP_PCT_LOCAL = 30.0


@dataclass(frozen=True)
class PushDecision:
    action: str  # "PUSH_NEW" | "UPDATE_IN_PLACE" | "SILENT_DISMISS" | "SILENT"
    reason: str
    group_key: str
    card_id: str = ""


class SemiPushPolicyDecider:
    """独立 PingDeck 推送策略器（按 group_key = symbol:wave_id 去重，与队列层完全解耦）。"""

    def __init__(
        self,
        *,
        quiet_start_hour_utc: int | None = None,
        quiet_end_hour_utc: int | None = None,
    ) -> None:
        self.quiet_start_hour_utc = quiet_start_hour_utc
        self.quiet_end_hour_utc = quiet_end_hour_utc
        # group_key -> (last_push_ms, last_push_v_star, card_id)
        self._group_last_push: OrderedDict[str, tuple[int, float, str]] = OrderedDict()
        self._recent_push_ts: deque[int] = deque(maxlen=128)
        self._daily_push_counts: OrderedDict[str, int] = OrderedDict()

    def _is_quiet_hours(self, now_ms: int) -> bool:
        if self.quiet_start_hour_utc is None or self.quiet_end_hour_utc is None:
            return False
        hour = datetime.fromtimestamp(now_ms / 1000.0, tz=UTC).hour
        s, e = self.quiet_start_hour_utc, self.quiet_end_hour_utc
        if s == e:
            return False
        if s < e:
            return s <= hour < e
        return hour >= s or hour < e

    def _quota_available(self, now_ms: int) -> tuple[bool, str]:
        cutoff_10m = now_ms - 600_000
        recent_10m = sum(1 for ts in self._recent_push_ts if ts >= cutoff_10m)
        if recent_10m >= PUSH_GLOBAL_10M_LIMIT:
            return False, f"10m 全局配额已满({recent_10m}/{PUSH_GLOBAL_10M_LIMIT})"
        day_key = datetime.fromtimestamp(now_ms / 1000.0, tz=UTC).strftime("%Y-%m-%d")
        day_cnt = self._daily_push_counts.get(day_key, 0)
        if day_cnt >= PUSH_GLOBAL_DAILY_LIMIT:
            return False, f"日推送配额已满({day_cnt}/{PUSH_GLOBAL_DAILY_LIMIT})"
        return True, ""

    def _record_push(self, group_key: str, *, v_star: float, card_id: str, now_ms: int, count_against_quota: bool) -> None:
        while len(self._group_last_push) >= MAX_PUSH_GROUPS and group_key not in self._group_last_push:
            self._group_last_push.popitem(last=False)
        self._group_last_push[group_key] = (now_ms, float(v_star), card_id)
        self._group_last_push.move_to_end(group_key)
        if count_against_quota:
            self._recent_push_ts.append(now_ms)
            day_key = datetime.fromtimestamp(now_ms / 1000.0, tz=UTC).strftime("%Y-%m-%d")
            self._daily_push_counts[day_key] = self._daily_push_counts.get(day_key, 0) + 1
            self._daily_push_counts.move_to_end(day_key)
            while len(self._daily_push_counts) > 14:
                self._daily_push_counts.popitem(last=False)

    def commit_decision(
        self,
        decision: PushDecision,
        *,
        v_star: float,
        now_ms: int,
    ) -> None:
        """在 DB 落库成功后再提交推送冷却与配额计数，杜绝落库失败导致的静默空耗配额。"""
        if decision.action == "PUSH_NEW":
            self._record_push(
                decision.group_key,
                v_star=v_star,
                card_id=decision.card_id,
                now_ms=now_ms,
                count_against_quota=True,
            )
        elif decision.action == "UPDATE_IN_PLACE":
            self._record_push(
                decision.group_key,
                v_star=v_star,
                card_id=decision.card_id,
                now_ms=now_ms,
                count_against_quota=False,
            )

    def decide(
        self,
        *,
        event_kind: str,  # NEW_STRONG | UPGRADE | MATERIAL_IMPROVE | ROUTE_SWITCH | DOWNGRADE | CLOSE
        group_key: str,
        symbol: str,
        tier: str,
        v_star: float,
        card_id: str,
        watched_symbols: frozenset[str] = frozenset(),
        revived: bool = False,
        commit: bool = True,
        now_ms: int,
    ) -> PushDecision:
        """严格按冻结规则决定推送动作：切路线永不推不撤，J 默认零推（⭐关注享 S 级），O 永不推。"""
        # 1) 切路线永不推送、永不撤旧卡！
        if event_kind == "ROUTE_SWITCH":
            return PushDecision(action="SILENT", reason="切路线不弹推不撤旧卡", group_key=group_key, card_id=card_id)

        prev = self._group_last_push.get(group_key)

        # 2) DOWNGRADE / CLOSE：仅对曾推过卡的组静默灰显原卡
        if event_kind in {"DOWNGRADE", "CLOSE"}:
            if prev is not None:
                return PushDecision(
                    action="SILENT_DISMISS",
                    reason="静默灰显原推送卡",
                    group_key=group_key,
                    card_id=prev[2],
                )
            return PushDecision(action="SILENT", reason="未推送过无需撤卡", group_key=group_key, card_id=card_id)

        # 3) 层级门禁：O 永不推；J 默认零推（单币 ⭐ 关注享 S 级推送）
        is_watched = symbol.strip().upper() in watched_symbols
        push_eligible = (tier == "S") or (tier == "J" and is_watched)
        if not push_eligible:
            return PushDecision(action="SILENT", reason=f"{tier}层默认零推送", group_key=group_key, card_id=card_id)

        # 4) CLOSED 后 10m 内复活原 wave 不重推
        if revived:
            return PushDecision(action="SILENT", reason="10m 内复活原 wave 不重推", group_key=group_key, card_id=card_id)

        # 5) 静音时段门禁：仅推 V* >= 1.5%
        if self._is_quiet_hours(now_ms) and v_star < PUSH_QUIET_HOURS_MIN_V_STAR:
            return PushDecision(action="SILENT", reason="静音时段且 V* < 1.5%", group_key=group_key, card_id=card_id)

        # 6) MATERIAL_IMPROVE：相对上次推送 >= +40% 且 >= +0.30% -> 同 card_id 原地覆盖不新弹
        if event_kind == "MATERIAL_IMPROVE":
            if prev is None:
                return PushDecision(action="SILENT", reason="尚无原卡不执行原地覆盖", group_key=group_key, card_id=card_id)
            _last_ms, last_v, prev_card_id = prev
            rel_ok = v_star >= last_v * (1.0 + PUSH_MATERIAL_REL_RATIO)
            abs_ok = (v_star - last_v) >= PUSH_MATERIAL_ABS_DELTA_PCT
            if rel_ok and abs_ok:
                dec = PushDecision(
                    action="UPDATE_IN_PLACE",
                    reason="V* 实质抬升同卡原地静默覆盖",
                    group_key=group_key,
                    card_id=prev_card_id,
                )
                if commit:
                    self.commit_decision(dec, v_star=v_star, now_ms=now_ms)
                return dec
            return PushDecision(action="SILENT", reason="未达原地覆盖增幅门槛", group_key=group_key, card_id=prev_card_id)

        # 7) NEW_STRONG / UPGRADE(J→S)：同组 30m 冷却 + 全局 10m/日 配额
        if event_kind in {"NEW_STRONG", "UPGRADE"}:
            if prev is not None and (now_ms - prev[0]) < int(PUSH_GROUP_COOLDOWN_SECONDS * 1000):
                # 同组冷却期内如 V* 实质暴涨（>=+40% 且 >=+0.30%），走原地覆盖而不新弹
                if v_star >= prev[1] * (1.0 + PUSH_MATERIAL_REL_RATIO) and (v_star - prev[1]) >= PUSH_MATERIAL_ABS_DELTA_PCT:
                    dec = PushDecision(
                        action="UPDATE_IN_PLACE",
                        reason="冷却期内 V* 暴涨原地覆盖",
                        group_key=group_key,
                        card_id=prev[2],
                    )
                    if commit:
                        self.commit_decision(dec, v_star=v_star, now_ms=now_ms)
                    return dec
                return PushDecision(action="SILENT", reason="同组 30m 冷却中", group_key=group_key, card_id=prev[2])
            ok_quota, quota_reason = self._quota_available(now_ms)
            if not ok_quota:
                return PushDecision(action="SILENT", reason=quota_reason, group_key=group_key, card_id=card_id)
            dec = PushDecision(action="PUSH_NEW", reason=event_kind, group_key=group_key, card_id=card_id)
            if commit:
                self.commit_decision(dec, v_star=v_star, now_ms=now_ms)
            return dec

        return PushDecision(action="SILENT", reason=f"未知事件 {event_kind}", group_key=group_key, card_id=card_id)
