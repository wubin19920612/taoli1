"""Shared strict JSON, finite Decimal, and bounded float parsing helpers (zero I/O)."""
from contextlib import contextmanager
from decimal import Decimal, MAX_EMAX, MIN_EMIN, ROUND_CEILING, getcontext, localcontext
import copy
import json
import math
import os
import ssl
import threading

from tools.fill_sim.core import dec


_OS_ENVIRON_TYPE = type(os.environ)
_IS_POSIX_ENV = os.name == 'posix'
_ENV_RAW_KEYS = {}
_ENV_ZERO = b'0' if _IS_POSIX_ENV else '0'


def _env_flag_ne_zero(name, default_on):
    """动态读取布尔开关（兼容 patch.dict(os.environ)），避免高频热路径重复 UTF-8 编解码。"""
    env = os.environ
    if type(env) is _OS_ENVIRON_TYPE:
        data = getattr(env, '_data', None)
        if type(data) is dict:
            raw_key = _ENV_RAW_KEYS.get(name)
            if raw_key is None:
                raw_key = name.encode('utf-8') if _IS_POSIX_ENV else name.upper()
                _ENV_RAW_KEYS[name] = raw_key
            raw = data.get(raw_key)
            if raw is None:
                return default_on
            return raw != _ENV_ZERO
    return env.get(name, '1' if default_on else '0') != '0'


def stage1_perf_fast_path_enabled():
    """阶段 1 性能优化总开关（动态读取，默认开启；设 '0' 100% 退回基线行为）。"""
    return _env_flag_ne_zero('CROSSEX_STAGE1_PERF_FAST_PATH', True)


def stage15_perf_fast_path_enabled():
    """阶段 1.5 尾延迟削峰总开关（动态读取，默认开启；设 '0' 100% 退回 6a328f0 基线行为）。"""
    return _env_flag_ne_zero('CROSSEX_STAGE15_PERF_FAST_PATH', True)


def stage3_perf_fast_path_enabled():
    """阶段 3A CPU/唤醒优化总开关（动态读取，默认开启；设 '0' 100% 退回 7a31d7b 基线语义）。"""
    return _env_flag_ne_zero('CROSSEX_STAGE3_PERF_FAST_PATH', True)


def stage3c_perf_fast_path_enabled():
    """阶段 3C 纯 Python 瘦身总开关（默认开启，受阶段 3A 总开关门控；设 '0' 100% 退回 0bc337d 语义）。"""
    return stage3_perf_fast_path_enabled() and _env_flag_ne_zero('CROSSEX_STAGE3C_PERF_FAST_PATH', True)


def stage3d_perf_fast_path_enabled():
    """阶段 3D crossex-exec 深度降耗总开关（默认开启，受阶段 3A 总开关门控；设 '0' 秒级回退 3C 语义）。"""
    return stage3_perf_fast_path_enabled() and _env_flag_ne_zero('CROSSEX_STAGE3D_PERF_FAST_PATH', True)


def send_latency_trim_enabled():
    """发单门禁延迟专项总闸：每次调用动态读取；'0' 时 100% 退回 0231fc9。"""
    return _env_flag_ne_zero('CROSSEX_SEND_LATENCY_TRIM', True)


def ioc_adaptive_pad_enabled():
    """主线①a INTENT 阶段自适应保护限价垫开关（默认 '1' 开启；设 '0' 退回固定 3bps）。"""
    return _env_flag_ne_zero('CROSSEX_IOC_ADAPTIVE_PAD', True)


def ioc_send_shrink_enabled():
    """主线①b stage='send' 写 SENT 前原子向下缩量开关（默认 '1' 开启；设 '0' 退回原路径）。"""
    return _env_flag_ne_zero('CROSSEX_IOC_SEND_SHRINK', True)


