"""192 槽 WS 差量驻留调度器：安全腿固定 + 可交易优先边筛选 + DEX/优质/探索软配额 + 防 Churn 滞回。"""
from dataclasses import dataclass
from decimal import Decimal, localcontext
from itertools import combinations
import math
import os

from ._parse import (
    PlannerBaselineRow,
    coerce_finite_float as _safe_signed_float,
    coerce_nonneg_float as _safe_nonneg_float,
    coerce_pos_float as _safe_float,
    record_fast_path,
    stage15_perf_fast_path_enabled,
    stage3_perf_fast_path_enabled,
    stage3c_perf_fast_path_enabled,
    ws_fifth_cex_max_extra,
    ws_fifth_leg_enabled,
    ws_prune_hopeless_enabled,
)
from .admission import MIN_VENUES, OPEN_EXCLUDED_EXCHANGE_ALLOWLIST
from .baseline import (
    BATCH_URLS,
    instrument_cooldown_active,
    normalize_stored_instrument_cooldowns,
    pair_key,
    pair_key_v2,
    supported_base,
)

DEX_VENUES = frozenset(("aster", "hyperliquid", "lighter"))
CROSSEX_LOW_FEE_CEX = frozenset(("binance", "okx", "bybit", "gate"))
MAX_SLOTS = 192
MIN_RESIDENCY_SECONDS = 900.0
CHALLENGER_STREAK = 3
CHALLENGER_MARGIN = 1.20
ROTATION_WINDOW_SECONDS = 300.0
MAX_ROTATIONS_PER_WINDOW = 2
MAX_DEX_PEERS = 2
MIN_DEX_PEERS = 2
MAX_DEX_PEERS_CAP = 4
MAX_CEX_LEGS = 4
MAX_FIFTH_CEX_PER_ROUND = 5
DEFAULT_DEX_QUOTA_PCT = 35
MAX_DEX_QUOTA_PCT = 50
RESIDENT_TICK_HYSTERESIS = 1.10


def _ws_dex_quota_pct(environ=None) -> tuple[int, bool]:
    """解析 DEX 软配额百分比（默认 35，合法闭区间整数 [0, 50]）；返回 (有效值, 是否合法)。"""
    env = os.environ if environ is None else environ
    raw = env.get('CROSSEX_WS_DEX_QUOTA_PCT')
    if raw is None:
        return DEFAULT_DEX_QUOTA_PCT, True
    if isinstance(raw, bool) or not isinstance(raw, str):
        return DEFAULT_DEX_QUOTA_PCT, False
    text = raw.strip()
    if not text:
        return DEFAULT_DEX_QUOTA_PCT, True
    if not text.isascii() or not text.isdecimal() or len(text) > 10:
        return DEFAULT_DEX_QUOTA_PCT, False
    try:
        val = int(text)
    except ValueError:
        return DEFAULT_DEX_QUOTA_PCT, False
    if 0 <= val <= MAX_DEX_QUOTA_PCT:
        return val, True
    return DEFAULT_DEX_QUOTA_PCT, False


def _resolve_dex_quota_pct(dex_quota_pct) -> int:
    if dex_quota_pct is None:
        return _ws_dex_quota_pct()[0]
    if isinstance(dex_quota_pct, bool) or not isinstance(dex_quota_pct, int):
        return DEFAULT_DEX_QUOTA_PCT
    if 0 <= dex_quota_pct <= MAX_DEX_QUOTA_PCT:
        return dex_quota_pct
    return DEFAULT_DEX_QUOTA_PCT


def _normalize_excluded_exchanges(excluded_exchanges) -> tuple[frozenset[str], bool]:
    """规范化排除交易所集合（复用 admission 白名单）；显式传入非法元素或非法形状时返回 (frozenset(), False) 触发 fail-closed。"""
    if excluded_exchanges is None:
        return frozenset(), True
    if not isinstance(excluded_exchanges, (set, frozenset)):
        return frozenset(), False
    out = set()
    for item in excluded_exchanges:
        if not isinstance(item, str):
            return frozenset(), False
        tok = item.strip().lower()
        if not tok or any(ch.isspace() for ch in tok) or tok not in OPEN_EXCLUDED_EXCHANGE_ALLOWLIST:
            return frozenset(), False
        out.add(tok)
    return frozenset(out), True


def _leg_exchange_excluded(inst, excluded_exchanges, *, exclude_all=False) -> bool:
    if exclude_all:
        return True
    if not excluded_exchanges:
        return False
    ex = getattr(getattr(inst, 'market', None), 'exchange', None)
    if not isinstance(ex, str) or not ex.strip():
        return True
    return ex.strip().lower() in excluded_exchanges


