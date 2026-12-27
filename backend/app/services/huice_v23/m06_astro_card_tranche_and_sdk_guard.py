# module: m06_astro_card_tranche_and_sdk_guard
# huice-module: m06
"""Huice v2.3 m06: CrossEx 双级正整数 int 杠杆钳位 + stepClose=[] 安全负载构造 + T5 右侧 15bp 确认状态机（纯标准库）。"""

from __future__ import annotations

from typing import Any


def resolve_effective_crossex_leverage(
    *,
    target_eff_leverage: float,
    max_trade_usdt: float,
    native_max_leverage: int,
    gc_tier1_leverage: int | None = None,
    gc_effective_leverage: int | None = None,
    prefer_conservative_1x: bool = False,
) -> tuple[int, float]:
    """C-06 唯一终态杠杆折算器：结合原生所上限与 CrossEx 阶梯上限，强制输出正整数 int >= 1。"""
    caps = [max(1, int(native_max_leverage))]
    if gc_tier1_leverage is not None and gc_tier1_leverage >= 1:
        caps.append(int(gc_tier1_leverage))
    if gc_effective_leverage is not None and gc_effective_leverage >= 1:
        caps.append(int(gc_effective_leverage))
    effective_cap = min(caps)

    if effective_cap == 1 or target_eff_leverage <= 1.0:
        return 1, round(float(max_trade_usdt), 2)
    if target_eff_leverage < 2.0:
        if prefer_conservative_1x:
            return 1, round(float(max_trade_usdt), 2)
        return min(2, effective_cap), round(float(max_trade_usdt) * (float(target_eff_leverage) / 2.0), 2)
    return min(int(round(target_eff_leverage)), effective_cap), round(float(max_trade_usdt), 2)


def build_sdk_safe_card_payload(
    *,
    leverage_int: int,
    max_trade_usdt: float,
    open_position_pct: float,
    close_position_pct: float,
    step_open_gap_pct: float,
    tranche_weights: tuple[float, ...] = (0.35, 0.65),
) -> dict[str, Any]:
    """构造 100% 兼容 a2fb511 #T042 Safe Close 的 Astro SDK 安全负载（强正整数杠杆 + stepClose=[]）。"""
    if type(leverage_int) is not int or leverage_int < 1:
        raise ValueError(f"leverage_int 必须为正整数 int，收到 {leverage_int!r}")
    if not (1 <= len(tranche_weights) <= 3) or abs(sum(tranche_weights) - 1.0) > 1e-6:
        raise ValueError(f"tranche_weights 必须为 1~3 阶且和为 1.0，收到 {tranche_weights!r}")

    cum = 0.0
    step_open: list[dict[str, Any]] = []
    for idx, w in enumerate(tranche_weights):
        cum += w
        step_open.append({
            "position": f"{open_position_pct + idx * step_open_gap_pct:.2f}",
            "limit": int(round(max_trade_usdt * cum)),
        })
    return {
        "leverage": str(leverage_int),
        "maxTradeUSDT": str(int(round(max_trade_usdt))),
        "openPosition": f"{open_position_pct:.2f}",
        "closePosition": f"{close_position_pct:.2f}",
        "stepOpen": step_open,
        "stepClose": [],
    }


class RightConfirmAddOnFSM:
    """T5 右侧拐头 15bp 确认加仓状态机（用于 MODE2_CONFLUENCE / ASTRO_SF_PRO / MODE4_LPP）。"""

    def __init__(self, entry_0_bp: float, trigger_bp: float, pullback_bp: float = 15.0, min_elev_bp: float = 25.0) -> None:
        self.entry_0_bp = float(entry_0_bp)
        self.trigger_bp = float(trigger_bp)
        self.pullback_bp = float(pullback_bp)
        self.min_elev_bp = float(min_elev_bp)
        self.armed = False
        self.peak_bp = -1e9
        self.fired = False

    def on_spread_tick(self, current_spread_bp: float) -> bool:
        if self.fired:
            return False
        if not self.armed:
            if current_spread_bp >= self.trigger_bp:
                self.armed = True
                self.peak_bp = current_spread_bp
            return False
        if current_spread_bp > self.peak_bp:
            self.peak_bp = current_spread_bp
            return False
        if (self.peak_bp - current_spread_bp) >= self.pullback_bp:
            if current_spread_bp >= (self.entry_0_bp + self.min_elev_bp):
                self.fired = True
                return True
            self.armed = False
        return False


def run_module_selftest() -> bool:
    lev, notional = resolve_effective_crossex_leverage(
        target_eff_leverage=1.5, max_trade_usdt=1500.0, native_max_leverage=20, gc_tier1_leverage=1, gc_effective_leverage=1,
    )
    assert type(lev) is int and lev == 1 and notional == 1500.0
    payload = build_sdk_safe_card_payload(
        leverage_int=2, max_trade_usdt=1500.0, open_position_pct=0.90, close_position_pct=0.10, step_open_gap_pct=0.50,
    )
    assert payload["stepClose"] == [] and payload["leverage"] == "2" and len(payload["stepOpen"]) == 2
    fsm = RightConfirmAddOnFSM(entry_0_bp=80.0, trigger_bp=130.0)
    assert not fsm.on_spread_tick(140.0)
    assert not fsm.on_spread_tick(160.0)
    assert fsm.on_spread_tick(144.0) is True
    return True