def maker_prewal_release_enabled():
    """主线②a/②b maker_open 门禁前置、check_order 去重与零拷贝快照开关（默认 '1' 开启；设 '0' 退回基线）。"""
    return _env_flag_ne_zero('CROSSEX_MAKER_PREWAL_RELEASE', True)


def reconcile_batch_enabled():
    """主线②c 5s reconcile 三段合批开关（默认 '1' 开启；设 '0' 退回逐条写盘原路径）。"""
    return _env_flag_ne_zero('CROSSEX_RECONCILE_BATCH', True)


def book_skew_diag_enabled():
    """主线③ open_book_skew_ms 滞后盘口内存分桶诊断开关（默认 '1' 开启；设 '0' 关计数且旁路 gate_lag 阈值）。"""
    return _env_flag_ne_zero('CROSSEX_BOOK_SKEW_DIAG', True)


def fast_txn_meta_readonly_enabled():
    """S1 事务内只读 meta 冻结缓存与私有 memo 复用开关（默认 '0' 关闭；设 '1' 开启）。"""
    return _env_flag_ne_zero('CROSSEX_FAST_TXN_META_READONLY', False)


def fast_income_readonly_enabled():
    """S2 _require_external_income 与 Maker 建单证明只读快照复用开关（默认 '0' 关闭；设 '1' 开启）。"""
    return _env_flag_ne_zero('CROSSEX_FAST_INCOME_READONLY', False)


def fast_exposure_rows_enabled():
    """S3 内存非排除订单缓存直供 exposure_rows 与覆写分支开关（默认 '0' 关闭；设 '1' 开启）。"""
    return _env_flag_ne_zero('CROSSEX_FAST_EXPOSURE_ROWS', False)


def fast_exposure_delta_enabled():
    """S3B 增量敞口折叠索引开关（默认 '0' 关闭；设 '1' 开启，配 S3 回落与 1/20 影子自降）。"""
    return _env_flag_ne_zero('CROSSEX_FAST_EXPOSURE_DELTA', False)


def fast_journal_fp_enabled():
    """S4 journal_positions 白名单 journal_fill_fp 开关（默认 '0' 关闭；设 '1' 开启，严禁 split/identities 复用）。"""
    return _env_flag_ne_zero('CROSSEX_FAST_JOURNAL_FP', False)


def fast_ownership_delta_enabled():
    """S5 _orders_crossex_identities_snapshot 与 _orders_contracts_snapshot 增量维护开关（默认 '0' 关闭；设 '1' 开启）。"""
    return _env_flag_ne_zero('CROSSEX_FAST_OWNERSHIP_DELTA', False)


def fast_pair_read_ctx_enabled():
    """S6 双腿/同调用栈 PairReadCtx 只读输入复用开关（默认 '0' 关闭；设 '1' 开启，绝不跳过任何风控谓词）。"""
    return _env_flag_ne_zero('CROSSEX_FAST_PAIR_READ_CTX', False)


def fast_clean_txn_probes_enabled():
    """CVR 阶段 2 模块 1：写前洁净门禁对齐、惰性冻结探针记忆、CTE 单键 Meta 缓存与 risk_settings 零深拷贝缓存（默认 '0'，受总闸统辖）。"""
    return send_latency_trim_enabled() and _env_flag_ne_zero('CROSSEX_FAST_CLEAN_TXN_PROBES', False)


def fast_orders_aux_delta_enabled():
    """CVR 阶段 2 模块 2：journal_positions S13 与 _usdc_max_order_ms S16 O(1) 增量索引（默认 '0'，受总闸统辖）。"""
    return send_latency_trim_enabled() and _env_flag_ne_zero('CROSSEX_FAST_ORDERS_AUX_DELTA', False)


def fast_exposure_override_enabled():
    """CVR 阶段 2 模块 3：override_intents / price_overrides S15 S3B 纯读投影与 S3 判空兜底（默认 '0'，受总闸统辖）。"""
    return send_latency_trim_enabled() and _env_flag_ne_zero('CROSSEX_FAST_EXPOSURE_OVERRIDE', False)