def _to_exact_decimal(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        return Decimal(str(value))
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            d = Decimal(text)
            return d if d.is_finite() else None
        except Exception:
            return None
    return None


def _exact_decimal_tick_le(t_d: Decimal, m_d: Decimal, c_d: Decimal, *, is_resident: bool) -> bool:
    """精确比较 t_d * 10000 <= c_d * m_d * (1.10 if is_resident else 1)：O(1) 量级快判 + 动态精度 Decimal，无舍入与 4300 位限制。"""
    t_adj = t_d.adjusted()
    m_adj = m_d.adjusted()
    c_adj = c_d.adjusted()
    lhs_scale = 5 if is_resident else 4
    rhs_mul = Decimal(11 if is_resident else 1)
    lhs_lo = t_adj + lhs_scale
    rhs_lo = c_adj + m_adj + (1 if is_resident else 0)
    rhs_hi = c_adj + m_adj + (4 if is_resident else 2)
    if lhs_lo + 1 <= rhs_lo:
        return True
    if lhs_lo >= rhs_hi:
        return False
    t_digits = t_d.as_tuple().digits
    m_digits = m_d.as_tuple().digits
    c_digits = c_d.as_tuple().digits
    need_prec = max(64, len(t_digits) + len(m_digits) + len(c_digits) + 16)
    if need_prec > 100_000:
        return False
    t_norm = Decimal((0, t_digits, 1 - len(t_digits)))
    m_norm = Decimal((0, m_digits, 1 - len(m_digits)))
    c_norm = Decimal((0, c_digits, 1 - len(c_digits)))
    shift = (c_adj + m_adj) - (t_adj + lhs_scale)
    with localcontext() as ctx:
        ctx.prec = need_prec
        rhs = (c_norm * m_norm * rhs_mul).scaleb(shift)
        return t_norm <= rhs


def _leg_passes_tick_cap(inst, quotes, max_open_tick_bps, *, is_resident=False,
                         inst_key=None, cap_parsed=None, tick_cache=None) -> bool:
    """固定 Tick 粗筛：market_tickers.mid 与 inst.tick 同为原始合约单位；浮点快速裁决 + 边界动态精度 Decimal 精确比较。"""
    if max_open_tick_bps is None:
        return True
    cap = _safe_nonneg_float(max_open_tick_bps) if cap_parsed is None else cap_parsed
    if cap is None:
        return False
    cap_dec = None
    if cap == 0.0:
        if isinstance(max_open_tick_bps, (int, float)) and max_open_tick_bps == 0:
            return True
        cap_dec = _to_exact_decimal(max_open_tick_bps)
        if cap_dec is None or cap_dec < 0:
            return False
        if cap_dec == 0:
            return True
    if getattr(inst, 'price_grid_kind', None):
        return True
    key = inst_key if inst_key is not None else inst.market.key
    if isinstance(quotes, _PlanQuotes):
        raw_mid = quotes.mids.get(key, 0.0)
    else:
        raw_mid = _quote_mid(quotes, key)
    mid_dec = None
    if raw_mid <= 0.0:
        # 仅当原始 mid 缺失/<=0/非法（或被 Lighter last_trade_price 屏蔽）时按缺失报价放行；
        # 极小正数（如 '1e-400'）发生 float 下溢时保留原始 Decimal 转入精确比较。
        raw_mid_exact = _quote_raw_mid(quotes, key)
        mid_dec = _to_exact_decimal(raw_mid_exact)
        if mid_dec is None or mid_dec <= 0:
            return True
    raw_tick_val = getattr(inst, 'tick', None)
    if tick_cache is not None and type(raw_tick_val) in (str, float, int):
        raw_tick = tick_cache.get(raw_tick_val)
        if raw_tick is None:
            raw_tick = _safe_float(raw_tick_val)
            tick_cache[raw_tick_val] = raw_tick
    else:
        raw_tick = _safe_float(raw_tick_val)
    if raw_tick <= 0.0:
        t_dec_chk = _to_exact_decimal(raw_tick_val)
        if t_dec_chk is None or t_dec_chk <= 0:
            return False
    # 正常浮点区间走快速路径；极端量级（含 1e-400 下溢）或 1e-9 边界带改走精确 Decimal 比较。
    if 1e-250 < cap < 1e250 and 1e-250 < raw_tick < 1e250 and 1e-250 < raw_mid < 1e250:
        tick_bps = raw_tick * 10000.0 / raw_mid
        if not math.isfinite(tick_bps):
            return False
        effective = cap * RESIDENT_TICK_HYSTERESIS if is_resident else cap
        if tick_bps <= effective * (1.0 - 1e-9):
            return True
        if tick_bps >= effective * (1.0 + 1e-9):
            return False
    if mid_dec is None:
        raw_mid_exact = _quote_raw_mid(quotes, key)
        if raw_mid_exact is None or isinstance(raw_mid_exact, bool):
            raw_mid_exact = raw_mid
        mid_dec = _to_exact_decimal(raw_mid_exact)
    t_d = _to_exact_decimal(raw_tick_val)
    c_d = cap_dec if cap_dec is not None else _to_exact_decimal(max_open_tick_bps)
    if t_d is None or mid_dec is None or c_d is None or t_d <= 0 or mid_dec <= 0 or c_d <= 0:
        return False
    return _exact_decimal_tick_le(t_d, mid_dec, c_d, is_resident=is_resident)


def _ws_dex_peers() -> int:
    """读取 DEX 包最大 CEX 旁观所数量：默认保持 2 兼容既有单测，支持 [2, 4] 配置（东京开 3 凑齐 4 所实时 WS）。"""
    raw = os.environ.get('CROSSEX_WS_DEX_PEERS')
    if not isinstance(raw, str):
        return MAX_DEX_PEERS
    text = raw.strip()
    if not text or not text.isascii() or not text.isdecimal():
        return MAX_DEX_PEERS
    norm = text.lstrip('0') or '0'
    if len(norm) > 1:
        return MAX_DEX_PEERS
    val = int(norm)
    if MIN_DEX_PEERS <= val <= MAX_DEX_PEERS_CAP:
        return val
    return MAX_DEX_PEERS
EXPLORE_MIN_WAIT_BONUS = 10.0

# 可交易优先评分与边界滞回参数：
# ready 包得分区间 [20.0, 100.0]，warming 包严格压制在 [0.5, 12.0] (< 20.0 / 1.20)，
# 保证就绪健康币稳定优先于 warming 币，且在 1.20x 挑战边际下兼顾流动性与真实净偏离。
MAX_EXCESS_BPS = 100.0
EXCESS_WEIGHT = 0.6
VOL_WEIGHT = 5.0
VOL_LOG_CAP = 4.0  # $100k -> 0, $1B+ -> 4.0 * 5.0 = 20.0
READY_BASE_SCORE = 20.0
WARMING_BASE_SCORE = 0.5
WARMING_MAX_SPAN = 11.5
LOW_FEE_CEX_BONUS = 3.0  # 等价约 5bp 往返费差（Bitget 6bp vs CrossEx 低费 CEX 3.5bp）
RESIDENT_VOLUME_HYSTERESIS = 0.85
DEFAULT_SHADOW_DEX_SLOT_CAP = 12
DEFAULT_BASELINE_LIMITS = (50.0, 50.0)
_MISSING_BS = object()


@dataclass(frozen=True, slots=True)
class ResidencyPlan:
    markets: dict
    classes: dict
    allowed_edges: frozenset
    pinned_keys: frozenset
    pinned_overflow: bool
    buckets: dict


@dataclass(frozen=True, slots=True)
class _EdgeEval:
    ab_allowed: bool
    ba_allowed: bool
    ready: bool
    excess_bps: float

    @property
    def any_allowed(self):
        return self.ab_allowed or self.ba_allowed


def _normalize_baseline_limits(baseline_limits):
    """校验基线上限必须为非负有限二元组；显式传 None 或非法值一律返回 None 触发 fail-closed 拦截。"""
    if not isinstance(baseline_limits, (tuple, list)) or len(baseline_limits) != 2:
        return None
    max_base = _safe_nonneg_float(baseline_limits[0])
    max_mad = _safe_nonneg_float(baseline_limits[1])
    if max_base is None or max_mad is None:
        return None
    return (max_base, max_mad)


def _quote_row(quotes, key):
    if not isinstance(quotes, dict):
        return {}
    row = quotes.get(key)
    return row if isinstance(row, dict) else {}


def _quote_volume(quotes, key):
    if isinstance(quotes, _PlanQuotes):
        return quotes.volumes.get(key) or 0.0
    return _safe_float(_quote_row(quotes, key).get("volume"))


def _quote_mid(quotes, key):
    if isinstance(quotes, _PlanQuotes):
        return quotes.mids.get(key, 0.0)
    row = _quote_row(quotes, key)
    # 严禁采用 Lighter 失真的 last_trade_price 虚高价差来挤占 HL / Aster 的 WS 槽位。
    if row.get("price_basis") == "last_trade_price" or (isinstance(key, str) and key.startswith("lighter|")):
        return 0.0
    return _safe_float(row.get("mid"))


def _quote_raw_mid(quotes, key):
    if isinstance(quotes, _PlanQuotes):
        return quotes.raw_mids.get(key)
    row = _quote_row(quotes, key)
    if row.get("price_basis") == "last_trade_price" or (isinstance(key, str) and key.startswith("lighter|")):
        return None
    return row.get("mid")


class _PlanQuotes:
    """Raw numeric inputs shared by the scoring and admission passes of one plan."""

    def __init__(self, quotes, volume_floors, *, preparsed=None):
        self.has_quotes = bool(quotes)
        if preparsed is not None and stage3c_perf_fast_path_enabled():
            self.mids, self.volumes, self.raw_mids = preparsed
        else:
            self.volumes = {}
            self.mids = {}
            self.raw_mids = {}
            if isinstance(quotes, dict):
                if stage15_perf_fast_path_enabled():
                    vols = self.volumes
                    mids = self.mids
                    raw_mids = self.raw_mids
                    for key, row in quotes.items():
                        if isinstance(row, dict):
                            vols[key] = _safe_nonneg_float(row.get("volume"))
                            if row.get("price_basis") == "last_trade_price" or (isinstance(key, str) and key.startswith("lighter|")):
                                mids[key] = 0.0
                            else:
                                raw_m = row.get("mid")
                                mids[key] = _safe_float(raw_m)
                                if raw_m is not None:
                                    raw_mids[key] = raw_m
                else:
                    for key, row in quotes.items():
                        if isinstance(row, dict):
                            self.volumes[key] = _safe_nonneg_float(row.get("volume"))
                            self.mids[key] = _quote_mid(quotes, key)
                            if row.get("price_basis") != "last_trade_price" and not (isinstance(key, str) and key.startswith("lighter|")):
                                raw_m = row.get("mid")
                                if raw_m is not None:
                                    self.raw_mids[key] = raw_m
        self.floors = ({k: _safe_nonneg_float(v) for k, v in volume_floors.items()}
                       if isinstance(volume_floors, dict) else {})

    def __bool__(self):
        return self.has_quotes


def _vol_term(volume):
    if volume <= 0:
        return 0.0
    return max(0.0, min(VOL_LOG_CAP, math.log10(max(1.0, volume)) - 5.0)) * VOL_WEIGHT


def _cooldown_active(cooldowns, key, now):
    """fail-closed 冷却判定：键存在但到期值为 None/负值/脏/非有限/bool 时均维持冷却，绝不误放行。"""
    if not isinstance(cooldowns, dict) or key not in cooldowns:
        return False
    expiry = _safe_nonneg_float(cooldowns.get(key))
    if expiry is None:
        return True
    return expiry > now


def _uses_v1_baseline(inst_a, inst_b):
    return (
        inst_a.spec.quote == "USDT"
        and inst_b.spec.quote == "USDT"
        and inst_a.market.exchange in BATCH_URLS
        and inst_b.market.exchange in BATCH_URLS
    )


def build_pair_baseline_keys(eligible_groups):
    """按 eligible_groups 预计算每对 (id(a), id(b)) 的基线键元组（与 eligible_groups 同生命周期，免疫任意腿子集变化）。"""
    fast = os.environ.get('CROSSEX_OPTW_P4B_FAST_PATH', '1') != '0'
    pair_map = {}
    for _, group in eligible_groups:
        for a, b in combinations(group, 2):
            if a.market.exchange == b.market.exchange:
                continue
            if a.market.exchange in DEX_VENUES and b.market.exchange in DEX_VENUES:
                continue
            base = a.base
            if base != b.base or not supported_base(base):
                continue
            if _uses_v1_baseline(a, b):
                if fast:
                    x, y = a.market.exchange, b.market.exchange
                    bkeys = (f"{base}|{x}|{y}" if x < y else f"{base}|{y}|{x}",)
                else:
                    try:
                        bkeys = (pair_key(base, a.market.exchange, b.market.exchange),)
                    except ValueError:
                        bkeys = ()
            else:
                items = []
                for u, v in ((a, b), (b, a)):
                    try:
                        items.append(pair_key_v2(
                            base, u.market.exchange, v.market.exchange,
                            u.market.raw_symbol, v.market.raw_symbol,
                            u.spec.quote, v.spec.quote,
                        ))
                    except ValueError:
                        continue
                bkeys = tuple(items)
            pair_map[(id(a), id(b))] = bkeys
    return pair_map


def collect_baseline_keys(eligible_groups, *, pair_bkeys_map=None):
    """按通过预过滤的组收集去重后的 V1/V2 基线键（跳过不参与选包的 DEX<->DEX 对，供单次批量读）。"""
    if pair_bkeys_map is not None and stage15_perf_fast_path_enabled():
        keys = []
        seen = set()
        seen_add = seen.add
        keys_append = keys.append
        pm_get = pair_bkeys_map.get
        for _, group in eligible_groups:
            for a, b in combinations(group, 2):
                bkeys = pm_get((id(a), id(b)))
                if bkeys is not None:
                    for k in bkeys:
                        if k not in seen:
                            seen_add(k)
                            keys_append(k)
                    continue
                if a.market.exchange == b.market.exchange:
                    continue
                if a.market.exchange in DEX_VENUES and b.market.exchange in DEX_VENUES:
                    continue
                base = a.base
                if base != b.base or not supported_base(base):
                    continue
                if _uses_v1_baseline(a, b):
                    try:
                        k = pair_key(base, a.market.exchange, b.market.exchange)
                    except ValueError:
                        continue
                    if k not in seen:
                        seen_add(k)
                        keys_append(k)
                else:
                    for u, v in ((a, b), (b, a)):
                        try:
                            k = pair_key_v2(
                                base, u.market.exchange, v.market.exchange,
                                u.market.raw_symbol, v.market.raw_symbol,
                                u.spec.quote, v.spec.quote,
                            )
                        except ValueError:
                            continue
                        if k not in seen:
                            seen_add(k)
                            keys_append(k)
        return keys
    fast = os.environ.get('CROSSEX_OPTW_P4B_FAST_PATH', '1') != '0'
    keys = []
    seen = set()

    def add(k):
        if k not in seen:
            seen.add(k)
            keys.append(k)

    for _, group in eligible_groups:
        for a, b in combinations(group, 2):
            if a.market.exchange == b.market.exchange:
                continue
            if a.market.exchange in DEX_VENUES and b.market.exchange in DEX_VENUES:
                continue
            base = a.base
            if base != b.base or not supported_base(base):
                continue
            if _uses_v1_baseline(a, b):
                if fast:
                    # Both venues and the base have already passed pair_key's checks.
                    x, y = a.market.exchange, b.market.exchange
                    add(f"{base}|{x}|{y}" if x < y else f"{base}|{y}|{x}")
                    continue
                try:
                    add(pair_key(base, a.market.exchange, b.market.exchange))
                except ValueError:
                    continue
            else:
                for u, v in ((a, b), (b, a)):
                    try:
                        add(pair_key_v2(
                            base, u.market.exchange, v.market.exchange,
                            u.market.raw_symbol, v.market.raw_symbol,
                            u.spec.quote, v.spec.quote,
                        ))
                    except ValueError:
                        continue
    return keys


def _adjusted_mids(inst_a, inst_b, quotes, fx_rates):
    mid_a = _quote_mid(quotes, inst_a.market.key)
    mid_b = _quote_mid(quotes, inst_b.market.key)
    if mid_a <= 0 or mid_b <= 0:
        return None, None
    qa, qb = inst_a.spec.quote, inst_b.spec.quote
    if qa == qb:
        return mid_a, mid_b
    # 跨币种缺少新鲜 FX 时严禁静默用 1.0 伪造偏离；返回 None 暂停偏离打分，仅保留流动性排序。
    rates = fx_rates if isinstance(fx_rates, dict) else {}
    ra = 1.0 if qa == "USDT" else _safe_float(rates.get(qa))
    rb = 1.0 if qb == "USDT" else _safe_float(rates.get(qb))
    if ra <= 0 or rb <= 0:
        return None, None
    adj_a = mid_a * ra
    adj_b = mid_b * rb
    if not (math.isfinite(adj_a) and adj_a > 0 and math.isfinite(adj_b) and adj_b > 0):
        return None, None
    return adj_a, adj_b


def _evaluate_edge(
    inst_a,
    inst_b,
    quotes,
    *,
    baseline_states=None,
    baseline_limits=DEFAULT_BASELINE_LIMITS,
    fx_rates=None,
    cooldowns=None,
    instrument_cooldowns=None,
    now=0.0,
    unknown_baseline_ineligible=False,
    parsed_state=None,
):
    if inst_a.market.exchange == inst_b.market.exchange:
        return _EdgeEval(False, False, False, 0.0)
    if (instrument_cooldown_active(instrument_cooldowns, inst_a.market.key, now)
            or instrument_cooldown_active(instrument_cooldowns, inst_b.market.key, now)):
        return _EdgeEval(False, False, False, 0.0)

    adj_a, adj_b = _adjusted_mids(inst_a, inst_b, quotes, fx_rates)
    raw_ab = raw_ba = None
    if adj_a is not None and adj_b is not None:
        r_ab = (adj_b / adj_a - 1.0) * 10000.0
        r_ba = (adj_a / adj_b - 1.0) * 10000.0
        if math.isfinite(r_ab) and math.isfinite(r_ba):
            raw_ab, raw_ba = r_ab, r_ba

    norm_limits = baseline_limits if parsed_state is not None else _normalize_baseline_limits(baseline_limits)
    if norm_limits is None:
        return _EdgeEval(False, False, False, 0.0)
    if baseline_states is None and not cooldowns and not unknown_baseline_ineligible:
        best_raw = max(0.0, raw_ab, raw_ba) if raw_ab is not None else 0.0
        return _EdgeEval(True, True, True, min(MAX_EXCESS_BPS, best_raw))

    max_base, max_mad = norm_limits
    base = inst_a.base
    if base != inst_b.base or not supported_base(base):
        if unknown_baseline_ineligible:
            return _EdgeEval(False, False, False, 0.0)
        best_raw = max(0.0, raw_ab, raw_ba) if raw_ab is not None else 0.0
        return _EdgeEval(True, True, baseline_states is None, min(MAX_EXCESS_BPS, best_raw))

    if _uses_v1_baseline(inst_a, inst_b):
        try:
            k = pair_key(base, inst_a.market.exchange, inst_b.market.exchange)
        except ValueError:
            return _EdgeEval(False, False, False, 0.0)
        if _cooldown_active(cooldowns, k, now):
            return _EdgeEval(False, False, False, 0.0)
        if baseline_states is None:
            if unknown_baseline_ineligible:
                return _EdgeEval(False, False, False, 0.0)
            best_raw = max(0.0, raw_ab, raw_ba) if raw_ab is not None else 0.0
            return _EdgeEval(True, True, True, min(MAX_EXCESS_BPS, best_raw))
        if k in baseline_states:
            st = baseline_states[k]
            if st is not None:
                valid, ready, bbps = (parsed_state(k, st) if parsed_state is not None
                                      else _parse_edge_state(st, max_base, max_mad))
                if not valid:
                    return _EdgeEval(False, False, False, 0.0)
                if ready:
                    if raw_ab is None:
                        return _EdgeEval(True, True, True, 0.0)
                    denom = 1.0 + bbps / 10000.0
                    rev_base = (-bbps / denom) if denom > 0 else -bbps
                    if inst_a.market.exchange < inst_b.market.exchange:
                        base_ab, base_ba = bbps, rev_base
                    else:
                        base_ab, base_ba = rev_base, bbps
                    excess = max(0.0, raw_ab - base_ab, raw_ba - base_ba)
                    return _EdgeEval(True, True, True, min(MAX_EXCESS_BPS, excess))
            best_raw = max(0.0, raw_ab, raw_ba) if raw_ab is not None else 0.0
            return _EdgeEval(True, True, False, min(MAX_EXCESS_BPS, best_raw))
        if unknown_baseline_ineligible:
            return _EdgeEval(False, False, False, 0.0)
        best_raw = max(0.0, raw_ab, raw_ba) if raw_ab is not None else 0.0
        return _EdgeEval(True, True, False, min(MAX_EXCESS_BPS, best_raw))

    # V2 有向基线与有向冷却：独立裁决 a->b 与 b->a，绝不把被禁方向的偏离算给健康方向。
    def eval_dir(buy_inst, sell_inst, raw_dir):
        try:
            k = pair_key_v2(
                base,
                buy_inst.market.exchange,
                sell_inst.market.exchange,
                buy_inst.market.raw_symbol,
                sell_inst.market.raw_symbol,
                buy_inst.spec.quote,
                sell_inst.spec.quote,
            )
        except ValueError:
            return False, False, 0.0
        if _cooldown_active(cooldowns, k, now):
            return False, False, 0.0
        if baseline_states is None:
            if unknown_baseline_ineligible:
                return False, False, 0.0
            return True, True, max(0.0, raw_dir) if raw_dir is not None else 0.0
        if k in baseline_states:
            st = baseline_states[k]
            if st is not None:
                valid, ready, bbps = (parsed_state(k, st) if parsed_state is not None
                                      else _parse_edge_state(st, max_base, max_mad))
                if not valid:
                    return False, False, 0.0
                if ready:
                    ex = max(0.0, raw_dir - bbps) if raw_dir is not None else 0.0
                    return True, True, ex
            return True, False, max(0.0, raw_dir) if raw_dir is not None else 0.0
        if unknown_baseline_ineligible:
            return False, False, 0.0
        return True, False, max(0.0, raw_dir) if raw_dir is not None else 0.0

    ab_ok, ab_ready, ab_ex = eval_dir(inst_a, inst_b, raw_ab)
    ba_ok, ba_ready, ba_ex = eval_dir(inst_b, inst_a, raw_ba)
    if not ab_ok and not ba_ok:
        return _EdgeEval(False, False, False, 0.0)
    any_ready = (ab_ok and ab_ready) or (ba_ok and ba_ready)
    if any_ready:
        candidates = []
        if ab_ok and ab_ready:
            candidates.append(ab_ex)
        if ba_ok and ba_ready:
            candidates.append(ba_ex)
        best_ex = max(candidates)
    else:
        candidates = []
        if ab_ok:
            candidates.append(ab_ex)
        if ba_ok:
            candidates.append(ba_ex)
        best_ex = max(candidates)
    return _EdgeEval(ab_ok, ba_ok, any_ready, min(MAX_EXCESS_BPS, best_ex))


def _parse_edge_state(st, max_base, max_mad):
    if type(st) is PlannerBaselineRow:
        if not st._ready_is_bool or not st._blocked_is_false or not st._mad_raw_ok:
            return False, False, None
        if not st._ready:
            return True, False, None
        base = st._base_f
        mad = st._mad_f
        valid = base is not None and mad is not None and abs(base) <= max_base and mad <= max_mad
        return valid, True, base
    if (not isinstance(st, dict) or type(st.get("ready")) is not bool
            or st.get("blocked") is not False):
        return False, False, None
    raw_mad = st.get("mad_bps")
    mad = _safe_nonneg_float(raw_mad)
    if raw_mad is not None and mad is None:
        return False, False, None
    if not st["ready"]:
        return True, False, None
    base = _safe_signed_float(st.get("baseline_bps"))
    valid = base is not None and mad is not None and abs(base) <= max_base and mad <= max_mad
    return valid, True, base


def _make_edge_cache(
    quotes,
    *,
    baseline_states,
    baseline_limits,
    fx_rates,
    cooldowns,
    instrument_cooldowns=None,
    now,
    unknown_baseline_ineligible=False,
    inst_keys=None,
):
    cache = {}
    norm_limits = _normalize_baseline_limits(baseline_limits)
    if norm_limits is None:
        return lambda _a, _b: _EdgeEval(False, False, False, 0.0)

    if isinstance(quotes, _PlanQuotes):
        states = {}
        s3_fast = stage3_perf_fast_path_enabled()

        def parsed_state(key, row):
            if key not in states:
                states[key] = _parse_edge_state(row, *norm_limits)
            return states[key]

        if s3_fast:
            s3c_fast = stage3c_perf_fast_path_enabled()
            key_get = inst_keys.get if inst_keys is not None else None
            q_mids = quotes.mids
            q_mids_get = q_mids.get
            max_base, max_mad = norm_limits
            supported_cache = {}
            has_inst_cd = bool(instrument_cooldowns)
            has_pair_cd = bool(cooldowns)
            bs_is_none = baseline_states is None
            bs_get = baseline_states.get if not bs_is_none else None
            no_bs_no_cd = bs_is_none and not has_pair_cd and not unknown_baseline_ineligible
            fx_dict = fx_rates if isinstance(fx_rates, dict) else None
            _false_ev = _EdgeEval(False, False, False, 0.0)
            _batch_urls = BATCH_URLS
            _isfinite = math.isfinite
            _pbr_type = PlannerBaselineRow
            id_cache = {}
            id_get = id_cache.get

            def fast_pair_s3(a, b):
                id_a, id_b = id(a), id(b)
                id_pair = (id_a, id_b)
                ev = id_get(id_pair)
                if ev is not None:
                    return ev
                if key_get is not None:
                    ka = key_get(id_a)
                    if ka is None:
                        ka = a.market.key
                    kb = key_get(id_b)
                    if kb is None:
                        kb = b.market.key
                else:
                    ka, kb = a.market.key, b.market.key
                pair = (ka, kb)
                ev = cache.get(pair)
                if ev is not None:
                    id_cache[id_pair] = ev
                    return ev
                if ka == kb:
                    return _false_ev
                swapped = ka > kb
                if swapped:
                    a, b = b, a
                    ka, kb = kb, ka
                ea, eb = a.market.exchange, b.market.exchange
                if ea == eb:
                    ev = _false_ev
                elif has_inst_cd and (
                    instrument_cooldown_active(instrument_cooldowns, ka, now)
                    or instrument_cooldown_active(instrument_cooldowns, kb, now)
                ):
                    ev = _false_ev
                else:
                    qa, qb = a.spec.quote, b.spec.quote
                    mid_a = q_mids_get(ka, 0.0)
                    mid_b = q_mids_get(kb, 0.0)
                    raw_ab = raw_ba = None
                    if mid_a > 0.0 and mid_b > 0.0:
                        if qa == qb:
                            adj_a, adj_b = mid_a, mid_b
                        else:
                            ra = 1.0 if qa == "USDT" else (_safe_float(fx_dict.get(qa)) if fx_dict else 0.0)
                            rb = 1.0 if qb == "USDT" else (_safe_float(fx_dict.get(qb)) if fx_dict else 0.0)
                            if ra > 0.0 and rb > 0.0:
                                adj_a, adj_b = mid_a * ra, mid_b * rb
                                if not (_isfinite(adj_a) and adj_a > 0.0 and _isfinite(adj_b) and adj_b > 0.0):
                                    adj_a = adj_b = None
                            else:
                                adj_a = adj_b = None
                        if adj_a is not None:
                            r_ab = (adj_b / adj_a - 1.0) * 10000.0
                            r_ba = (adj_a / adj_b - 1.0) * 10000.0
                            if _isfinite(r_ab) and _isfinite(r_ba):
                                raw_ab, raw_ba = r_ab, r_ba
                    if no_bs_no_cd:
                        best_raw = max(0.0, raw_ab, raw_ba) if raw_ab is not None else 0.0
                        ev = _EdgeEval(True, True, True, MAX_EXCESS_BPS if best_raw > MAX_EXCESS_BPS else best_raw)
                    else:
                        base = a.base
                        sup_ok = supported_cache.get(base)
                        if sup_ok is None:
                            sup_ok = supported_base(base)
                            supported_cache[base] = sup_ok
                        if base != b.base or not sup_ok:
                            if unknown_baseline_ineligible:
                                ev = _false_ev
                            else:
                                best_raw = max(0.0, raw_ab, raw_ba) if raw_ab is not None else 0.0
                                ev = _EdgeEval(True, True, bs_is_none, MAX_EXCESS_BPS if best_raw > MAX_EXCESS_BPS else best_raw)
                        elif qa == "USDT" and qb == "USDT" and ea in _batch_urls and eb in _batch_urls:
                            k = f"{base}|{ea}|{eb}" if ea < eb else f"{base}|{eb}|{ea}"
                            if has_pair_cd and _cooldown_active(cooldowns, k, now):
                                ev = _false_ev
                            elif bs_is_none:
                                if unknown_baseline_ineligible:
                                    ev = _false_ev
                                else:
                                    best_raw = max(0.0, raw_ab, raw_ba) if raw_ab is not None else 0.0
                                    ev = _EdgeEval(True, True, True, MAX_EXCESS_BPS if best_raw > MAX_EXCESS_BPS else best_raw)
                            else:
                                st = bs_get(k, _MISSING_BS)
                                if st is _MISSING_BS:
                                    if unknown_baseline_ineligible:
                                        ev = _false_ev
                                    else:
                                        best_raw = max(0.0, raw_ab, raw_ba) if raw_ab is not None else 0.0
                                        ev = _EdgeEval(True, True, False, MAX_EXCESS_BPS if best_raw > MAX_EXCESS_BPS else best_raw)
                                elif st is None:
                                    best_raw = max(0.0, raw_ab, raw_ba) if raw_ab is not None else 0.0
                                    ev = _EdgeEval(True, True, False, MAX_EXCESS_BPS if best_raw > MAX_EXCESS_BPS else best_raw)
                                else:
                                    if s3c_fast and type(st) is _pbr_type:
                                        if not st._ready_is_bool or not st._blocked_is_false or not st._mad_raw_ok:
                                            valid, ready, bbps = False, False, None
                                        elif not st._ready:
                                            valid, ready, bbps = True, False, None
                                        else:
                                            bbps = st._base_f
                                            mad_v = st._mad_f
                                            valid = (bbps is not None and mad_v is not None
                                                     and (-max_base <= bbps <= max_base) and mad_v <= max_mad)
                                            ready = True
                                    else:
                                        ps = states.get(k)
                                        if ps is None:
                                            ps = _parse_edge_state(st, max_base, max_mad)
                                            states[k] = ps
                                        valid, ready, bbps = ps
                                    if not valid:
                                        ev = _false_ev
                                    elif ready:
                                        if raw_ab is None:
                                            ev = _EdgeEval(True, True, True, 0.0)
                                        else:
                                            denom = 1.0 + bbps / 10000.0
                                            rev_base = (-bbps / denom) if denom > 0.0 else -bbps
                                            if ea < eb:
                                                base_ab, base_ba = bbps, rev_base
                                            else:
                                                base_ab, base_ba = rev_base, bbps
                                            d1 = raw_ab - base_ab
                                            d2 = raw_ba - base_ba
                                            ex = d1 if d1 >= d2 else d2
                                            if ex < 0.0:
                                                ex = 0.0
                                            ev = _EdgeEval(True, True, True, MAX_EXCESS_BPS if ex > MAX_EXCESS_BPS else ex)
                                    else:
                                        best_raw = max(0.0, raw_ab, raw_ba) if raw_ab is not None else 0.0
                                        ev = _EdgeEval(True, True, False, MAX_EXCESS_BPS if best_raw > MAX_EXCESS_BPS else best_raw)
                        else:
                            ev = _evaluate_edge(
                                a, b, quotes, baseline_states=baseline_states, baseline_limits=norm_limits,
                                fx_rates=fx_rates, cooldowns=cooldowns, instrument_cooldowns=instrument_cooldowns,
                                now=now, unknown_baseline_ineligible=unknown_baseline_ineligible, parsed_state=parsed_state,
                            )
                reverse = ev if ev.ab_allowed == ev.ba_allowed else _EdgeEval(
                    ev.ba_allowed, ev.ab_allowed, ev.ready, ev.excess_bps)
                cache[(ka, kb)] = ev
                if reverse is not ev:
                    cache[(kb, ka)] = reverse
                else:
                    cache[(kb, ka)] = ev
                out = reverse if swapped else ev
                if not s3c_fast:
                    id_cache[id_pair] = out
                    id_cache[(id_b, id_a)] = ev if swapped else reverse
                return out

            return fast_pair_s3

        def fast_pair(a, b):
            ka, kb = a.market.key, b.market.key
            pair = ka, kb
            ev = cache.get(pair)
            if ev is None:
                if ka == kb:
                    return _EdgeEval(False, False, False, 0.0)
                if ka > kb:
                    a, b = b, a
                ev = _evaluate_edge(
                    a, b, quotes, baseline_states=baseline_states, baseline_limits=norm_limits,
                    fx_rates=fx_rates, cooldowns=cooldowns, instrument_cooldowns=instrument_cooldowns,
                    now=now, unknown_baseline_ineligible=unknown_baseline_ineligible, parsed_state=parsed_state,
                )
                reverse = ev if ev.ab_allowed == ev.ba_allowed else _EdgeEval(
                    ev.ba_allowed, ev.ab_allowed, ev.ready, ev.excess_bps)
                cache[(ka, kb)], cache[(kb, ka)] = (ev, reverse) if ka < kb else (reverse, ev)
                return cache[pair]
            return ev

        return fast_pair

    def eval_pair(inst_a, inst_b):
        ka, kb = inst_a.market.key, inst_b.market.key
        if ka == kb:
            return _EdgeEval(False, False, False, 0.0)
        if ka < kb:
            pair = (ka, kb)
            ev = cache.get(pair)
            if ev is None:
                ev = _evaluate_edge(
                    inst_a, inst_b, quotes,
                    baseline_states=baseline_states,
                    baseline_limits=norm_limits,
                    fx_rates=fx_rates,
                    cooldowns=cooldowns,
                    instrument_cooldowns=instrument_cooldowns,
                    now=now,
                    unknown_baseline_ineligible=unknown_baseline_ineligible,
                )
                cache[pair] = ev
            return ev
        pair = (kb, ka)
        ev = cache.get(pair)
        if ev is None:
            ev = _evaluate_edge(
                inst_b, inst_a, quotes,
                baseline_states=baseline_states,
                baseline_limits=norm_limits,
                fx_rates=fx_rates,
                cooldowns=cooldowns,
                instrument_cooldowns=instrument_cooldowns,
                now=now,
                unknown_baseline_ineligible=unknown_baseline_ineligible,
            )
            cache[pair] = ev
        return _EdgeEval(ev.ba_allowed, ev.ab_allowed, ev.ready, ev.excess_bps)

    return eval_pair


def _leg_passes_volume(inst, quotes, volume_floors, *, is_resident=False, allow_empty_quotes=True, inst_key=None):
    if volume_floors is None:
        return True
    if not isinstance(volume_floors, dict):
        return False
    if isinstance(quotes, _PlanQuotes):
        floor = quotes.floors.get(inst.market.exchange, quotes.floors.get("default"))
    else:
        raw_floor = volume_floors.get(inst.market.exchange, volume_floors.get("default"))
        floor = _safe_nonneg_float(raw_floor)
    # 显式传入成交额门槛但该交易所/默认门槛缺失或非法（如 inf/NaN/负值/bool）时一律 fail-closed。
    if floor is None:
        return False
    if floor == 0:
        return True
    if not quotes:
        return bool(allow_empty_quotes)
    k = inst_key if inst_key is not None else inst.market.key
    if isinstance(quotes, _PlanQuotes):
        vol = quotes.volumes.get(k)
    else:
        vol = _safe_nonneg_float(_quote_row(quotes, k).get("volume"))
    if vol is None:
        return False
    effective = floor * RESIDENT_VOLUME_HYSTERESIS if is_resident else floor
    return vol >= effective


def _pack_edges(pack, edge_fn, *, is_dex=False):
    edges = []
    if is_dex:
        dex_legs = [i for i in pack if i.market.exchange in DEX_VENUES]
        cex_legs = [i for i in pack if i.market.exchange not in DEX_VENUES]
        for d in dex_legs:
            for c in cex_legs:
                ev = edge_fn(d, c)
                if ev.any_allowed:
                    edges.append((d, c, ev))
    else:
        for a, b in combinations(pack, 2):
            ev = edge_fn(a, b)
            if ev.any_allowed:
                edges.append((a, b, ev))
    return edges


def _pack_components(pack, edge_fn, *, is_dex=False):
    edges = _pack_edges(pack, edge_fn, is_dex=is_dex)
    if not edges:
        return []
    adj = {}
    for a, b, _ in edges:
        ka, kb = a.market.key, b.market.key
        adj.setdefault(ka, set()).add(kb)
        adj.setdefault(kb, set()).add(ka)
    by_key = {i.market.key: i for i in pack}
    order_pos = {i.market.key: idx for idx, i in enumerate(pack)}
    visited = set()
    comps = []
    for inst in pack:
        start = inst.market.key
        if start in visited or start not in adj:
            continue
        stack = [start]
        comp_keys = set()
        while stack:
            cur = stack.pop()
            if cur in comp_keys:
                continue
            comp_keys.add(cur)
            visited.add(cur)
            for nxt in adj.get(cur, ()):
                if nxt not in comp_keys:
                    stack.append(nxt)
        ordered = tuple(by_key[k] for k in sorted(comp_keys, key=lambda x: order_pos[x]))
        if len(ordered) >= 2:
            comps.append(ordered)
    return comps


def _pack_legs_connected(pack, edge_fn, *, is_dex=False):
    if len(pack) < 2:
        return False
    comps = _pack_components(pack, edge_fn, is_dex=is_dex)
    return len(comps) == 1 and len(comps[0]) == len(pack)


def _prune_resident_pack(kept_pack, quotes, edge_fn, *, is_dex=False):
    """原驻留包若仅个别非固定腿失格或断边，按单连通分量裁剪保留唯一确定性最优合法原腿子包，绝不留断裂双分量或跨类偷换。"""
    if len(kept_pack) < 2:
        return ()
    if isinstance(quotes, _PlanQuotes) and len(kept_pack) == 2:
        a, b = kept_pack
        dex_count = int(a.market.exchange in DEX_VENUES) + int(b.market.exchange in DEX_VENUES)
        return kept_pack if dex_count == int(is_dex) and edge_fn(a, b).any_allowed else ()
    valid_comps = []
    for comp in _pack_components(kept_pack, edge_fn, is_dex=is_dex):
        if is_dex:
            if not (any(i.market.exchange in DEX_VENUES for i in comp)
                    and any(i.market.exchange not in DEX_VENUES for i in comp)):
                continue
        elif any(i.market.exchange in DEX_VENUES for i in comp):
            continue
        score, is_ready = _pack_score(comp, quotes, edge_fn, is_dex=is_dex)
        valid_comps.append(((is_ready, score, len(comp), tuple(i.market.key for i in comp)), comp))
    if not valid_comps:
        return ()
    valid_comps.sort(key=lambda item: item[0], reverse=True)
    return valid_comps[0][1]


def _pack_score(pack, quotes, edge_fn=None, *, is_dex=False, fx_rates=None, inst_keys=None):
    if edge_fn is None:
        edge_fn = _make_edge_cache(
            quotes, baseline_states=None, baseline_limits=DEFAULT_BASELINE_LIMITS,
            fx_rates=fx_rates, cooldowns=None, now=0.0, inst_keys=inst_keys,
        )
    if isinstance(quotes, _PlanQuotes):
        q_vols = quotes.volumes
        if len(pack) == 2:
            a, b = pack
            ev = edge_fn(a, b)
            if not ev.any_allowed or (is_dex and (a.market.exchange in DEX_VENUES) == (b.market.exchange in DEX_VENUES)):
                return 0.0, False
            ka = (inst_keys.get(id(a)) if inst_keys is not None else None) or a.market.key
            kb = (inst_keys.get(id(b)) if inst_keys is not None else None) or b.market.key
            vol_term = _vol_term(min(q_vols.get(ka) or 0.0, q_vols.get(kb) or 0.0))
            any_ready, best_excess = ev.ready, ev.excess_bps
        else:
            if inst_keys is not None:
                vols = sorted(q_vols.get(inst_keys.get(id(i)) or i.market.key) or 0.0 for i in pack)
            else:
                vols = sorted(q_vols.get(i.market.key) or 0.0 for i in pack)
            weak_vol = vols[0] if vols else 0.0
            second_vol = vols[-2] if len(vols) >= 2 else weak_vol
            vol_term = _vol_term(weak_vol if is_dex else second_vol)
            edges = _pack_edges(pack, edge_fn, is_dex=is_dex)
            if not edges:
                return 0.0, False
            any_ready = any(ev.ready for _, _, ev in edges)
            best_excess = max(ev.excess_bps for _, _, ev in edges if ev.ready or not any_ready)
    else:
        vols = sorted(_quote_volume(quotes, i.market.key) for i in pack)
        weak_vol = vols[0] if vols else 0.0
        second_vol = vols[-2] if len(vols) >= 2 else weak_vol
        vol_term = _vol_term(weak_vol if is_dex else second_vol)
        edges = _pack_edges(pack, edge_fn, is_dex=is_dex)
        if not edges:
            return 0.0, False
        any_ready = any(ev.ready for _, _, ev in edges)
        best_excess = max(ev.excess_bps for _, _, ev in edges if ev.ready or not any_ready)
    if any_ready:
        score = READY_BASE_SCORE + min(MAX_EXCESS_BPS, best_excess) * EXCESS_WEIGHT + vol_term
        return score, True
    max_norm = MAX_EXCESS_BPS * EXCESS_WEIGHT + VOL_LOG_CAP * VOL_WEIGHT
    raw_norm = min(1.0, (min(MAX_EXCESS_BPS, best_excess) * EXCESS_WEIGHT + vol_term) / max_norm)
    return WARMING_BASE_SCORE + raw_norm * WARMING_MAX_SPAN, False


def _peer_rank_score(cex_inst, ev, quotes):
    low_fee = LOW_FEE_CEX_BONUS if cex_inst.market.exchange in CROSSEX_LOW_FEE_CEX else 0.0
    return ev.excess_bps * EXCESS_WEIGHT + _vol_term(_quote_volume(quotes, cex_inst.market.key)) + low_fee


def _select_dex_pack(
    group,
    quotes,
    edge_fn=None,
    *,
    max_peers=MAX_DEX_PEERS,
    dex_live_exchanges=None,
    locked_keys=None,
):
    if edge_fn is None:
        edge_fn = _make_edge_cache(
            quotes, baseline_states=None, baseline_limits=DEFAULT_BASELINE_LIMITS,
            fx_rates=None, cooldowns=None, now=0.0,
        )
    by_key = {i.market.key: i for i in group}
    if locked_keys and all(k in by_key for k in locked_keys):
        locked_pack = tuple(by_key[k] for k in locked_keys)
        if (any(i.market.exchange in DEX_VENUES for i in locked_pack)
                and any(i.market.exchange not in DEX_VENUES for i in locked_pack)
                and _pack_legs_connected(locked_pack, edge_fn, is_dex=True)):
            return locked_pack

    dex_legs = [i for i in group if i.market.exchange in DEX_VENUES]
    cex_legs = [i for i in group if i.market.exchange not in DEX_VENUES]
    if not dex_legs or not cex_legs:
        return ()

    # 先验证健康 DEX<->CEX 边再选最优 DEX 腿，避免“无健康对腿的 DEX 腿”压死同币健康 DEX 腿。
    best_choice = None
    for d in dex_legs:
        healthy_peers = []
        for c in cex_legs:
            ev = edge_fn(d, c)
            if ev.any_allowed:
                healthy_peers.append((c, ev))
        if not healthy_peers:
            continue
        healthy_peers.sort(
            key=lambda item: (
                item[1].ready,
                _quote_volume(quotes, item[0].market.key) > 0,
                _peer_rank_score(item[0], item[1], quotes),
                item[0].market.exchange in CROSSEX_LOW_FEE_CEX,
                _quote_volume(quotes, item[0].market.key),
                item[0].market.key,
            ),
            reverse=True,
        )
        pack = (d,) + tuple(c for c, _ in healthy_peers[:max_peers])
        score, is_ready = _pack_score(pack, quotes, edge_fn, is_dex=True)
        is_live = dex_live_exchanges is None or d.market.exchange in dex_live_exchanges
        rank = (is_live, is_ready, score, _quote_volume(quotes, d.market.key), d.market.key)
        if best_choice is None or rank > best_choice[0]:
            best_choice = (rank, pack)
    return best_choice[1] if best_choice is not None else ()


def _select_cex_pack(group, quotes, edge_fn=None, *, max_legs=MAX_CEX_LEGS, locked_keys=None,
                     inst_keys=None, return_score=False):
    if edge_fn is None:
        edge_fn = _make_edge_cache(
            quotes, baseline_states=None, baseline_limits=DEFAULT_BASELINE_LIMITS,
            fx_rates=None, cooldowns=None, now=0.0, inst_keys=inst_keys,
        )
    if inst_keys is not None and isinstance(quotes, _PlanQuotes) and stage3_perf_fast_path_enabled():
        ik_get = inst_keys.get
        q_vols = quotes.volumes
        if locked_keys and len(locked_keys) >= 2:
            by_key = {(ik_get(id(i)) or i.market.key): i for i in group}
            if all(k in by_key for k in locked_keys):
                locked_pack = tuple(by_key[k] for k in locked_keys)
                if _pack_legs_connected(locked_pack, edge_fn, is_dex=False):
                    if return_score:
                        sc, _ = _pack_score(locked_pack, quotes, edge_fn, is_dex=False, inst_keys=inst_keys)
                        return locked_pack, sc
                    return locked_pack
        cex_legs = [i for i in group if i.market.exchange not in DEX_VENUES]
        n = len(cex_legs)
        if n < 2:
            return ((), 0.0) if return_score else ()
        leg_keys = [ik_get(id(i)) or i.market.key for i in cex_legs]
        leg_vols = [q_vols.get(k) or 0.0 for k in leg_keys]
        leg_vterms = [_vol_term(v) for v in leg_vols]
        leg_low_fee = [i.market.exchange in CROSSEX_LOW_FEE_CEX for i in cex_legs]
        edge_mat = [None] * (n * n)
        healthy_edges = []
        for idx_a in range(n):
            a = cex_legs[idx_a]
            ka = leg_keys[idx_a]
            va = leg_vols[idx_a]
            vta = leg_vterms[idx_a]
            la = leg_low_fee[idx_a]
            row_a = idx_a * n
            for idx_b in range(idx_a + 1, n):
                b = cex_legs[idx_b]
                ev = edge_fn(a, b)
                edge_mat[row_a + idx_b] = ev
                edge_mat[idx_b * n + idx_a] = ev
                if ev.ab_allowed or ev.ba_allowed:
                    kb = leg_keys[idx_b]
                    vb = leg_vols[idx_b]
                    vtb = leg_vterms[idx_b]
                    both_low_fee = LOW_FEE_CEX_BONUS if (la and leg_low_fee[idx_b]) else 0.0
                    edge_score = ev.excess_bps * EXCESS_WEIGHT + (vta if vta <= vtb else vtb) + both_low_fee
                    healthy_edges.append((
                        (ev.ready, edge_score, va if va >= vb else vb, ka, kb),
                        idx_a, idx_b,
                    ))
        if not healthy_edges:
            return ((), 0.0) if return_score else ()
        healthy_edges.sort(key=lambda item: item[0], reverse=True)
        _, first_i, second_i = healthy_edges[0]
        chosen_idx = [first_i, second_i]
        chosen = [cex_legs[first_i], cex_legs[second_i]]
        chosen_mask = (1 << first_i) | (1 << second_i)
        while len(chosen_idx) < max_legs:
            best_next = None
            for idx_c in range(n):
                if chosen_mask & (1 << idx_c):
                    continue
                any_ready = False
                best_ready_ex = -1.0
                best_any_ex = -1.0
                has_link = False
                row_c = idx_c * n
                for p_idx in chosen_idx:
                    ev = edge_mat[row_c + p_idx]
                    if ev.ab_allowed or ev.ba_allowed:
                        has_link = True
                        if ev.ready:
                            any_ready = True
                            if ev.excess_bps > best_ready_ex:
                                best_ready_ex = ev.excess_bps
                        if ev.excess_bps > best_any_ex:
                            best_any_ex = ev.excess_bps
                if not has_link:
                    continue
                best_ex = best_ready_ex if any_ready else best_any_ex
                vc = leg_vols[idx_c]
                lc = leg_low_fee[idx_c]
                low_fee = LOW_FEE_CEX_BONUS if lc else 0.0
                rank = (any_ready, best_ex * EXCESS_WEIGHT + leg_vterms[idx_c] + low_fee, lc, vc, leg_keys[idx_c])
                if best_next is None or rank > best_next[0]:
                    best_next = (rank, idx_c)
            if best_next is None:
                break
            nxt_i = best_next[1]
            chosen_idx.append(nxt_i)
            chosen.append(cex_legs[nxt_i])
            chosen_mask |= (1 << nxt_i)
        pack = tuple(chosen)
        if not return_score:
            return pack
        # 直接复用 edge_mat 与 leg_vterms 计算 CEX _pack_score，避免重复遍历 _pack_edges 与 _vol_term。
        c_len = len(chosen_idx)
        any_ready = False
        best_ready_ex = -1.0
        best_any_ex = -1.0
        for ci in range(c_len):
            row_ci = chosen_idx[ci] * n
            for cj in range(ci + 1, c_len):
                ev = edge_mat[row_ci + chosen_idx[cj]]
                if ev.ab_allowed or ev.ba_allowed:
                    if ev.ready:
                        any_ready = True
                        if ev.excess_bps > best_ready_ex:
                            best_ready_ex = ev.excess_bps
                    if ev.excess_bps > best_any_ex:
                        best_any_ex = ev.excess_bps
        best_excess = best_ready_ex if any_ready else best_any_ex
        if c_len == 2:
            v0, v1 = leg_vterms[chosen_idx[0]], leg_vterms[chosen_idx[1]]
            vol_term = v0 if v0 <= v1 else v1
        else:
            # second largest volume term (identical to _vol_term(sorted(vols)[-2]) since _vol_term is monotone)
            hi1 = hi2 = -1.0
            for ci in chosen_idx:
                vt = leg_vterms[ci]
                if vt >= hi1:
                    hi2 = hi1
                    hi1 = vt
                elif vt > hi2:
                    hi2 = vt
            vol_term = hi2 if hi2 >= 0.0 else hi1
        if any_ready:
            score = READY_BASE_SCORE + (MAX_EXCESS_BPS if best_excess > MAX_EXCESS_BPS else best_excess) * EXCESS_WEIGHT + vol_term
        else:
            max_norm = MAX_EXCESS_BPS * EXCESS_WEIGHT + VOL_LOG_CAP * VOL_WEIGHT
            raw_norm = min(1.0, ((MAX_EXCESS_BPS if best_excess > MAX_EXCESS_BPS else best_excess) * EXCESS_WEIGHT + vol_term) / max_norm)
            score = WARMING_BASE_SCORE + raw_norm * WARMING_MAX_SPAN
        return pack, score

    by_key = {i.market.key: i for i in group}
    if locked_keys and len(locked_keys) >= 2 and all(k in by_key for k in locked_keys):
        locked_pack = tuple(by_key[k] for k in locked_keys)
        if _pack_legs_connected(locked_pack, edge_fn, is_dex=False):
            return locked_pack

    cex_legs = [i for i in group if i.market.exchange not in DEX_VENUES]
    if len(cex_legs) < 2:
        return ()

    healthy_edges = []
    for a, b in combinations(cex_legs, 2):
        ev = edge_fn(a, b)
        if ev.any_allowed:
            va = _quote_volume(quotes, a.market.key)
            vb = _quote_volume(quotes, b.market.key)
            both_low_fee = (
                LOW_FEE_CEX_BONUS
                if (a.market.exchange in CROSSEX_LOW_FEE_CEX and b.market.exchange in CROSSEX_LOW_FEE_CEX)
                else 0.0
            )
            edge_score = ev.excess_bps * EXCESS_WEIGHT + _vol_term(min(va, vb)) + both_low_fee
            healthy_edges.append((
                (ev.ready, edge_score, max(va, vb), a.market.key, b.market.key),
                a, b,
            ))
    if not healthy_edges:
        return ()

    healthy_edges.sort(key=lambda item: item[0], reverse=True)
    _, first, second = healthy_edges[0]
    chosen = [first, second]
    chosen_keys = {first.market.key, second.market.key}
    while len(chosen) < max_legs:
        best_next = None
        for cand in cex_legs:
            if cand.market.key in chosen_keys:
                continue
            links = [edge_fn(cand, peer) for peer in chosen]
            links = [ev for ev in links if ev.any_allowed]
            if not links:
                continue
            any_ready = any(ev.ready for ev in links)
            best_ex = max(ev.excess_bps for ev in links if ev.ready) if any_ready else max(ev.excess_bps for ev in links)
            vc = _quote_volume(quotes, cand.market.key)
            low_fee = LOW_FEE_CEX_BONUS if cand.market.exchange in CROSSEX_LOW_FEE_CEX else 0.0
            rank = (any_ready, best_ex * EXCESS_WEIGHT + _vol_term(vc) + low_fee, cand.market.exchange in CROSSEX_LOW_FEE_CEX, vc, cand.market.key)
            if best_next is None or rank > best_next[0]:
                best_next = (rank, cand)
        if best_next is None:
            break
        chosen.append(best_next[1])
        chosen_keys.add(best_next[1].market.key)
    return tuple(chosen)


def _pack_is_shadow_dex(pack, dex_live_exchanges):
    if dex_live_exchanges is None:
        return False
    return any(
        i.market.exchange in DEX_VENUES and i.market.exchange not in dex_live_exchanges
        for i in pack
    )


def _build_allowed_edges(markets, classes, *, edge_fn=None, leg_open_ok=None):
    """逐方向裁决候选开仓边：即使端点被 pinned（仅保障订阅与平仓盘口），禁用方向或低于成交额下限的腿也不得放行新开候选。"""
    by_class = {}
    for key, inst in markets.items():
        cid = classes.get(key)
        if cid is not None:
            by_class.setdefault(cid, []).append(inst)
    edges = set()
    for members in by_class.values():
        for a, b in combinations(members, 2):
            if a.market.exchange == b.market.exchange:
                continue
            if leg_open_ok is not None and (not leg_open_ok(a) or not leg_open_ok(b)):
                continue
            ka, kb = a.market.key, b.market.key
            if edge_fn is None:
                edges.add((ka, kb))
                edges.add((kb, ka))
                continue
            ev = edge_fn(a, b)
            if ev.ab_allowed:
                edges.add((ka, kb))
            if ev.ba_allowed:
                edges.add((kb, ka))
    return frozenset(edges)


class ResidencyPlanner:
    """有界 192 槽调度器：安全腿固定 + 可交易边过滤 + 50/35/15 软配额 + 影子硬顶 + 滞回防抖。"""

    def __init__(
        self,
        *,
        capacity=MAX_SLOTS,
        min_residency_seconds=MIN_RESIDENCY_SECONDS,
        challenger_streak=CHALLENGER_STREAK,
        challenger_margin=CHALLENGER_MARGIN,
        rotation_window_seconds=ROTATION_WINDOW_SECONDS,
        max_rotations_per_window=MAX_ROTATIONS_PER_WINDOW,
        shadow_dex_slot_cap=DEFAULT_SHADOW_DEX_SLOT_CAP,
    ):
        self.capacity = int(capacity)
        self.min_residency_seconds = float(min_residency_seconds)
        self.challenger_streak = int(challenger_streak)
        self.challenger_margin = float(challenger_margin)
        self.rotation_window_seconds = float(rotation_window_seconds)
        self.max_rotations_per_window = int(max_rotations_per_window)
        self.shadow_dex_slot_cap = max(0, int(shadow_dex_slot_cap))
        self._resident_groups = {}     # identity -> {'entered_at', 'bucket', 'keys', 'is_dex', 'is_shadow_dex'}
        self._live_extras = {}         # identity -> market_key（已旁路挂载的 live DEX 腿，支持 Stage A->B 无缝晋升与余槽增挂）
        self._shadow_extras = {}       # identity -> market_key（已旁路挂载的影子 DEX 腿，供有余槽时跨轮稳态保留）
        self._fifth_cex_extras = {}    # identity -> market_key（S12 Stage B 余槽补齐的第 5 条 CEX 腿）
        self._challenger_streaks = {}  # identity -> (streak: int, keys: tuple, is_shadow: bool)
        self._rotations = []           # timestamps of non-pinned evictions
        self._last_seen_in_ws = {}     # identity -> float

    def reset(self):
        self._resident_groups.clear()
        self._live_extras.clear()
        self._shadow_extras.clear()
        self._fifth_cex_extras.clear()
        self._challenger_streaks.clear()
        self._rotations.clear()
        self._last_seen_in_ws.clear()

    def _prune_rotations(self, now):
        cutoff = now - self.rotation_window_seconds
        self._rotations = [t for t in self._rotations if t >= cutoff]

    def plan(
        self,
        eligible_groups,
        quotes,
        *,
        pinned_keys=(),
        pinned_instruments=None,
        now=0.0,
        volume_floors=None,
        baseline_states=None,
        baseline_limits=DEFAULT_BASELINE_LIMITS,
        fx_rates=None,
        cooldowns=None,
        instrument_cooldowns=None,
        dex_live_exchanges=None,
        shadow_dex_slot_cap=None,
        unknown_baseline_ineligible=False,
        excluded_exchanges=None,
        max_open_tick_bps=None,
        dex_quota_pct=None,
        inst_keys_hint=None,
        min_venues=MIN_VENUES,
        cex_only=True,
        fifth_leg_priority_ids=None,
    ):
        self._prune_rotations(now)
        eligible_groups = tuple(eligible_groups)
        ex_excluded, ex_valid = _normalize_excluded_exchanges(excluded_exchanges)
        exclude_all = not ex_valid
        eff_dex_pct = _resolve_dex_quota_pct(dex_quota_pct)
        fast = os.environ.get('CROSSEX_OPTW_P4B_FAST_PATH', '1') != '0'
        if fast and not isinstance(quotes, _PlanQuotes):
            quotes = _PlanQuotes(quotes, volume_floors)
        if instrument_cooldowns is not None:
            instrument_cooldowns = normalize_stored_instrument_cooldowns(instrument_cooldowns)
        pinned_set = frozenset(pinned_keys)
        eff_shadow_cap = self.shadow_dex_slot_cap if shadow_dex_slot_cap is None else max(0, int(shadow_dex_slot_cap))
        s3_plan_fast = stage3_perf_fast_path_enabled() and isinstance(quotes, _PlanQuotes)
        s3c_plan_fast = s3_plan_fast and stage3c_perf_fast_path_enabled()
        if s3c_plan_fast and inst_keys_hint is not None:
            inst_keys = dict(inst_keys_hint)
            ik_hget = inst_keys.get
            by_key = {}
            key_class = {}
            for identity, group in eligible_groups:
                for inst in group:
                    k = ik_hget(id(inst))
                    if k is None:
                        k = inst.market.key
                        inst_keys[id(inst)] = k
                    by_key[k] = inst
                    key_class[k] = identity
        else:
            inst_keys = {}
            by_key = {}
            key_class = {}
            for identity, group in eligible_groups:
                for inst in group:
                    k = inst.market.key
                    inst_keys[id(inst)] = k
                    by_key[k] = inst
                    key_class[k] = identity
        if pinned_instruments:
            for key, inst in pinned_instruments.items():
                inst_keys[id(inst)] = key
                if key not in by_key:
                    by_key[key] = inst
        edge_fn = _make_edge_cache(
            quotes,
            baseline_states=baseline_states,
            baseline_limits=baseline_limits,
            fx_rates=fx_rates,
            cooldowns=cooldowns,
            instrument_cooldowns=instrument_cooldowns,
            now=now,
            unknown_baseline_ineligible=unknown_baseline_ineligible,
            inst_keys=inst_keys if s3_plan_fast else None,
        )
        ik_arg = inst_keys if s3_plan_fast else None
        tick_cap_f = _safe_nonneg_float(max_open_tick_bps) if (s3c_plan_fast and max_open_tick_bps is not None) else None
        tick_cap_normal = (tick_cap_f is not None and 1e-250 < tick_cap_f < 1e250)
        tick_cap_lo = tick_cap_f * (1.0 - 1e-9) if tick_cap_normal else 0.0
        tick_cap_hi = tick_cap_f * (1.0 + 1e-9) if tick_cap_normal else 0.0
        tick_cap_res_lo = tick_cap_f * RESIDENT_TICK_HYSTERESIS * (1.0 - 1e-9) if tick_cap_normal else 0.0
        tick_cap_res_hi = tick_cap_f * RESIDENT_TICK_HYSTERESIS * (1.0 + 1e-9) if tick_cap_normal else 0.0
        tick_float_cache = {} if s3c_plan_fast else None
        q_mids = quotes.mids if s3c_plan_fast else None
        dex_peers_cap = _ws_dex_peers() if s3c_plan_fast else None
        vol_floors_is_dict = isinstance(volume_floors, dict)
        q_floors = quotes.floors if s3c_plan_fast else None
        q_def_floor = q_floors.get("default") if q_floors is not None else None
        q_vols = quotes.volumes if s3c_plan_fast else None
        q_has_quotes = quotes.has_quotes if s3c_plan_fast else False
        ex_excluded_cache = {} if s3c_plan_fast else None
        _isfinite_local = math.isfinite

        def _fast_tick_ok(inst, ik, is_res):
            if max_open_tick_bps is None:
                return True
            if tick_cap_normal and inst.price_grid_kind is None:
                raw_mid = q_mids.get(ik, 0.0)
                if 1e-250 < raw_mid < 1e250:
                    raw_tv = inst.tick
                    if type(raw_tv) in (str, float, int):
                        rt = tick_float_cache.get(raw_tv)
                        if rt is None:
                            rt = _safe_float(raw_tv)
                            tick_float_cache[raw_tv] = rt
                    else:
                        rt = _safe_float(raw_tv)
                    if 1e-250 < rt < 1e250:
                        tb = rt * 10000.0 / raw_mid
                        if _isfinite_local(tb):
                            if is_res:
                                if tb <= tick_cap_res_lo:
                                    return True
                                if tb >= tick_cap_res_hi:
                                    return False
                            else:
                                if tb <= tick_cap_lo:
                                    return True
                                if tb >= tick_cap_hi:
                                    return False
            return _leg_passes_tick_cap(
                inst, quotes, max_open_tick_bps, is_resident=is_res,
                inst_key=ik, cap_parsed=tick_cap_f, tick_cache=tick_float_cache)

        def _fast_ex_excluded(inst):
            if exclude_all:
                return True
            if not ex_excluded:
                return False
            ex = inst.market.exchange
            cached_ex = ex_excluded_cache.get(ex)
            if cached_ex is not None:
                return cached_ex
            res = (not isinstance(ex, str) or not ex.strip() or ex.strip().lower() in ex_excluded)
            ex_excluded_cache[ex] = res
            return res

        def _fast_vol_ok(inst, ik, is_res, allow_empty=True):
            if volume_floors is None:
                return True
            if not vol_floors_is_dict:
                return False
            fl = q_floors.get(inst.market.exchange, q_def_floor)
            if fl is None:
                return False
            if fl == 0:
                return True
            if not q_has_quotes:
                return allow_empty
            vol = q_vols.get(ik)
            if vol is None:
                return False
            return vol >= (fl * RESIDENT_VOLUME_HYSTERESIS if is_res else fl)

        markets = {}
        classes = {}
        active_pinned = set()
        for key in sorted(pinned_set):
            inst = by_key.get(key)
            if inst is None:
                continue
            markets[key] = inst
            if key in key_class:
                classes[key] = key_class[key]
            active_pinned.add(key)

        if s3c_plan_fast:
            ik_get_local = inst_keys.get

            def _leg_open_ok(inst):
                ik = ik_get_local(id(inst)) or inst.market.key
                return (not _fast_ex_excluded(inst)
                        and (not instrument_cooldowns or not instrument_cooldown_active(instrument_cooldowns, ik, now))
                        and _fast_vol_ok(inst, ik, False, allow_empty=False)
                        and _fast_tick_ok(inst, ik, False))
        else:
            def _leg_open_ok(inst):
                return (not _leg_exchange_excluded(inst, ex_excluded, exclude_all=exclude_all)
                        and not instrument_cooldown_active(instrument_cooldowns, inst.market.key, now)
                        and _leg_passes_volume(inst, quotes, volume_floors, is_resident=False, allow_empty_quotes=False)
                        and _leg_passes_tick_cap(inst, quotes, max_open_tick_bps, is_resident=False))

        pinned_overflow = len(markets) > self.capacity
        if pinned_overflow:
            self._challenger_streaks = {}
            self._live_extras = {}
            self._shadow_extras = {}
            self._fifth_cex_extras = {}
            for ident in self._resident_groups:
                self._last_seen_in_ws[ident] = now
            self._resident_groups = {}
            return ResidencyPlan(
                markets=markets,
                classes=classes,
                allowed_edges=_build_allowed_edges(markets, classes, edge_fn=edge_fn, leg_open_ok=_leg_open_ok),
                pinned_keys=frozenset(active_pinned),
                pinned_overflow=True,
                buckets={"pinned": len(markets), "dex": 0, "cex": 0, "explore": 0},
            )

        # 构建候选包：已驻留组若仅个别非固定腿失格/断边，只收缩至仍连通的合法原腿子包，
        # 若原包彻底失效则退出驻留（新组合作为全新挑战者参与竞争，绝不继承旧入场时间或跨类偷换）。
        locked_live = []       # (identity, bucket, pack, score, is_dex, False, entered_at)
        locked_shadow = []     # (identity, bucket, pack, score, True, True, entered_at)
        mature_live = []       # (identity, bucket, pack, score, is_dex, False)
        mature_shadow = []     # (identity, bucket, pack, score, True, True)
        shadow_res_groups = {} # identity -> strict challenger_group（供被影子硬顶/降额拒收的原驻留 shadow 同轮回退 live CEX）
        live_dex_res_groups = {}  # identity -> strict challenger_group（供被降额拒收的原驻留 live DEX 同轮回退 live CEX）
        dex_challengers = []   # (identity, pack, score, True, is_shadow)
        cex_challengers = []   # (identity, pack, score, False, False)
        cex_fallback_challengers = []  # 同币 live DEX 包的纯主流 CEX 候补（不污染默认 35% 下的纯 DEX has_cex 语义）
        group_shadow_dex = {}  # identity -> 严格达标的非活 DEX 腿列表（供余槽旁路挂载，覆盖原驻留与新入场 live CEX）
        group_strict_cex = {}  # identity -> 严格达标的 CEX 腿列表（供 S12 Stage B 余槽补齐第 5 腿）
        eligible_identities = set()
        retired_residents = set()
        prune_hopeless = ws_prune_hopeless_enabled()
        fifth_leg_on = ws_fifth_leg_enabled()
        eff_min_venues = max(2, int(min_venues)) if isinstance(min_venues, int) and not isinstance(min_venues, bool) else MIN_VENUES

        for identity, group in eligible_groups:
            hopeless_pure_cex = False
            if prune_hopeless:
                if cex_only:
                    cat_ref_venues = {i.market.exchange for i in group if i.market.exchange not in DEX_VENUES}
                else:
                    cat_ref_venues = {
                        i.market.exchange for i in group
                        if (i.market.exchange not in DEX_VENUES)
                        or (i.market.exchange in BATCH_URLS and not _leg_exchange_excluded(i, ex_excluded, exclude_all=exclude_all))
                    }
                if len(cat_ref_venues) < eff_min_venues:
                    hopeless_pure_cex = True
            prev_res = self._resident_groups.get(identity)
            prev_keys = set(prev_res["keys"]) if prev_res is not None else set()
            if s3c_plan_fast:
                fg = []
                for inst in group:
                    ik = inst_keys[id(inst)]
                    is_res = ik in prev_keys if prev_keys else False
                    if (not _fast_ex_excluded(inst)
                            and (not instrument_cooldowns or not instrument_cooldown_active(instrument_cooldowns, ik, now))
                            and _fast_vol_ok(inst, ik, is_res)
                            and _fast_tick_ok(inst, ik, is_res)):
                        fg.append(inst)
                if len(fg) < 2:
                    continue
                filtered_group = tuple(fg)
                if prev_res is not None:
                    strict_group = tuple(
                        inst for inst in filtered_group
                        if (_fast_vol_ok(inst, inst_keys[id(inst)], False)
                            and _fast_tick_ok(inst, inst_keys[id(inst)], False))
                    )
                else:
                    strict_group = filtered_group
            elif s3_plan_fast:
                fg = []
                for inst in group:
                    ik = inst_keys[id(inst)]
                    is_res = ik in prev_keys if prev_keys else False
                    if (not _leg_exchange_excluded(inst, ex_excluded, exclude_all=exclude_all)
                            and (not instrument_cooldowns or not instrument_cooldown_active(instrument_cooldowns, ik, now))
                            and _leg_passes_volume(inst, quotes, volume_floors, is_resident=is_res, inst_key=ik)
                            and (max_open_tick_bps is None or _leg_passes_tick_cap(inst, quotes, max_open_tick_bps, is_resident=is_res))):
                        fg.append(inst)
                if len(fg) < 2:
                    continue
                filtered_group = tuple(fg)
                if prev_res is not None:
                    strict_group = tuple(
                        inst for inst in filtered_group
                        if (_leg_passes_volume(inst, quotes, volume_floors, is_resident=False, inst_key=inst_keys[id(inst)])
                            and (max_open_tick_bps is None or _leg_passes_tick_cap(inst, quotes, max_open_tick_bps, is_resident=False)))
                    )
                else:
                    strict_group = filtered_group
            else:
                filtered_group = tuple(
                    inst for inst in group
                    if (not _leg_exchange_excluded(inst, ex_excluded, exclude_all=exclude_all)
                        and not instrument_cooldown_active(instrument_cooldowns, inst.market.key, now)
                        and _leg_passes_volume(inst, quotes, volume_floors, is_resident=(inst.market.key in prev_keys))
                        and _leg_passes_tick_cap(inst, quotes, max_open_tick_bps, is_resident=(inst.market.key in prev_keys)))
                )
                if len(filtered_group) < 2:
                    continue
                strict_group = (
                    tuple(
                        inst for inst in filtered_group
                        if (_leg_passes_volume(inst, quotes, volume_floors, is_resident=False)
                            and _leg_passes_tick_cap(inst, quotes, max_open_tick_bps, is_resident=False))
                    )
                    if prev_res is not None else filtered_group
                )
            if dex_live_exchanges is not None:
                s_dex = tuple(
                    i for i in strict_group
                    if i.market.exchange in DEX_VENUES and i.market.exchange not in dex_live_exchanges
                )
                if s_dex:
                    group_shadow_dex[identity] = s_dex
            if fifth_leg_on:
                s_cex = tuple(i for i in strict_group if i.market.exchange not in DEX_VENUES)
                if len(s_cex) > MAX_CEX_LEGS:
                    group_strict_cex[identity] = s_cex
            if prev_res is not None and len(prev_res["keys"]) >= 2:
                group_by_key = {(inst_keys[id(i)] if s3c_plan_fast else i.market.key): i for i in filtered_group}
                is_dex = bool(prev_res.get("is_dex"))
                if not is_dex and hopeless_pure_cex:
                    # S11: 已驻留的必败纯 CEX 包立即退出驻留（active_pinned 腿已在 Step 0 豁免保护）。
                    record_fast_path('s11_ws_prune_hopeless', 'pruned_resident')
                    retired_residents.add(identity)
                    continue
                kept_orig = tuple(group_by_key[k] for k in prev_res["keys"] if k in group_by_key)
                surviving = _prune_resident_pack(kept_orig, quotes, edge_fn, is_dex=is_dex)
                if surviving:
                    score, _ = _pack_score(surviving, quotes, edge_fn, is_dex=is_dex, inst_keys=ik_arg)
                    cur_shadow = _pack_is_shadow_dex(surviving, dex_live_exchanges) if is_dex else False
                    extra_inst = None
                    promoted_score = score
                    if not is_dex:
                        prev_extra_key = self._live_extras.get(identity) or self._shadow_extras.get(identity)
                        if prev_extra_key is not None:
                            strict_by_key = {i.market.key: i for i in strict_group}
                            cand_d = strict_by_key.get(prev_extra_key)
                            if (cand_d is not None
                                    and cand_d.market.exchange in DEX_VENUES
                                    and (dex_live_exchanges is None or cand_d.market.exchange in dex_live_exchanges)
                                    and cand_d.market.key not in {i.market.key for i in surviving}):
                                already_pinned = cand_d.market.key in active_pinned and cand_d.market.key in markets
                                if _leg_open_ok(cand_d):
                                    open_cex = tuple(c for c in surviving if _leg_open_ok(c))
                                    linked_cex = tuple(c for c in open_cex if edge_fn(cand_d, c).any_allowed)
                                    if linked_cex:
                                        extra_inst = cand_d
                                        dex_score, _ = _pack_score((cand_d,) + linked_cex, quotes, edge_fn, is_dex=True)
                                        promoted_score = max(score, dex_score)
                                elif already_pinned and not quotes:
                                    # 空行情时仍被 pin 的原旁路腿占 0 增量槽：保留跨轮记忆；若配置了正成交额门槛，开仓边仍由 _build_allowed_edges 严格拦截。
                                    if any(edge_fn(cand_d, c).any_allowed for c in surviving):
                                        extra_inst = cand_d
                                        promoted_score = score
                    bname = prev_res["bucket"] if prev_res["bucket"] in ("dex", "cex", "explore") else ("dex" if is_dex else "cex")
                    # Stage B -> A 降级为 shadow 时解除 15m 锁包以立即接受硬顶裁减；
                    # Stage A -> B 晋升为 live 时原地保留（零轮换）并立即归还影子额度。
                    downgraded_to_shadow = cur_shadow and (prev_res.get("is_shadow_dex") is False)
                    if now - prev_res["entered_at"] < self.min_residency_seconds and not downgraded_to_shadow:
                        if cur_shadow:
                            locked_shadow.append((identity, bname, surviving, score, is_dex, True, prev_res["entered_at"]))
                            if not hopeless_pure_cex:
                                shadow_res_groups[identity] = strict_group
                        else:
                            locked_live.append((identity, bname, surviving, score, is_dex, False, prev_res["entered_at"], extra_inst, promoted_score))
                            if is_dex and not hopeless_pure_cex:
                                live_dex_res_groups[identity] = strict_group
                    else:
                        if cur_shadow:
                            mature_shadow.append((identity, bname, surviving, score, is_dex, True))
                            if not hopeless_pure_cex:
                                shadow_res_groups[identity] = strict_group
                        else:
                            mature_live.append((identity, bname, surviving, score, is_dex, False, extra_inst, promoted_score))
                            if is_dex and not hopeless_pure_cex:
                                live_dex_res_groups[identity] = strict_group
                    eligible_identities.add(identity)
                    continue
                # 原包已完全失效：注销旧驻留身份，下方若有全新合法组包则以全新挑战者身份入场。
                retired_residents.add(identity)

            # 对新组合严格按新挑战者门槛（非 85% 滞回）过滤，防止失格残腿借重选钻空子。
            challenger_group = strict_group
            if len(challenger_group) < 2:
                continue
            if fast and len(challenger_group) == 2:
                a, b = challenger_group
                a_dex = a.market.exchange in DEX_VENUES
                b_dex = b.market.exchange in DEX_VENUES
                if a_dex and b_dex:
                    continue
                is_dex = a_dex or b_dex
                if not is_dex and hopeless_pure_cex:
                    record_fast_path('s11_ws_prune_hopeless', 'pruned')
                    continue
                pack = (b, a) if b_dex else (a, b)
                if not edge_fn(*pack).any_allowed:
                    continue
                shadow = is_dex and _pack_is_shadow_dex(pack, dex_live_exchanges)
                if shadow and sum(i.market.key not in active_pinned for i in pack) > eff_shadow_cap:
                    continue
                score, _ = _pack_score(pack, quotes, edge_fn, is_dex=is_dex, inst_keys=ik_arg)
                pool = dex_challengers if is_dex else cex_challengers
                pool.append((identity, pack, score, is_dex, shadow))
                eligible_identities.add(identity)
                continue
            if s3c_plan_fast and not any(i.market.exchange in DEX_VENUES for i in challenger_group):
                dpack = ()
            else:
                dpack = _select_dex_pack(
                    challenger_group,
                    quotes,
                    edge_fn,
                    max_peers=dex_peers_cap if s3c_plan_fast else _ws_dex_peers(),
                    dex_live_exchanges=dex_live_exchanges,
                    locked_keys=None,
                )
            if len(dpack) >= 2:
                score, _ = _pack_score(dpack, quotes, edge_fn, is_dex=True, inst_keys=ik_arg)
                is_shadow = _pack_is_shadow_dex(dpack, dex_live_exchanges)
                if not is_shadow:
                    dex_challengers.append((identity, dpack, score, True, False))
                    # 若同币亦具备合法主流 CEX 包，同步录入独立 CEX 候补池，避免 DEX 配额满后将主流大币挡在 CEX 池外。
                    if not hopeless_pure_cex:
                        if s3c_plan_fast:
                            cpack_fb, cscore_fb = _select_cex_pack(
                                challenger_group, quotes, edge_fn, locked_keys=None, inst_keys=ik_arg, return_score=True)
                            if len(cpack_fb) >= 2:
                                cex_fallback_challengers.append((identity, cpack_fb, cscore_fb, False, False))
                        else:
                            cpack_fb = _select_cex_pack(challenger_group, quotes, edge_fn, locked_keys=None, inst_keys=ik_arg)
                            if len(cpack_fb) >= 2:
                                cscore_fb, _ = _pack_score(cpack_fb, quotes, edge_fn, is_dex=False, inst_keys=ik_arg)
                                cex_fallback_challengers.append((identity, cpack_fb, cscore_fb, False, False))
                    eligible_identities.add(identity)
                    continue
                if not hopeless_pure_cex:
                    if s3c_plan_fast:
                        cpack, cscore = _select_cex_pack(
                            challenger_group, quotes, edge_fn, locked_keys=None, inst_keys=ik_arg, return_score=True)
                    else:
                        cpack = _select_cex_pack(challenger_group, quotes, edge_fn, locked_keys=None, inst_keys=ik_arg)
                        cscore = _pack_score(cpack, quotes, edge_fn, is_dex=False, inst_keys=ik_arg)[0] if len(cpack) >= 2 else 0.0
                    if len(cpack) >= 2:
                        # 只要同组存在合法 live CEX 包，一律直接进入 live CEX 优先通道（绝不被任何 shadow 抢槽）；
                        # 其影子 DEX 腿统一由末段余槽旁路挂载逻辑按真实连通边与剩余硬顶处理。
                        cex_challengers.append((identity, cpack, cscore, False, False))
                        eligible_identities.add(identity)
                        continue
                shadow_non_pinned = sum(1 for i in dpack if i.market.key not in active_pinned)
                if shadow_non_pinned <= eff_shadow_cap:
                    dex_challengers.append((identity, dpack, score, True, True))
                    eligible_identities.add(identity)
                continue
            if hopeless_pure_cex:
                record_fast_path('s11_ws_prune_hopeless', 'pruned')
                continue
            if s3c_plan_fast:
                cpack, score = _select_cex_pack(
                    challenger_group, quotes, edge_fn, locked_keys=None, inst_keys=ik_arg, return_score=True)
                if len(cpack) >= 2:
                    cex_challengers.append((identity, cpack, score, False, False))
                    eligible_identities.add(identity)
            else:
                cpack = _select_cex_pack(challenger_group, quotes, edge_fn, locked_keys=None, inst_keys=ik_arg)
                if len(cpack) >= 2:
                    score, _ = _pack_score(cpack, quotes, edge_fn, is_dex=False, inst_keys=ik_arg)
                    cex_challengers.append((identity, cpack, score, False, False))
                    eligible_identities.add(identity)

        for ident in list(self._resident_groups):
            if ident not in eligible_identities or ident in retired_residents:
                self._last_seen_in_ws[ident] = now
                del self._resident_groups[ident]
                self._challenger_streaks.pop(ident, None)

        chosen_entries = []  # list of (identity, bucket, keys, is_dex, is_shadow_dex)
        chosen_identities = set()
        shadow_dex_keys = set()
        dex_budget_keys = set()
        bucket_counts = {"pinned": len(markets), "dex": 0, "cex": 0, "explore": 0}
        round_won_challengers = {}  # ident -> (pack_keys, is_shadow)
        round_promoted_challengers = set()
        reset_entered_identities = set()

        free_total = max(0, self.capacity - len(active_pinned))
        # 在 Step 1 驻留预留前即预先判定降额 DEX 硬顶，避免原驻留 DEX/Shadow 包（含解除 pinned 后）或旁路晋升腿突破已降配额。
        has_cex_pre = (
            any(not item[4] for item in locked_live)
            or any(not item[4] for item in mature_live)
            or bool(cex_challengers)
            or (eff_dex_pct < DEFAULT_DEX_QUOTA_PCT and bool(cex_fallback_challengers))
        )
        if not has_cex_pre and eff_dex_pct < DEFAULT_DEX_QUOTA_PCT:
            for strict_grp in (*shadow_res_groups.values(), *live_dex_res_groups.values()):
                if len(strict_grp) >= 2 and len(_select_cex_pack(strict_grp, quotes, edge_fn, locked_keys=None)) >= 2:
                    has_cex_pre = True
                    break
        enforce_lowered_dex_cap = eff_dex_pct < DEFAULT_DEX_QUOTA_PCT and has_cex_pre
        dex_cap = (free_total * eff_dex_pct) // 100 if enforce_lowered_dex_cap else None

        def _entry_dex_non_pinned_keys(keys, is_dex):
            if is_dex:
                return {k for k in keys if k not in active_pinned}
            return {
                k for k in keys
                if k not in active_pinned and k in by_key and by_key[k].market.exchange in DEX_VENUES
            }

        def marginal_cost(pack, extra_existing=None):
            existing = markets if extra_existing is None else (markets.keys() | extra_existing)
            return sum(1 for i in pack if i.market.key not in existing)

        def shadow_fits(pack, is_shadow):
            if not is_shadow:
                return True
            non_pinned_keys = {i.market.key for i in pack if i.market.key not in active_pinned}
            return len(shadow_dex_keys | non_pinned_keys) <= eff_shadow_cap

        def dex_fits(keys, is_dex):
            if dex_cap is None:
                return True
            need = _entry_dex_non_pinned_keys(keys, is_dex)
            if not need:
                return True
            return len(dex_budget_keys | need) <= dex_cap

        def add_pack(identity, pack, bucket, is_dex, is_shadow, *, enforce_shadow_cap=True, enforce_dex_cap=True):
            if identity in chosen_identities:
                return False
            if enforce_shadow_cap and not shadow_fits(pack, is_shadow):
                return False
            pkeys = tuple(i.market.key for i in pack)
            if enforce_dex_cap and not dex_fits(pkeys, is_dex):
                return False
            cost = marginal_cost(pack)
            if len(markets) + cost > self.capacity:
                return False
            for inst in pack:
                k = inst.market.key
                if k not in markets:
                    markets[k] = inst
                classes[k] = identity
            if is_shadow:
                for inst in pack:
                    if inst.market.key not in active_pinned:
                        shadow_dex_keys.add(inst.market.key)
            dex_budget_keys.update(_entry_dex_non_pinned_keys(pkeys, is_dex))
            chosen_entries.append((identity, bucket, pkeys, is_dex, is_shadow))
            chosen_identities.add(identity)
            bucket_counts[bucket] += cost
            return True

        # 1) 严格分层全序预留：pinned > 全部 locked_live 核心 > 全部 mature_live 核心 >
        #    已晋升 live DEX 旁路腿（先锁后熟，原子合入所属组贯穿 Step 2/3a/3b 与重建）> locked_shadow > mature_shadow。
        # 先确保全部 live 核心组入槽再附加旁路腿，杜绝先处理组的旁路腿挤掉后处理组的锁定/成熟核心腿。
        entry_idx_by_id = {}
        mature_idx_by_id = {}
        pending_live_extras = []  # list of (priority_tier, sort_score, identity, bname, extra_inst, promoted_score)

        locked_live.sort(key=lambda item: (item[6], -item[3], item[0]))
        for identity, bname, pack, _, is_dex, _, entered_at, extra_inst, promoted_score in locked_live:
            if add_pack(identity, pack, bname, is_dex, False, enforce_shadow_cap=False):
                entry_idx_by_id[identity] = len(chosen_entries) - 1
                if extra_inst is not None:
                    pending_live_extras.append((0, entered_at, -promoted_score, identity, bname, extra_inst, promoted_score))

        kept_mature = []
        mature_live.sort(key=lambda x: (x[3], x[0]), reverse=True)
        for identity, bname, pack, score, is_dex, _, extra_inst, promoted_score in mature_live:
            if add_pack(identity, pack, bname, is_dex, False, enforce_shadow_cap=False):
                entry_idx_by_id[identity] = len(chosen_entries) - 1
                mature_idx_by_id[identity] = len(kept_mature)
                kept_mature.append((identity, bname, pack, score, is_dex, False))
                if extra_inst is not None:
                    pending_live_extras.append((1, 0.0, -promoted_score, identity, bname, extra_inst, promoted_score))

        # 旁路腿附加顺序：所有锁定组优先于成熟组；锁定组内按 entered_at 升序（再按 promoted_score 降序），
        # 成熟组内与 mature_live 一致按 promoted_score 降序择优；非 pinned 旁路 DEX 腿统一计入 dex_budget_keys。
        pending_live_extras.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
        eligible_live_extras = {}
        for _, _, _, identity, bname, extra_inst, promoted_score in pending_live_extras:
            k = extra_inst.market.key
            eligible_live_extras[identity] = k
            extra_non_pin = set() if k in active_pinned else {k}
            if dex_cap is not None and extra_non_pin and len(dex_budget_keys | extra_non_pin) > dex_cap:
                continue
            cost = 0 if k in markets else 1
            if len(markets) + cost > self.capacity:
                continue
            if k not in markets:
                markets[k] = extra_inst
            classes[k] = identity
            bucket_counts[bname] += cost
            dex_budget_keys.update(extra_non_pin)
            ce_idx = entry_idx_by_id[identity]
            ce_id, ce_b, ce_keys, ce_dex, ce_sh = chosen_entries[ce_idx]
            chosen_entries[ce_idx] = (ce_id, ce_b, ce_keys + (k,), ce_dex, ce_sh)
            if identity in mature_idx_by_id:
                km_idx = mature_idx_by_id[identity]
                km_id, km_b, km_pack, _, km_dex, km_sh = kept_mature[km_idx]
                kept_mature[km_idx] = (km_id, km_b, km_pack + (extra_inst,), promoted_score, km_dex, km_sh)

        locked_shadow.sort(key=lambda item: (item[6], -item[3], item[0]))
        for identity, bname, pack, _, is_dex, _, _ in locked_shadow:
            add_pack(identity, pack, bname, is_dex, True, enforce_shadow_cap=True)

        mature_shadow.sort(key=lambda x: (x[3], x[0]), reverse=True)
        for item in mature_shadow:
            identity, bname, pack, score, is_dex, _ = item
            if add_pack(identity, pack, bname, is_dex, True, enforce_shadow_cap=True):
                kept_mature.append(item)

        # 若原驻留 shadow / live DEX 包因硬顶收紧/降额/解除 pin/Stage B->A 未获预留，当轮立即回退用其合法 live CEX 包竞争，
        # 并在随后重算软配额；若以全新 CEX 包入场则重置其 entered_at 享受完整最短驻留期。
        for ident, strict_grp in shadow_res_groups.items():
            if ident in chosen_identities or len(strict_grp) < 2:
                continue
            cpack = _select_cex_pack(strict_grp, quotes, edge_fn, locked_keys=None)
            if len(cpack) >= 2:
                cscore, _ = _pack_score(cpack, quotes, edge_fn, is_dex=False)
                cex_challengers.append((ident, cpack, cscore, False, False))
                reset_entered_identities.add(ident)
        if enforce_lowered_dex_cap:
            for ident, strict_grp in live_dex_res_groups.items():
                if ident in chosen_identities or len(strict_grp) < 2:
                    continue
                cpack = _select_cex_pack(strict_grp, quotes, edge_fn, locked_keys=None)
                if len(cpack) >= 2:
                    cscore, _ = _pack_score(cpack, quotes, edge_fn, is_dex=False)
                    cex_fallback_challengers.append((ident, cpack, cscore, False, False))
                    reset_entered_identities.add(ident)

        live_dex_challengers = [c for c in dex_challengers if not c[4]]
        shadow_dex_challengers = [c for c in dex_challengers if c[4]]
        all_cex_challengers = cex_challengers + cex_fallback_challengers
        has_dex = any(e[3] for e in chosen_entries) or bool(live_dex_challengers) or (eff_shadow_cap > 0 and bool(shadow_dex_challengers))
        # 默认 35% 下仅以纯 CEX 组判定 has_cex 保持既有单测语义；显式下调 DEX 配额（<35%）时保留 Step 1 前已确定的 has_cex_pre，
        # 防止已获预留的 DEX 驻留组携带合法 CEX 候补却未触发回退时误将 dex_cap 解除导致跨轮震荡。
        has_cex = (has_cex_pre or any(not e[3] for e in chosen_entries) or bool(cex_challengers)
                   or (eff_dex_pct < DEFAULT_DEX_QUOTA_PCT and bool(cex_fallback_challengers)))
        enforce_lowered_dex_cap = eff_dex_pct < DEFAULT_DEX_QUOTA_PCT and has_cex
        dex_cap = (free_total * eff_dex_pct) // 100 if enforce_lowered_dex_cap else None
        if not has_cex:
            target_dex = free_total
            target_cex = 0
        elif not has_dex or eff_dex_pct == 0:
            target_cex = (free_total * 85) // 100
            target_dex = 0
        else:
            target_dex = (free_total * eff_dex_pct) // 100
            target_cex = (free_total * (85 - eff_dex_pct)) // 100
        target_explore = max(0, free_total - target_dex - target_cex)

        # 2) 按 35/50/15 软配额填充真正空闲的剩余槽位：先完成所有 live 挑战者各桶及溢出填充，再接纳 shadow（受硬顶约束），
        # 确保 shadow 包绝不挤占本可溢出入场的 live CEX / live DEX 包。

        def fill_free_bucket(challengers, bucket_name, slot_cap):
            if slot_cap <= 0 or not challengers:
                return
            used = 0
            ordered = sorted(challengers, key=lambda x: (not x[4], x[2], x[0]), reverse=True)
            for identity, pack, _, is_dex, is_shadow in ordered:
                if identity in chosen_identities:
                    continue
                if not shadow_fits(pack, is_shadow):
                    continue
                if is_dex and not dex_fits(tuple(i.market.key for i in pack), True):
                    continue
                cost = marginal_cost(pack)
                if used + cost <= slot_cap and len(markets) + cost <= self.capacity:
                    target_bucket = ("dex" if is_dex else "cex") if bucket_name == "overflow" else bucket_name
                    if add_pack(identity, pack, target_bucket, is_dex, is_shadow, enforce_shadow_cap=True):
                        used += cost
                        round_promoted_challengers.add(identity)

        def build_explore(pool):
            out = []
            for identity, pack, base_score, is_dex, is_shadow in pool:
                if identity in chosen_identities:
                    continue
                last_seen = self._last_seen_in_ws.get(identity)
                wait_bonus = EXPLORE_MIN_WAIT_BONUS if last_seen is None else min(
                    EXPLORE_MIN_WAIT_BONUS, max(0.0, (now - last_seen) / 3600.0)
                )
                out.append((identity, pack, base_score + wait_bonus, is_dex, is_shadow))
            return out

        def _dedup_live_pool(dex_list, cex_list, *, prefer_cex=False):
            seen_ids = set()
            merged = []
            order = (cex_list, dex_list) if prefer_cex else (dex_list, cex_list)
            for grp in order:
                for item in grp:
                    ident = item[0]
                    if ident not in seen_ids:
                        seen_ids.add(ident)
                        merged.append(item)
            return merged

        # 显式下调 DEX 配额（<35%）且存在 CEX 池时，对驻留/主桶/explore/overflow/轮换/shadow/旁路腿
        # 统一以 dex_budget_keys <= dex_cap 执行总额度约束（纯 Shadow 旁路候选仍沿用正配额 dex_cap，绝不被 has_dex=False 归零）。
        dex_used_for_primary = len(dex_budget_keys) if enforce_lowered_dex_cap else bucket_counts["dex"]
        fill_free_bucket(live_dex_challengers, "dex", max(0, target_dex - dex_used_for_primary))
        fill_free_bucket(all_cex_challengers, "cex", max(0, target_cex - bucket_counts["cex"]))
        merged_live_pool = _dedup_live_pool(live_dex_challengers, all_cex_challengers, prefer_cex=enforce_lowered_dex_cap)
        fill_free_bucket(build_explore(merged_live_pool), "explore", max(0, target_explore - bucket_counts["explore"]))
        if len(markets) < self.capacity:
            fill_free_bucket(merged_live_pool, "overflow", self.capacity - len(markets))

        # 3a) 先执行全部 live 挑战替换（确保 4 腿 live CEX 可先借剩余空槽换出成熟组，绝不被 shadow 提前占槽）。
        rotations_left = max(0, self.max_rotations_per_window - len(self._rotations))
        live_remaining = []
        seen_live_rem = set()
        if enforce_lowered_dex_cap:
            rem_sources = (
                ("cex", sorted(all_cex_challengers, key=lambda x: (x[2], x[0]), reverse=True)),
                ("dex", sorted(live_dex_challengers, key=lambda x: (x[2], x[0]), reverse=True)),
            )
        else:
            rem_sources = (
                ("dex", sorted(live_dex_challengers, key=lambda x: (x[2], x[0]), reverse=True)),
                ("cex", sorted(all_cex_challengers, key=lambda x: (x[2], x[0]), reverse=True)),
            )
        for bname, src in rem_sources:
            for identity, pack, score, is_dex, _ in src:
                rem_key = (identity, is_dex)
                if identity not in chosen_identities and rem_key not in seen_live_rem:
                    seen_live_rem.add(rem_key)
                    live_remaining.append((identity, bname, pack, score, is_dex, False))

        def _rebuild_from_challenge(fixed_entries, active_mature):
            nonlocal markets, classes, chosen_entries, chosen_identities, shadow_dex_keys, dex_budget_keys, bucket_counts, kept_mature
            markets = {}
            classes = {}
            for key in sorted(active_pinned):
                inst = by_key.get(key)
                if inst is not None:
                    markets[key] = inst
                    if key in key_class:
                        classes[key] = key_class[key]
            chosen_entries = []
            chosen_identities = set()
            shadow_dex_keys = set()
            dex_budget_keys = set()
            bucket_counts = {"pinned": len(markets), "dex": 0, "cex": 0, "explore": 0}
            for identity, bucket, keys, is_dex, is_shadow in fixed_entries:
                pack = tuple(by_key[k] for k in keys if k in by_key)
                add_pack(identity, pack, bucket, is_dex, is_shadow, enforce_shadow_cap=is_shadow, enforce_dex_cap=True)
            new_kept = []
            for item in active_mature:
                identity, bucket, pack, _, is_dex, is_shadow = item
                if add_pack(identity, pack, bucket, is_dex, is_shadow, enforce_shadow_cap=is_shadow, enforce_dex_cap=True):
                    new_kept.append(item)
            kept_mature = new_kept

        evaluated_live_ids = set()

        def _pending_live_ids():
            ids = {
                ident for ident, (_, is_sh) in round_won_challengers.items()
                if not is_sh and ident not in chosen_identities and ident not in round_promoted_challengers
            }
            if rotations_left <= 0:
                for lident, _, lpack, _, _, _ in live_remaining:
                    if (lident in chosen_identities or lident in round_promoted_challengers
                            or lident in evaluated_live_ids):
                        continue
                    prev = self._challenger_streaks.get(lident)
                    if (isinstance(prev, tuple) and len(prev) == 3 and prev[2] is False
                            and prev[1] == tuple(sorted(i.market.key for i in lpack))):
                        ids.add(lident)
            return ids

        def _has_pending_live_challenge():
            return bool(_pending_live_ids())

        def _run_step3(chal_list, *, live_free_pool=()):
            nonlocal rotations_left
            if not chal_list or not kept_mature:
                return
            mature_ids = {m[0] for m in kept_mature}
            fixed_entries = [e for e in chosen_entries if e[0] not in mature_ids]
            active_mature = list(kept_mature)
            swapped = False
            base_keys = None
            victims = None
            without_victim = {}

            def current_base_keys():
                nonlocal base_keys
                if fast and base_keys is not None:
                    return base_keys
                bkeys = set(active_pinned)
                for _, _, fkeys, _, _ in fixed_entries:
                    bkeys.update(fkeys)
                for _, _, mpack, _, _, _ in active_mature:
                    for inst in mpack:
                        bkeys.add(inst.market.key)
                base_keys = bkeys
                return bkeys

            dex_key_counts = {}
            mature_dex_keys = []
            if dex_cap is not None:
                for _, _, fkeys, fis_dex, _ in fixed_entries:
                    for k in _entry_dex_non_pinned_keys(fkeys, fis_dex):
                        dex_key_counts[k] = dex_key_counts.get(k, 0) + 1
                for _, _, mpack, _, mis_dex, _ in active_mature:
                    mdk = frozenset(_entry_dex_non_pinned_keys((inst.market.key for inst in mpack), mis_dex))
                    mature_dex_keys.append(mdk)
                    for k in mdk:
                        dex_key_counts[k] = dex_key_counts.get(k, 0) + 1

            def _add_fixed_dex(keys, is_dex):
                if dex_cap is None:
                    return
                for k in _entry_dex_non_pinned_keys(keys, is_dex):
                    dex_key_counts[k] = dex_key_counts.get(k, 0) + 1

            def _pop_mature_dex(pos):
                if dex_cap is None:
                    return
                for k in mature_dex_keys.pop(pos):
                    cnt = dex_key_counts.get(k, 0) - 1
                    if cnt <= 0:
                        dex_key_counts.pop(k, None)
                    else:
                        dex_key_counts[k] = cnt

            def trial_dex_count(extra_dex_keys=(), skip_mature_idx=None):
                total = len(dex_key_counts)
                removed = ()
                if skip_mature_idx is not None:
                    mdk = mature_dex_keys[skip_mature_idx]
                    if mdk:
                        removed = {k for k in mdk if dex_key_counts.get(k, 0) == 1}
                        total -= len(removed)
                if extra_dex_keys:
                    for k in extra_dex_keys:
                        if k not in dex_key_counts or k in removed:
                            total += 1
                return total

            def admit_free_live():
                nonlocal swapped
                for lident, lbucket, lpack, _, lis_dex, _ in live_free_pool:
                    if lident in chosen_identities or lident in round_promoted_challengers:
                        continue
                    lkeys = tuple(i.market.key for i in lpack)
                    if dex_cap is not None and lis_dex:
                        l_dex_keys = _entry_dex_non_pinned_keys(lkeys, True)
                        if len(l_dex_keys) > dex_cap or trial_dex_count(l_dex_keys) > dex_cap:
                            continue
                    if len(current_base_keys() | set(lkeys)) <= self.capacity:
                        fixed_entries.append((lident, lbucket, lkeys, lis_dex, False))
                        _add_fixed_dex(lkeys, lis_dex)
                        if fast:
                            current_base_keys().update(lkeys)
                            without_victim.clear()
                        round_promoted_challengers.add(lident)
                        swapped = True

            def trial_shadow_count(extra_pack=None, skip_mature_idx=None):
                skeys = set()
                for _, _, fkeys, _, fshadow in fixed_entries:
                    if fshadow:
                        for k in fkeys:
                            if k not in active_pinned:
                                skeys.add(k)
                for j, (_, _, mpack, _, _, mshadow) in enumerate(active_mature):
                    if j != skip_mature_idx and mshadow:
                        for inst in mpack:
                            if inst.market.key not in active_pinned:
                                skeys.add(inst.market.key)
                if extra_pack is not None:
                    for inst in extra_pack:
                        if inst.market.key not in active_pinned:
                            skeys.add(inst.market.key)
                return len(skeys)

            def current_streak_for(cident, ckey_sig, cis_shadow):
                prev = self._challenger_streaks.get(cident)
                if isinstance(prev, tuple) and len(prev) == 3 and prev[1] == ckey_sig and prev[2] == cis_shadow:
                    return prev[0]
                return 0

            for cident, cbucket, cpack, cscore, cis_dex, cis_shadow in chal_list:
                if cident in round_won_challengers or cident in chosen_identities or cident in round_promoted_challengers:
                    continue
                ckeys = tuple(i.market.key for i in cpack)
                ckey_sig = tuple(sorted(ckeys))
                c_dex_keys = _entry_dex_non_pinned_keys(ckeys, True) if (dex_cap is not None and cis_dex) else ()
                if dex_cap is not None and cis_dex and len(c_dex_keys) > dex_cap:
                    if not cis_shadow:
                        evaluated_live_ids.add(cident)
                    continue
                if len(current_base_keys() | set(ckeys)) <= self.capacity:
                    if cis_shadow:
                        admit_free_live()
                        if cident in round_promoted_challengers or _has_pending_live_challenge():
                            continue
                    if (len(current_base_keys() | set(ckeys)) <= self.capacity
                            and (not cis_shadow or trial_shadow_count(extra_pack=cpack) <= eff_shadow_cap)
                            and (dex_cap is None or not cis_dex or trial_dex_count(c_dex_keys) <= dex_cap)):
                        fixed_entries.append((cident, cbucket, ckeys, cis_dex, cis_shadow))
                        _add_fixed_dex(ckeys, cis_dex)
                        if fast:
                            current_base_keys().update(ckeys)
                            without_victim.clear()
                        round_promoted_challengers.add(cident)
                        swapped = True
                        continue
                if rotations_left <= 0:
                    continue
                if not cis_shadow:
                    evaluated_live_ids.add(cident)
                if victims is None or not fast:
                    victims = sorted(range(len(active_mature)), key=lambda i: (active_mature[i][3], active_mature[i][0]))
                evict_pos = None
                for idx in victims:
                    vident, _, vpack, vscore, _, vshadow = active_mature[idx]
                    if cis_shadow and not vshadow:
                        continue
                    res_meta = self._resident_groups.get(vident)
                    if res_meta is None or now - res_meta["entered_at"] < self.min_residency_seconds:
                        continue
                    threshold = max(vscore * self.challenger_margin, vscore + 1.0)
                    if cscore < threshold:
                        if fast:
                            break
                        continue
                    if cis_shadow and trial_shadow_count(extra_pack=cpack, skip_mature_idx=idx) > eff_shadow_cap:
                        continue
                    if dex_cap is not None and cis_dex and trial_dex_count(c_dex_keys, skip_mature_idx=idx) > dex_cap:
                        continue
                    if not fast or idx not in without_victim:
                        trial_keys = set(active_pinned)
                        for _, _, fkeys, _, _ in fixed_entries:
                            trial_keys.update(fkeys)
                        for j, (_, _, mpack, _, _, _) in enumerate(active_mature):
                            if j != idx:
                                trial_keys.update(inst.market.key for inst in mpack)
                        without_victim[idx] = trial_keys
                    size = len(without_victim[idx].union(ckeys))
                    if cis_shadow and _has_pending_live_challenge() and size > len(current_base_keys()):
                        continue
                    if size <= self.capacity:
                        evict_pos = idx
                        break
                if evict_pos is None:
                    continue
                round_won_challengers[cident] = (ckey_sig, cis_shadow)
                next_streak = current_streak_for(cident, ckey_sig, cis_shadow) + 1
                if next_streak >= self.challenger_streak:
                    active_mature.pop(evict_pos)
                    _pop_mature_dex(evict_pos)
                    base_keys = victims = None
                    without_victim.clear()
                    fixed_entries.append((cident, cbucket, ckeys, cis_dex, cis_shadow))
                    _add_fixed_dex(ckeys, cis_dex)
                    self._rotations.append(now)
                    rotations_left -= 1
                    round_promoted_challengers.add(cident)
                    swapped = True
                    admit_free_live()

            admit_free_live()
            if swapped:
                _rebuild_from_challenge(fixed_entries, active_mature)

        if rotations_left > 0 and live_remaining:
            _run_step3(live_remaining, live_free_pool=live_remaining)

        # S12 Stage B：全部 Stage A 核心包选定后、shadow_dex 之前，仅利用剩余空槽为 is_dex=False 4 腿活跃组补第 5 条 CEX 腿。
        # 严格守恒 len(markets) <= min(self.capacity, MAX_SLOTS)、单轮新增 <=5、总计 <= CROSSEX_WS_5TH_CEX_MAX_EXTRA (<=36)；
        # 无空槽即 no-op，绝不改写 Stage A 核心包的 keys（维持 MAX_CEX_LEGS=4）。
        prev_fifth_extras = self._fifth_cex_extras
        new_fifth_extras = {}
        if fifth_leg_on:
            max_extra_cap = ws_fifth_cex_max_extra()
            slot_cap = min(self.capacity, MAX_SLOTS)
            prio_set = frozenset(fifth_leg_priority_ids) if fifth_leg_priority_ids else frozenset()
            if max_extra_cap > 0 and group_strict_cex:
                fifth_candidates = []
                for ident, _, keys, is_dex, is_shadow in chosen_entries:
                    if is_dex or is_shadow:
                        continue
                    cex_pool = group_strict_cex.get(ident)
                    if not cex_pool:
                        continue
                    core_cex = tuple(
                        markets[k] for k in keys
                        if k in markets and markets[k].market.exchange not in DEX_VENUES
                    )
                    if len(core_cex) != MAX_CEX_LEGS:
                        continue
                    core_exchanges = {c.market.exchange for c in core_cex}
                    prev_k = prev_fifth_extras.get(ident)
                    best_cand = None
                    for cand in cex_pool:
                        ck = cand.market.key
                        if cand.market.exchange in core_exchanges:
                            continue
                        already_in = ck in markets
                        if already_in and ck not in active_pinned:
                            continue
                        if not _leg_open_ok(cand):
                            continue
                        evs = [edge_fn(cand, c) for c in core_cex]
                        evs = [ev for ev in evs if ev.any_allowed]
                        if not evs:
                            continue
                        any_ready = any(ev.ready for ev in evs)
                        best_ex = max(ev.excess_bps for ev in evs if ev.ready) if any_ready else max(ev.excess_bps for ev in evs)
                        crank = (ck == prev_k, any_ready, best_ex, _quote_volume(quotes, ck), ck)
                        if best_cand is None or crank > best_cand[0]:
                            best_cand = (crank, cand, already_in)
                    if best_cand is None:
                        continue
                    _, chosen_5th, already_in = best_cand
                    is_renewal = (chosen_5th.market.key == prev_k)
                    is_prio = (ident in prio_set) or (core_cex[0].base in prio_set)
                    pscore, _ = _pack_score(core_cex, quotes, edge_fn, is_dex=False, inst_keys=ik_arg)
                    fifth_candidates.append((is_renewal, is_prio, pscore, ident, chosen_5th, already_in))

                # 优先级：已挂载续保防抖 > 近期命中 ws_sync 缺腿组 > pack_score 降序 > identity
                fifth_candidates.sort(key=lambda x: (x[0], x[1], x[2], x[3]), reverse=True)
                added_this_round = 0
                for is_renewal, _is_prio, _pscore, ident, chosen_5th, already_in in fifth_candidates:
                    if len(new_fifth_extras) >= max_extra_cap:
                        break
                    if not is_renewal and added_this_round >= MAX_FIFTH_CEX_PER_ROUND:
                        continue
                    need_slot = 0 if already_in else 1
                    if need_slot > 0 and len(markets) + need_slot > slot_cap:
                        continue
                    ck = chosen_5th.market.key
                    if not already_in:
                        markets[ck] = chosen_5th
                        classes[ck] = ident
                        bucket_counts["cex"] += 1
                    new_fifth_extras[ident] = ck
                    if not is_renewal:
                        added_this_round += 1
                        record_fast_path('s12_ws_fifth_leg', 'added')
                    else:
                        record_fast_path('s12_ws_fifth_leg', 'renewed')
        self._fifth_cex_extras = new_fifth_extras

        # 3b) 全部 live 填槽与挑战完成后（且无在途未晋升 live 挑战连胜），依次执行：
        # ① 纯 shadow 空槽填补 -> ② shadow 间成熟替换 -> ③ 末段余槽旁路挂载影子 DEX 腿；
        # 当存在在途 live 挑战时暂停新增 shadow，但对已挂载旁路腿在不挤占在途 live 净槽位需求的前提下稳态保留。
        pending_ids = _pending_live_ids()
        if not pending_ids:
            if len(markets) < self.capacity and shadow_dex_challengers:
                sh_dex_used = len(dex_budget_keys) if enforce_lowered_dex_cap else bucket_counts["dex"]
                fill_free_bucket(shadow_dex_challengers, "dex", max(0, target_dex - sh_dex_used))
                fill_free_bucket(build_explore(shadow_dex_challengers), "explore", max(0, target_explore - bucket_counts["explore"]))
                if len(markets) < self.capacity:
                    fill_free_bucket(shadow_dex_challengers, "overflow", self.capacity - len(markets))

            shadow_remaining = [
                (identity, "dex", pack, score, is_dex, True)
                for identity, pack, score, is_dex, _ in sorted(shadow_dex_challengers, key=lambda x: (x[2], x[0]), reverse=True)
                if identity not in chosen_identities
            ]
            if rotations_left > 0 and shadow_remaining:
                _run_step3(shadow_remaining, live_free_pool=live_remaining)

        prev_live_extras = self._live_extras
        # 凡所属 live CEX 核心组仍留在 chosen_entries 且原旁路腿本轮仍合格（含仅因临时容量压缩暂缓挂载者），
        # 均保留其 _live_extras 记忆，待下一轮槽位释放时自动恢复挂载。
        new_live_extras = {
            ident: eligible_live_extras[ident]
            for ident, _, _, _, _ in chosen_entries
            if ident in eligible_live_extras
        }
        self._live_extras = new_live_extras

        new_shadow_extras = {}
        pending_ids = _pending_live_ids()
        reserved_for_pending = 0
        # A feasible swap can reserve at most the number of currently empty slots.
        if pending_ids and kept_mature and (not fast or len(markets) < self.capacity):
            remaining_keys = {}
            cur_market_keys = set(markets)
            mature_ids_now = {m[0] for m in kept_mature}
            fixed_keys_now = set(active_pinned)
            for ident, _, fkeys, _, _ in chosen_entries:
                if ident not in mature_ids_now:
                    fixed_keys_now.update(fkeys)
            for lident, _, lpack, lscore, _, _ in live_remaining:
                if lident not in pending_ids:
                    continue
                lkeys = {i.market.key for i in lpack}
                best_need = None
                for idx, (vident, _, _, vscore, _, _) in enumerate(kept_mature):
                    res_meta = self._resident_groups.get(vident)
                    if res_meta is None or now - res_meta["entered_at"] < self.min_residency_seconds:
                        continue
                    if lscore < max(vscore * self.challenger_margin, vscore + 1.0):
                        continue
                    if not fast or idx not in remaining_keys:
                        rkeys = set(fixed_keys_now)
                        for j, (_, _, mpack, _, _, _) in enumerate(kept_mature):
                            if j != idx:
                                rkeys.update(inst.market.key for inst in mpack)
                        remaining_keys[idx] = rkeys
                    size = len(remaining_keys[idx] | lkeys)
                    if size <= self.capacity:
                        need = max(0, size - len(cur_market_keys))
                        if best_need is None or need < best_need:
                            best_need = need
                if best_need is not None and best_need > reserved_for_pending:
                    reserved_for_pending = best_need

        if group_shadow_dex:
            # 优先保留上轮已挂载的旁路腿（含 Stage B->A 刚降级回 shadow 的原 live 旁路腿，以及正被 pin 占 0 增量槽的旁路腿），
            # 无在途 live 挑战时再接纳新增旁路影子腿；均要求与通过 _leg_open_ok 的实际入选 CEX 腿有合法边。
            ordered_entries = sorted(
                chosen_entries,
                key=lambda e: (e[0] in self._shadow_extras or e[0] in prev_live_extras, e[0]),
                reverse=True,
            )
            for ident, _, keys, is_dex, is_shadow in ordered_entries:
                if is_dex or is_shadow or ident in new_live_extras:
                    continue
                prev_extra_key = self._shadow_extras.get(ident) or prev_live_extras.get(ident)
                if pending_ids and prev_extra_key is None:
                    continue
                cand_dex = group_shadow_dex.get(ident)
                if not cand_dex:
                    continue
                cex_insts = tuple(
                    markets[k] for k in keys
                    if k in markets and markets[k].market.exchange not in DEX_VENUES and _leg_open_ok(markets[k])
                )
                all_cex_insts = tuple(
                    markets[k] for k in keys
                    if k in markets and markets[k].market.exchange not in DEX_VENUES
                )
                if not cex_insts and not (not quotes and all_cex_insts):
                    continue
                best_d = None
                for d in cand_dex:
                    if pending_ids and d.market.key != prev_extra_key:
                        continue
                    already_pinned = d.market.key in active_pinned and d.market.key in markets
                    if already_pinned:
                        if d.market.key != prev_extra_key:
                            continue
                    elif d.market.key in markets:
                        continue
                    if not _leg_open_ok(d) and not (already_pinned and not quotes):
                        continue
                    peer_cex = cex_insts if cex_insts else (all_cex_insts if (already_pinned and not quotes) else ())
                    if not peer_cex:
                        continue
                    non_pin_d = set() if already_pinned else (set() if d.market.key in active_pinned else {d.market.key})
                    cost_d = 0 if already_pinned else 1
                    if cost_d > 0 and len(markets) + cost_d + reserved_for_pending > self.capacity:
                        continue
                    if len(shadow_dex_keys | non_pin_d) > eff_shadow_cap:
                        continue
                    if dex_cap is not None and non_pin_d and len(dex_budget_keys | non_pin_d) > dex_cap:
                        continue
                    evs = [edge_fn(d, c) for c in peer_cex]
                    evs = [ev for ev in evs if ev.any_allowed]
                    if not evs:
                        continue
                    any_ready = any(ev.ready for ev in evs)
                    best_ex = max(ev.excess_bps for ev in evs if ev.ready) if any_ready else max(ev.excess_bps for ev in evs)
                    rank = (d.market.key == prev_extra_key, any_ready, best_ex, _quote_volume(quotes, d.market.key), d.market.key)
                    if best_d is None or rank > best_d[0]:
                        best_d = (rank, d, non_pin_d, already_pinned)
                if best_d is not None:
                    _, chosen_d, non_pin_d, already_pinned = best_d
                    if not already_pinned:
                        markets[chosen_d.market.key] = chosen_d
                        classes[chosen_d.market.key] = ident
                        shadow_dex_keys.update(non_pin_d)
                        dex_budget_keys.update(non_pin_d)
                        bucket_counts["dex"] += 1
                    new_shadow_extras[ident] = chosen_d.market.key
        self._shadow_extras = new_shadow_extras

        new_streaks = {}
        for ident, (ckeys, cis_shadow) in round_won_challengers.items():
            if ident not in chosen_identities and ident not in round_promoted_challengers and ident in eligible_identities:
                prev = self._challenger_streaks.get(ident)
                prev_n = prev[0] if (isinstance(prev, tuple) and len(prev) == 3 and prev[1] == ckeys and prev[2] == cis_shadow) else 0
                new_streaks[ident] = (prev_n + 1, ckeys, cis_shadow)
        # 仅对因 5m 轮换窗口耗尽而“完全未被本轮评估”的 live 挑战者保留上轮同态连胜；本轮已评估失败者一律清零。
        if rotations_left <= 0:
            for lident, _, lpack, _, _, _ in live_remaining:
                if (lident in new_streaks or lident in chosen_identities
                        or lident in round_promoted_challengers or lident in evaluated_live_ids
                        or lident not in eligible_identities):
                    continue
                lkey_sig = tuple(sorted(i.market.key for i in lpack))
                prev = self._challenger_streaks.get(lident)
                if isinstance(prev, tuple) and len(prev) == 3 and prev[2] is False and prev[1] == lkey_sig:
                    new_streaks[lident] = prev
        self._challenger_streaks = new_streaks

        new_residents = {}
        for identity, bucket, keys, is_dex, is_shadow in chosen_entries:
            extra_key = new_live_extras.get(identity)
            core_keys = tuple(k for k in keys if k != extra_key) if extra_key is not None else keys
            prev = self._resident_groups.get(identity)
            if prev is None or identity in reset_entered_identities or prev.get("is_dex") != is_dex:
                entered_at = now
            else:
                entered_at = prev["entered_at"]
            new_residents[identity] = {
                "entered_at": entered_at,
                "bucket": bucket,
                "keys": core_keys,
                "is_dex": is_dex,
                "is_shadow_dex": is_shadow,
            }
            self._last_seen_in_ws[identity] = now
        for ident in set(self._resident_groups) - set(new_residents):
            self._last_seen_in_ws[ident] = now
        self._resident_groups = new_residents

        return ResidencyPlan(
            markets=markets,
            classes=classes,
            allowed_edges=_build_allowed_edges(markets, classes, edge_fn=edge_fn, leg_open_ok=_leg_open_ok),
            pinned_keys=frozenset(active_pinned),
            pinned_overflow=False,
            buckets=bucket_counts,
        )