def fast_io_lane_budget_enabled():
    """S7 FastIO 单桶后台保留水位让路 + 前台有界等待可取消退票开关（默认 '0' 关闭；设 '1' 开启，速率/burst/429 联锁不变）。"""
    return os.environ.get('CROSSEX_FAST_IO_LANE_BUDGET', '0') != '0'


def prewarm_per_venue_concurrency_enabled():
    """S8 Prewarmer 跨所并发上限 2（同所 <=1、单所 4/3s 不变）+ 缺失 history/oi 成对交错排优开关（默认 '0'）。"""
    return os.environ.get('CROSSEX_PREWARM_PER_VENUE_CONCURRENCY', '0') != '0'


def prewarm_binance_gap_seconds():
    """S9B Binance 预热单所间隔独立开关（D5 默认 '0' 关闭返回 None -> 沿用 4/3s；正数夹逼 [0.5, 2.0]）。"""
    raw = os.environ.get('CROSSEX_PREWARM_BINANCE_GAP_S', '0')
    if raw is None:
        return None
    text = raw.strip()
    if not text or text == '0':
        return None
    try:
        val = float(text)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val) or val <= 0:
        return None
    return max(0.5, min(2.0, val))


def bitget_batch_oi_mode():
    """S10 Bitget 批量 OI 模式开关（D6 默认 '0'；仅合法值 '0'|'shadow'|'live'，非法值回退 '0'）。"""
    raw = os.environ.get('CROSSEX_BITGET_BATCH_OI', '0')
    if raw is None:
        return '0'
    mode = raw.strip().lower()
    if mode in ('0', 'shadow', 'live'):
        return mode
    return '0'


def ws_prune_hopeless_enabled():
    """S11 ws_residency 禁止不足 min_venues 的纯 CEX 必败包占槽开关（默认 '0' 关闭；active_pinned 豁免）。"""
    return os.environ.get('CROSSEX_WS_PRUNE_HOPELESS', '0') != '0'


def ws_fifth_leg_enabled():
    """S12 ws_residency Stage B 余槽补齐 5-CEX 第 5 腿开关（D7 默认 '0' 关闭；单轮 <=5，总计 <=36）。"""
    return os.environ.get('CROSSEX_WS_FIFTH_LEG', '0') != '0'


def ws_fifth_cex_max_extra():
    """S12 第 5 腿总新增硬顶 CROSSEX_WS_5TH_CEX_MAX_EXTRA（D7 默认 36，夹逼 [0, 36]）。"""
    raw = os.environ.get('CROSSEX_WS_5TH_CEX_MAX_EXTRA', '36')
    if raw is None:
        return 36
    text = raw.strip()
    if not text or not text.isascii() or not text.isdecimal() or len(text) > 6:
        return 36
    val = int(text)
    return max(0, min(36, val))


def shadow_replay_diag_enabled():
    """主线③ 有界只读影子诊断开关（D8 默认 '0' 关闭；零判决影响，绝不放宽任何 live 门槛）。"""
    return os.environ.get('CROSSEX_SHADOW_REPLAY_DIAG', '0') != '0'


_FAST_PATH_STATS_LOCK = threading.Lock()
_FAST_PATH_STATS = {}
_FAST_PATH_MAX_FEATURES = 64
_FAST_PATH_MAX_OUTCOMES = 32


def record_fast_path(feature, outcome):
    """纯内存有界记录快路径命中/回落计数（默认开启、零 I/O、绝不抛异常）。"""
    try:
        with _FAST_PATH_STATS_LOCK:
            bucket = _FAST_PATH_STATS.get(feature)
            if bucket is None:
                if len(_FAST_PATH_STATS) >= _FAST_PATH_MAX_FEATURES:
                    return
                bucket = {}
                _FAST_PATH_STATS[feature] = bucket
            if outcome in bucket:
                bucket[outcome] += 1
            elif len(bucket) < _FAST_PATH_MAX_OUTCOMES:
                bucket[outcome] = 1
            else:
                bucket['other'] = bucket.get('other', 0) + 1
    except Exception:
        pass


def fast_path_stats_snapshot():
    """返回所有快路径 hit/fallback 计数的只读深拷贝快照。"""
    with _FAST_PATH_STATS_LOCK:
        return {k: dict(v) for k, v in _FAST_PATH_STATS.items()}


def reset_fast_path_stats():
    """清空快路径内存计数（仅用于测试或诊断重置）。"""
    with _FAST_PATH_STATS_LOCK:
        _FAST_PATH_STATS.clear()


def _env_clamped_decimal(name, default, minimum, maximum):
    raw = os.environ.get(name)
    if raw is None:
        return default
    text = raw.strip()
    if not text or '_' in text:
        return default
    with risk_decimal_context():
        try:
            val = dec(text)
        except (ValueError, TypeError, ArithmeticError):
            return default
        if not val.is_finite():
            return default
        if val < minimum:
            return minimum
        if val > maximum:
            return maximum
        return val


def ioc_pad_share():
    """D1: 超额余量让渡比例，默认 Decimal('0.35')，硬夹 [0, 0.5]。"""
    return _env_clamped_decimal('CROSSEX_IOC_PAD_SHARE', Decimal('0.35'), Decimal('0'), Decimal('0.5'))


def ioc_pad_max_leg_bps():
    """D2: 单腿自适应限价垫上限 (bps)，默认 Decimal('20')，硬夹 [3, 25]。"""
    return _env_clamped_decimal('CROSSEX_IOC_PAD_MAX_LEG_BPS', Decimal('20'), Decimal('3'), Decimal('25'))


def ioc_shrink_max_frac():
    """D3: stage='send' 单次缩量最大降幅，默认 Decimal('0.5')，硬夹 [0, 0.5]。"""
    return _env_clamped_decimal('CROSSEX_IOC_SHRINK_MAX_FRAC', Decimal('0.5'), Decimal('0'), Decimal('0.5'))


def gate_lag_max_skew_ms():
    """主线③ gate_lag 方向可选拦截阈值 (ms)，默认未设（返回 None）；仅 [10, 500] 且 CROSSEX_BOOK_SKEW_DIAG='1' 生效。"""
    if not book_skew_diag_enabled():
        return None
    raw = os.environ.get('CROSSEX_GATE_LAG_MAX_SKEW_MS')
    if raw is None:
        return None
    text = raw.strip()
    if not text or '_' in text:
        return None
    with risk_decimal_context():
        try:
            val = dec(text)
        except (ValueError, TypeError, ArithmeticError):
            return None
        if not val.is_finite() or val < Decimal('10') or val > Decimal('500'):
            return None
        return val


_SHARED_PUBLIC_SSL_ENTRY = None
_SHARED_PUBLIC_SSL_LOCK = threading.Lock()
_ORIG_SSL_CREATE_DEFAULT_CONTEXT = ssl.create_default_context
_ORIG_SSL_CREATE_DEFAULT_HTTPS_CONTEXT = getattr(ssl, '_create_default_https_context', None)


def shared_public_ssl_context():
    """惰性创建全局只读默认 SSLContext（按 CA 环境变量键控，创建后永不修改任何属性，OpenSSL 3.0 多线程只读安全）；若测试覆写 ssl 工厂或加载自定义 CA 失败则返 None 透传标准默认行为。"""
    if (ssl.create_default_context is not _ORIG_SSL_CREATE_DEFAULT_CONTEXT
            or getattr(ssl, '_create_default_https_context', None) is not _ORIG_SSL_CREATE_DEFAULT_HTTPS_CONTEXT):
        return None
    ca_key = (os.environ.get('SSL_CERT_FILE'), os.environ.get('SSL_CERT_DIR'))
    global _SHARED_PUBLIC_SSL_ENTRY
    entry = _SHARED_PUBLIC_SSL_ENTRY
    if entry is not None and entry[0] == ca_key:
        return entry[1]
    with _SHARED_PUBLIC_SSL_LOCK:
        entry = _SHARED_PUBLIC_SSL_ENTRY
        if entry is not None and entry[0] == ca_key:
            return entry[1]
        try:
            ctx = _ORIG_SSL_CREATE_DEFAULT_CONTEXT()
        except Exception:
            return None
        _SHARED_PUBLIC_SSL_ENTRY = (ca_key, ctx)
        return ctx


class _MissingSentinel:
    """不可被 copy/deepcopy 复制成新实例的缺键哨兵，用于在 Store 与 FakeDatabase 上精确区分键不存在与 JSON null/false/[]。"""
    __slots__ = ()

    def __copy__(self):
        return self

    def __deepcopy__(self, memo):
        return self


MISSING = _MissingSentinel()
NONTERMINAL = frozenset(('SENT', 'ACK', 'UNKNOWN'))


def _readonly(*args, **kwargs):
    raise TypeError('read-only cached value')


class FrozenDict(dict):
    __slots__ = ()
    __setitem__ = __delitem__ = pop = popitem = clear = update = setdefault = __ior__ = _readonly

    def __copy__(self):
        return dict(self)

    def __deepcopy__(self, memo):
        return {k: copy.deepcopy(v, memo) for k, v in self.items()}


class PlannerBaselineRow(FrozenDict):
    """阶段 3C P0-6 不可变基线规划行（FrozenDict 子类，100% 兼容 dict 并预解析有限浮点）。"""
    __slots__ = ('_ready_is_bool', '_ready', '_blocked_is_false', '_base_f', '_mad_f', '_mad_raw_ok')

    def __init__(self, ready, blocked, baseline_bps, mad_bps):
        super().__init__({
            'ready': ready,
            'blocked': blocked,
            'baseline_bps': baseline_bps,
            'mad_bps': mad_bps,
        })
        self._ready_is_bool = type(ready) is bool
        self._ready = ready if self._ready_is_bool else False
        self._blocked_is_false = (blocked is False)
        mad_f = coerce_nonneg_float(mad_bps)
        self._mad_raw_ok = (mad_bps is None or mad_f is not None)
        self._mad_f = mad_f
        self._base_f = coerce_finite_float(baseline_bps) if self._ready else None


class FrozenList(list):
    __slots__ = ()
    __setitem__ = __delitem__ = append = extend = insert = pop = remove = clear = _readonly
    reverse = sort = __iadd__ = __imul__ = _readonly

    def __copy__(self):
        return list(self)

    def __deepcopy__(self, memo):
        return [copy.deepcopy(v, memo) for v in self]


_FROZEN_SCALARS = (type(None), bool, int, float, str, bytes, Decimal)


def _freeze(value):
    kind = type(value)
    if kind in _FROZEN_SCALARS:
        return value
    if kind in (dict, FrozenDict):
        if any(type(k) not in _FROZEN_SCALARS for k in value):
            raise TypeError
        return FrozenDict((k, _freeze(v)) for k, v in value.items())
    if kind in (list, FrozenList):
        return FrozenList(_freeze(v) for v in value)
    if kind is tuple:
        return tuple(_freeze(v) for v in value)
    if kind is frozenset:
        return frozenset(_freeze(v) for v in value)
    raise TypeError


def freeze_json_strict(value):
    try:
        return _freeze(value)
    except (TypeError, RecursionError):
        return None


def _json_type(value):
    kind = type(value)
    if kind is FrozenDict:
        return dict
    if kind is FrozenList:
        return list
    return kind


def decimal_context_key():
    """Return a hashable snapshot of the active Decimal context for derived-value caches."""
    ctx = getcontext()
    return (
        ctx.prec, ctx.rounding, ctx.Emin, ctx.Emax, ctx.capitals,
        ctx.clamp, tuple(k for k, v in ctx.traps.items() if v),
    )


@contextmanager
def risk_decimal_context(*, rounding=ROUND_CEILING):
    """固定高安全精度（>=50位）与保守舍入方向，防止调用方低 prec 上下文绕过硬风控上限。"""
    with localcontext() as ctx:
        ctx.prec = max(ctx.prec, 50)
        ctx.rounding = rounding
        ctx.Emax = MAX_EMAX
        ctx.Emin = MIN_EMIN
        ctx.clamp = 0
        yield ctx


def method_unhooked(obj, name, orig):
    """True only when neither class/subclass nor instance overrides/monkeypatches `name`."""
    return getattr(type(obj), name, None) is orig and name not in vars(obj)


def strict_object(items):
    """JSON object_pairs_hook: reject duplicate keys to prevent first/last-key ambiguity."""
    value = {}
    for key, item in items:
        if key in value:
            raise ValueError('duplicate_json_key')
        value[key] = item
    return value


def strict_json_loads(raw):
    """Strict JSON decoder: requires str input, rejects duplicate keys, and preserves subnormal/lossy floats."""
    if not isinstance(raw, str):
        raise TypeError('non_str_json')
    return json.loads(raw, parse_float=safe_json_float, object_pairs_hook=strict_object)


def safe_json_float(text):
    """保留会因 float64 转换下溢为零或丢失十进制精度的 JSON 浮点（如 1e-400）为原文字符串，常规时间戳仍返回 float。"""
    val = float(text)
    if str(val) == text:
        return val
    if not math.isfinite(val):
        return text
    if dec(str(val)) != dec(text):
        return text
    return val


def safe_json_loads(raw):
    """保留非零极小浮点与精度（防止 1e-400 下溢为零）的安全 JSON 解码器。"""
    return json.loads(raw, parse_float=safe_json_float)


def validate_pair_books_sides(raw_books, *, require_both_sides=True):
    """校验双腿盘口（支持 dict 或 Book 对象，要求非空活跃档位、正有限价、正有限量、买降卖升单调有序；双边模式额外要求两腿双边非空且不倒挂）；非法统一抛 ValueError('invalid_book')。"""
    if not isinstance(raw_books, (list, tuple)) or len(raw_books) != 2:
        raise ValueError('invalid_book')
    parsed = []
    with risk_decimal_context(rounding=ROUND_CEILING):
        for leg_idx, bk in enumerate(raw_books):
            is_dict = isinstance(bk, dict)
            if not is_dict and not (hasattr(bk, 'bids') and hasattr(bk, 'asks')):
                raise ValueError('invalid_book')
            required_side = 'asks' if leg_idx == 0 else 'bids'
            sides = {}
            for side_key in ('bids', 'asks'):
                levels = bk.get(side_key) if is_dict else getattr(bk, side_key, None)
                if not isinstance(levels, (list, tuple)):
                    raise ValueError('invalid_book')
                if not levels:
                    if require_both_sides or side_key == required_side:
                        raise ValueError('invalid_book')
                    sides[side_key] = []
                    continue
                pos_levels = []
                prev_p = None
                for lvl in levels:
                    if (not isinstance(lvl, (list, tuple)) or len(lvl) < 2
                            or isinstance(lvl[0], bool) or isinstance(lvl[1], bool)):
                        raise ValueError('invalid_book')
                    try:
                        lp, lq = dec(lvl[0]), dec(lvl[1])
                    except (TypeError, ValueError, ArithmeticError):
                        raise ValueError('invalid_book') from None
                    if not (lp.is_finite() and lq.is_finite()) or lp <= 0 or lq <= 0:
                        raise ValueError('invalid_book')
                    if prev_p is not None:
                        if side_key == 'bids' and lp > prev_p:
                            raise ValueError('invalid_book')
                        if side_key == 'asks' and lp < prev_p:
                            raise ValueError('invalid_book')
                    prev_p = lp
                    pos_levels.append((lp, lq))
                sides[side_key] = pos_levels
            if require_both_sides and sides['bids'][0][0] > sides['asks'][0][0]:
                raise ValueError('invalid_book')
            parsed.append(sides)
    return parsed


def check_funding_blacklist_row(row):
    """在高安全精度下校验单腿资金费率与 max_abs_24h（要求非空、非 bool、有限、max_abs_24h>=0 且 max(|rate|, max_abs_24h)<=0.005）。"""
    if not isinstance(row, dict):
        raise ValueError('funding_blacklist')
    raw_rate = row.get('rate')
    raw_m24 = row.get('max_abs_24h')
    if (raw_rate is None or isinstance(raw_rate, bool)
            or raw_m24 is None or isinstance(raw_m24, bool)):
        raise ValueError('funding_blacklist')
    with risk_decimal_context(rounding=ROUND_CEILING):
        try:
            r = abs(dec(raw_rate))
            m24 = dec(raw_m24)
        except (TypeError, ValueError, ArithmeticError):
            raise ValueError('funding_blacklist') from None
        if not (r.is_finite() and m24.is_finite()) or m24 < 0 or max(r, m24) > dec('.005'):
            raise ValueError('funding_blacklist')


def finite_dec(value, *, label='invalid_number') -> Decimal:
    """Parse finite Decimal, rejecting None, bool, NaN, and Infinity."""
    if value is None or isinstance(value, bool):
        raise ValueError(label)
    try:
        d = dec(value)
    except Exception:
        raise ValueError(label) from None
    if not d.is_finite():
        raise ValueError(label)
    return d


def strict_nonneg_float(value):
    """Parse finite non-negative float from strict int/float only (rejects bool and str)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        val = float(value)
    except OverflowError:
        return None
    return val if math.isfinite(val) and val >= 0.0 else None


def strict_pos_float(value):
    """Parse finite strictly positive float from strict int/float only (rejects bool and str)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        val = float(value)
    except OverflowError:
        return None
    return val if math.isfinite(val) and val > 0.0 else None


def coerce_finite_float(value):
    """Coerce int/float/numeric-str to finite float (rejects bool/None/NaN/Inf)."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        val = float(value)
        return val if math.isfinite(val) else None
    except (TypeError, ValueError, OverflowError):
        return None


def coerce_nonneg_float(value):
    val = coerce_finite_float(value)
    return val if val is not None and val >= 0.0 else None


def strict_json_eq(a, b):
    """严格区分类型与值的递归相等判断（阻断 Python 中 True==1 / False==0 绕过身份校验）。"""
    if _json_type(a) is not _json_type(b):
        return False
    if isinstance(a, dict):
        return len(a) == len(b) and all(k in b and strict_json_eq(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(strict_json_eq(x, y) for x, y in zip(a, b))
    return a == b


def has_fill_evidence(order):
    """检查订单是否携带任意成交证据（分笔明细、成交 ID、历史成交观测、均价、成交时间或非零手续费）。"""
    for list_key in ('fills_detail', 'trade_ids', 'prior_fill_observations'):
        val = order.get(list_key)
        if val is not None and val != []:
            return True
    for scalar_key in ('vwap', 'average_price', 'fill_ms', 'fill_observed_at'):
        if order.get(scalar_key) is not None:
            return True
    raw_fee = order.get('fee')
    if raw_fee is not None:
        if isinstance(raw_fee, bool):
            return True
        try:
            d_fee = dec(raw_fee)
            if not d_fee.is_finite() or d_fee != 0:
                return True
        except (TypeError, ValueError, ArithmeticError):
            return True
    return False



def coerce_pos_float(value, default=0.0):
    val = coerce_finite_float(value)
    return val if val is not None and val > 0.0 else default
