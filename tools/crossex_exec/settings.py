"""Versioned opening settings. Changes and their audit commit together."""
import copy
import hashlib
import json
import math
import os
import time
from weakref import WeakKeyDictionary

from tools.fill_sim.core import dec
from ._parse import fast_clean_txn_probes_enabled, method_unhooked, record_fast_path


def rule(default, minimum, maximum=None, integer=False):
    return dict(default=default, min=minimum, max=maximum, integer=integer)


SCHEMA = {
    'min_quote_volume_usd': rule(1000000, 100000),
    'aster_min_quote_volume_usd': rule(1000000, 100000),
    'min_venues_with_volume': rule(2, 2, integer=True),
    'sampling_min_quote_volume_usd': rule(200000, 0),
    'order_usd_max': rule(50, 5, 150),
    'maker_enabled': rule(0, 0, 1, integer=True),
    'maker_order_usd_max': rule(15, 5, 150),
    'maker_ttl_seconds': rule(8, 2, 20),
    'maker_hedge_buffer_bps': rule(3, 1, 15),
    'maker_min_hedge_depth_mult': rule(3, 2, 10),
    'depth_fraction': rule(.20, .01, .50),
    'oi_fraction': rule(.0005, .00001, .005),
    'max_total_open_usd': rule(600, 0, 600),
    'max_open_pairs': rule(3, 0, 3, integer=True),
    'max_equity_drop_usd': rule(150, 10, 150),
    'daily_loss_stop_usd': rule(20, 1, 20),
    'total_loss_stop_usd': rule(100, 1, 100),
    'min_excess_bps': rule(15, 8),
    'min_target_net_bps': rule(5, 0),
    'fx_drift_buffer_bps': rule(2.5, 0, 20),
    'convergence_fraction': rule(0.5, 0.5, 0.9),
    'funding_stress_seconds': rule(-1, -1, 3600, integer=True),
    'watch_window_seconds': rule(0, 0, 30),
    'watch_max_gap_bps': rule(10, 0, 500),
    'max_book_skew_ms': rule(500, 0, 500),
    'max_book_age_seconds': rule(1, 0, 1),
    'max_funding_diff_bps_h': rule(2, 0, 10),
    'max_funding_rate_8h': rule(.002, 0, .005),
    'max_baseline_bps': rule(50, 0, 50),
    'max_baseline_mad_bps': rule(50, 0, 50),
    'max_normal_deviation_bps': rule(10, 0, 10),
    'max_reference_age_seconds': rule(90, 0, 90),
    'min_outlier_share': rule(.7, .7, 1),
    'min_venues': rule(3, 3, 6, integer=True),
    # 二期分层开关（默认全部关闭 0；关闭新开开关绝不影响行情监控、账务与既有仓位平仓/减仓）
    'hl_data_enabled': rule(0, 0, 1, integer=True),
    'lighter_data_enabled': rule(0, 0, 1, integer=True),
    'usdc_live_enabled': rule(0, 0, 1, integer=True),
    'usdc_maker_enabled': rule(0, 0, 1, integer=True),
    'lighter_live_enabled': rule(0, 0, 1, integer=True),
}

RISK_NAMES = ('max_equity_drop_usd', 'daily_loss_stop_usd', 'total_loss_stop_usd')
ENTRY_MODES = frozenset(('maker_taker', 'taker_taker'))

DEPLOYMENT_CEILING_ENV = {
    'order_usd_max': 'CROSSEX_DEPLOY_MAX_ORDER_USD',
    'maker_order_usd_max': 'CROSSEX_DEPLOY_MAX_MAKER_ORDER_USD',
    'max_total_open_usd': 'CROSSEX_DEPLOY_MAX_TOTAL_OPEN_USD',
    'max_open_pairs': 'CROSSEX_DEPLOY_MAX_OPEN_PAIRS',
    'daily_loss_stop_usd': 'CROSSEX_DEPLOY_MAX_DAILY_LOSS_STOP_USD',
    'total_loss_stop_usd': 'CROSSEX_DEPLOY_MAX_TOTAL_LOSS_STOP_USD',
}


def deployment_ceilings(config=None) -> dict[str, int | float]:
    config = os.environ if config is None else config
    ceilings = {}
    for name, key in DEPLOYMENT_CEILING_ENV.items():
        raw = config.get(key, '')
        if raw == '':
            continue
        bounds = SCHEMA[name]
        try:
            if isinstance(raw, bool) or (isinstance(raw, str) and '_' in raw):
                raise ValueError
            value = dec(raw)
            if not bounds['min'] <= value <= bounds['max']:
                raise ValueError
            if bounds['integer'] and value != int(value):
                raise ValueError
        except (ValueError, TypeError, ArithmeticError):
            raise ValueError('deployment_cap_config_invalid') from None
        if name == 'max_total_open_usd' and 'CROSSEX_MAX_TOTAL_USD' in config:
            # The legacy limit has its own validation in HardLimits.
            try:
                legacy = dec(config['CROSSEX_MAX_TOTAL_USD'])
            except (ValueError, TypeError, ArithmeticError):
                legacy = 0
            if legacy > 0:
                value = min(value, legacy)
        if bounds['integer']:
            ceilings[name] = int(value)
        else:
            # Never round a high-precision deployment limit upward.
            number = float(value)
            ceilings[name] = math.nextafter(number, 0) if dec(number) > value else number
    return ceilings


def _manual_env(config, name, default):
    value = (os.environ if config is None else config).get('CROSSEX_MANUAL_' + name, default)
    return default if value is None or str(value).strip() == '' else value


def manual_open_enabled(config=None):
    return _manual_env(config, 'OPEN_ENABLED', '0') == '1'


def manual_open_mode(config=None, store=None):
    if not manual_open_enabled(config):
        return 'off'
    modes = ('off', 'shadow', 'live')
    env = _manual_env(config, 'OPEN_MODE', 'off')
    local = store.meta('manual_open_mode') if store is not None else None
    if local is None:
        local = env
    if env not in modes or local not in modes:
        return 'off'
    return modes[min(modes.index(env), modes.index(local))]


def manual_max_open_pairs(config=None, effective_max_pairs=3):
    count = int(_manual_env(config, 'MAX_OPEN_PAIRS', '1'))
    return max(0, min(3, int(effective_max_pairs), count))


def manual_min_net_spread_floor_bps(config=None):
    return max(dec(0), dec(_manual_env(config, 'MIN_NET_SPREAD_FLOOR_BPS', '0')))


def manual_quote_ttl_seconds(config=None):
    return max(3, min(15, int(_manual_env(config, 'QUOTE_TTL_SECONDS', '8'))))


def effective_caps(values, config=None, limits=None):
    config = os.environ if config is None else config
    ceilings = deployment_ceilings(config)

    def cap(name, hard):
        value = dec(values.get(name, SCHEMA[name]['default']))
        deploy = dec(config[DEPLOYMENT_CEILING_ENV[name]]) if name in ceilings else dec(hard)
        return min(dec(hard), value, deploy, dec(getattr(limits, 'deploy_ceilings', {}).get(name, hard)))

    pairs = int(cap('max_open_pairs', 3))
    return dict(effective_leg_cap_usd=min(cap('order_usd_max', 150),
                                        dec(getattr(limits, 'leg', config.get('CROSSEX_MAX_LEG_USD', 150)))),
                effective_total_cap_usd=min(cap('max_total_open_usd', 600),
                                            dec(getattr(limits, 'total', config.get('CROSSEX_MAX_TOTAL_USD', 600)))),
                effective_max_pairs=pairs, manual_max_open_pairs=manual_max_open_pairs(config, pairs))


def deployment_ceiling_breaches(values, ceilings) -> dict[str, dict]:
    breaches = {}
    for name, ceiling in ceilings.items():
        if name not in values:
            continue
        value = values[name]
        try:
            validate({name: value})
        except ValueError:
            pass
        else:
            if value <= ceiling:
                continue
        breaches[name] = dict(value=value, ceiling=ceiling)
    return breaches


def checked_volume_floor(raw):
    """校验单腿成交额门槛必须为非负有限数值，拒绝 bool/负值/NaN/非数字防绕过风控。"""
    if isinstance(raw, bool):
        raise ValueError('volume_floor_invalid')
    try:
        floor = dec(raw)
    except Exception:
        raise ValueError('volume_floor_invalid') from None
    if not floor.is_finite() or floor < 0:
        raise ValueError('volume_floor_invalid')
    return floor


def volume_floor(exchange, values):
    """按交易所返回单腿 24h 成交额下限（仅 Aster 使用独立门槛，绝不外溢到 CEX）。"""
    raw = (values['aster_min_quote_volume_usd']
           if exchange == 'aster' and 'aster_min_quote_volume_usd' in values
           else values['min_quote_volume_usd'])
    return checked_volume_floor(raw)


def aster_volume_bucket(turnover_usd):
    """将 Aster 单腿 24h 成交额归入灰度分桶：100k-150k / 150k-500k / >=500k；无效输入返回 None 绝不抛错。"""
    if isinstance(turnover_usd, bool):
        return None
    try:
        amount = dec(turnover_usd)
    except Exception:
        return None
    if not amount.is_finite() or amount < 0:
        return None
    if amount < dec(100000):
        return '<100k'
    if amount < dec(150000):
        return '100k-150k'
    if amount < dec(500000):
        return '150k-500k'
    return '>=500k'


def check_dex_open_switches(instruments, values, *, maker_open=False):
    """仅门禁二期 USDC / DEX 新开方向；纯 USDT 零影响，且绝不应用于平仓或风控减仓。"""
    has_usdc_or_dex = any(
        i.spec.quote != 'USDT' or i.market.exchange in ('hyperliquid', 'lighter')
        for i in instruments
    )
    if not has_usdc_or_dex:
        return
    if values.get('usdc_live_enabled', 0) != 1:
        raise ValueError('usdc_live_disabled')
    if any(i.market.exchange == 'lighter' for i in instruments) and values.get('lighter_live_enabled', 0) != 1:
        raise ValueError('lighter_live_disabled')
    if maker_open and values.get('usdc_maker_enabled', 0) != 1:
        raise ValueError('usdc_maker_disabled')


_RISK_SETTINGS_CACHE = WeakKeyDictionary()


def risk_settings(store):
    """Global account stops use the strictest OPEN position's frozen version.

    Old positions without a snapshot retain the original defaults. With no open
    positions, current settings apply. Changing a setting cannot rewrite an
    existing position's stop policy; immutable code/env ceilings still apply.
    """
    if fast_clean_txn_probes_enabled():
        from . import storage as storage_mod
        if (isinstance(store, storage_mod.Store)
                and Settings.read is _ORIG_SETTINGS_READ
                and method_unhooked(store, 'pairs', storage_mod._ORIG_STORE_PAIRS)
                and method_unhooked(store, 'iter_pairs', storage_mod._ORIG_STORE_ITER_PAIRS)
                and method_unhooked(store, 'active_pairs_ro', storage_mod._ORIG_STORE_ACTIVE_PAIRS_RO)
                and method_unhooked(store, 'pairs_version_fast', storage_mod._ORIG_STORE_PAIRS_VERSION_FAST)
                and method_unhooked(store, 'meta_revisions_probe', storage_mod._ORIG_STORE_META_REVISIONS_PROBE)
                and method_unhooked(store, 'meta', storage_mod._ORIG_STORE_META)
                and method_unhooked(store, 'set_meta', storage_mod._ORIG_STORE_SET_META)
                and method_unhooked(store, 'meta_with_revision', storage_mod._ORIG_STORE_META_WITH_REVISION)
                and method_unhooked(store, 'cached_meta', storage_mod._ORIG_STORE_CACHED_META)
                and method_unhooked(store, 'meta_readonly', storage_mod._ORIG_STORE_META_READONLY)
                and method_unhooked(store, '_read_meta_revision', storage_mod._ORIG_STORE_READ_META_REVISION)
                and method_unhooked(store, '_pages', storage_mod._ORIG_STORE_PAGES)):
            with store.lock:
                store_db = getattr(store, 'db', None)
                pver = store.pairs_version_fast()
                mver = store.meta_revisions_probe(('runtime_config',))
                cache_key = (pver, mver) if (pver is not None and mver is not None) else None
                if cache_key is not None:
                    try:
                        cached = _RISK_SETTINGS_CACHE.get(store)
                    except TypeError:
                        cached = None
                    if cached is not None and cached[0] == cache_key and cached[1] is store_db:
                        record_fast_path('fast_clean_txn_probes', 'risk_settings_hit')
                        return dict(cached[2])
                positions = store.active_pairs_ro()
                versions = [p.get('config_at_open', {}).get('values', {}) for p in positions]
                fallback = False
                if not versions:
                    cfg = Settings(store, config={}).read()
                    fallback = bool(cfg.get('fallback'))
                    versions = [cfg['values']]
                res = {k: min(v.get(k, SCHEMA[k]['default']) for v in versions) for k in RISK_NAMES}
                # P1-6: fallback=True 绝不写入缓存，确保损坏 runtime_config 持续触发 CONFIG_DEFAULTS_ALERT。
                if (not fallback
                        and cache_key is not None
                        and store_db is not None
                        and (not store_db.in_transaction or store._in_clean_read_snapshot())):
                    try:
                        if (store.pairs_version_fast() == pver
                                and store.meta_revisions_probe(('runtime_config',)) == mver):
                            prev = _RISK_SETTINGS_CACHE.get(store)
                            should_store = True
                            if prev is not None and prev[1] is store_db:
                                prev_pver, prev_mver = prev[0]
                                if pver[1] < prev_pver[1] or mver[0] < prev_mver[0]:
                                    should_store = False
                                elif prev_pver[1:] == pver[1:] and pver[0] < prev_pver[0]:
                                    should_store = False
                                elif (prev_mver[0] == mver[0] and prev_mver[1] == mver[1]
                                      and mver[2][0][0] < prev_mver[2][0][0]):
                                    should_store = False
                            if should_store:
                                _RISK_SETTINGS_CACHE[store] = (cache_key, store_db, dict(res))
                    except TypeError:
                        pass
                return res
    positions = store.pairs(active=True)
    versions = [p.get('config_at_open', {}).get('values', {}) for p in positions]
    if not versions:
        versions = [Settings(store, config={}).read()['values']]
    return {k:min(v.get(k,SCHEMA[k]['default']) for v in versions) for k in RISK_NAMES}


def validate(changes):
    if not isinstance(changes, dict) or not changes or set(changes)-set(SCHEMA):
        raise ValueError('invalid_config')
    for name, value in changes.items():
        bounds = SCHEMA[name]
        try:
            finite=type(value) in (int,float) and math.isfinite(value)
        except OverflowError:
            finite=False
        if (not finite
                or (bounds['integer'] and type(value) is not int)
                or (bounds['min'] is not None and value < bounds['min'])
                or (bounds['max'] is not None and value > bounds['max'])):
            raise ValueError('invalid_config')
    return dict(changes)


_DEFAULTS = {k: r['default'] for k, r in SCHEMA.items()}


class Settings:
    _cache = WeakKeyDictionary()

    def __init__(self, store, clock=time.time, config=None):
        self.store, self.clock = store, clock
        self.ceilings = deployment_ceilings(config)
        self._last_fallback_alert = None

    def ceiling_breaches(self, values=None) -> dict[str, dict]:
        if values is None:
            values = self.read()['values']
        return deployment_ceiling_breaches(values, self.ceilings)

    def read(self):
        try:
            rev = None
            if hasattr(self.store, 'meta_with_revision'):
                rev, record = self.store.meta_with_revision('runtime_config')
                if rev is not None:
                    try:
                        cached = self._cache.get(self.store)
                    except TypeError:
                        cached = None
                    if cached is not None and cached[0] == rev:
                        ver, vals = cached[1]
                        return dict(version=ver, values=dict(vals), fallback=False)
            else:
                record = self.store.meta('runtime_config')
            if record is None:
                if rev is not None:
                    try:
                        self._cache[self.store] = (rev, (0, _DEFAULTS))
                    except TypeError:
                        pass
                return dict(version=0, values=dict(_DEFAULTS), fallback=False)
            if (type(record['version']) is not int or record['version'] < 1
                    or set(record['values'])-set(SCHEMA)):
                raise ValueError('invalid_config_record')
            values = _DEFAULTS | validate(record['values'])
            if rev is not None:
                try:
                    self._cache[self.store] = (rev, (record['version'], values))
                except TypeError:
                    pass
            return dict(version=record['version'], values=dict(values), fallback=False)
        except Exception:
            # This is an operational alert, not a removable trading stop lock.
            try:
                emit_ev = getattr(self.store, 'defer_event', self.store.event)
                now = self.clock()
                if (not self.ceilings or self._last_fallback_alert is None
                        or not 0 <= now - self._last_fallback_alert < 60):
                    emit_ev('CONFIG_DEFAULTS_ALERT', dict(reason='config_unreadable', at=now))
                    self._last_fallback_alert = now
            except Exception:
                pass
            return dict(version=0, values=dict(_DEFAULTS), fallback=True)

    def describe(self):
        result = dict(self.read(), schema=copy.deepcopy(SCHEMA))
        if self.ceilings:
            result['deployment_ceilings'] = dict(self.ceilings)
        return result

    def update(self, changes, *, source):
        changes = validate(changes)
        if self.ceiling_breaches(changes):
            raise ValueError('deployment_cap_exceeded')
        if source != 'admin_api':
            raise ValueError('invalid_config_source')
        with self.store.transaction():
            old = self.read()
            if old['fallback']:
                raise ValueError('config_unreadable')
            new = dict(version=old['version']+1, values=old['values'] | changes, fallback=False)
            if self.ceiling_breaches(new['values']):
                raise ValueError('deployment_cap_exceeded')
            self.store.set_meta('runtime_config', new)
            self.store.event('CONFIG_CHANGED', dict(version=new['version'], at=self.clock(), source=source,
                            old={k: old['values'][k] for k in changes}, new=changes))
        return new

    def audit(self):
        return [json.loads(e['value']) for e in self.store.events() if e['kind'] in ('CONFIG_CHANGED', 'CONFIG_CONFLICT')]


_ORIG_SETTINGS_READ = Settings.read


_W7_KEYS = frozenset('CROSSEX_W7_' + key for key in (
    'SENTINEL_MODE', 'ADOPT_MODE', 'EMERGENCY_SLOTS', 'CAPACITY_TOTAL',
    'TRIGGER_RPM', 'MEM_SOFT_MB', 'MEM_HARD_MB', 'CONFIG_VERSION'))


def read_w7_env_snapshot(env_file) -> tuple[dict[str, str], str]:
    """Bind the allowlisted values to the exact file publication we read."""
    def identity(st):
        return st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns

    try:
        with open(env_file, 'rb') as stream:
            stamp = identity(os.fstat(stream.fileno()))
            path_stamp = identity(os.stat(env_file))
            data = stream.read()
            if (stamp != identity(os.fstat(stream.fileno())) or path_stamp != identity(os.stat(env_file))
                    or stamp[:2] != path_stamp[:2]):
                return {}, 'error'
        overrides = _parse_w7_overrides(data)
    except FileNotFoundError:
        return {}, 'missing'
    except (OSError, ValueError, TypeError):
        return {}, 'error'
    fingerprint = (hashlib.sha256(data).hexdigest(), stamp, path_stamp, overrides.get('CROSSEX_W7_CONFIG_VERSION'))
    env_rev_token = hashlib.sha256(json.dumps(fingerprint).encode('ascii')).hexdigest()
    return overrides, env_rev_token


def read_w7_env_overrides(env_file) -> dict[str, str]:
    with open(env_file, 'rb') as stream:
        return _parse_w7_overrides(stream.read())


def _parse_w7_overrides(data):
    overrides = {}
    for raw in data.splitlines():
        line = raw.strip()
        if not line.startswith(b'CROSSEX_W7_'):
            continue
        key, sep, value = line.partition(b'=')
        key = key.strip().decode('ascii')
        if key in _W7_KEYS:
            if not sep or key in overrides:
                raise ValueError('invalid_w7_settings')
            overrides[key] = value.strip().decode('ascii')
    return overrides


_W7_MODES = frozenset(('off', 'shadow', 'live'))

def _parse_w7_mode(env, key, errors):
    raw = env.get(key)
    if raw is None:
        return 'off'
    if isinstance(raw, bool) or not isinstance(raw, str):
        errors.append(f'{key}:type')
        return 'off'
    tok = raw.strip().lower()
    if not tok:
        return 'off'
    if tok not in _W7_MODES:
        errors.append(f'{key}:invalid')
        return 'off'
    return tok


def _parse_w7_int(env, key, default, lo, hi, errors):
    raw = env.get(key)
    if raw is None:
        return default, False
    if isinstance(raw, bool) or not isinstance(raw, str):
        errors.append(f'{key}:type')
        return default, False
    tok = raw.strip()
    if not tok:
        return default, False
    if not tok.isascii() or not tok.isdecimal() or len(tok) > 10:
        errors.append(f'{key}:invalid')
        return default, False
    val = int(tok)
    if not (lo <= val <= hi):
        errors.append(f'{key}:range')
        return default, False
    return val, True


def wave7_settings(config=None) -> dict:
    """解析 Wave 7 全部独立灰度与资源护栏开关；任意非法值 fail-closed 退回全 off。"""
    env = os.environ if config is None else config
    errors = []
    sentinel_mode = _parse_w7_mode(env, 'CROSSEX_W7_SENTINEL_MODE', errors)
    adopt_mode = _parse_w7_mode(env, 'CROSSEX_W7_ADOPT_MODE', errors)
    emergency_slots, _ = _parse_w7_int(env, 'CROSSEX_W7_EMERGENCY_SLOTS', 0, 0, 24, errors)
    w7_active = (sentinel_mode != 'off') or (adopt_mode != 'off') or (emergency_slots > 0)
    default_cap = 184 if w7_active else 192
    capacity_total, _ = _parse_w7_int(env, 'CROSSEX_W7_CAPACITY_TOTAL', default_cap, 64, 192, errors)
    trigger_rpm, _ = _parse_w7_int(env, 'CROSSEX_W7_TRIGGER_RPM', 60, 1, 120, errors)
    mem_soft_mb, _ = _parse_w7_int(env, 'CROSSEX_W7_MEM_SOFT_MB', 797, 128, 16384, errors)
    mem_hard_mb, _ = _parse_w7_int(env, 'CROSSEX_W7_MEM_HARD_MB', 801, 128, 16384, errors)
    if mem_soft_mb >= mem_hard_mb:
        errors.append('CROSSEX_W7_MEM_MB:order')
    if emergency_slots > capacity_total // 2:
        errors.append('CROSSEX_W7_EMERGENCY_SLOTS:exceeds_half_capacity')
    if errors:
        return dict(
            sentinel_mode='off',
            adopt_mode='off',
            emergency_slots=0,
            capacity_total=192,
            trigger_rpm=60,
            mem_soft_mb=797,
            mem_hard_mb=801,
            valid=False,
            errors=tuple(errors),
        )
    return dict(
        sentinel_mode=sentinel_mode,
        adopt_mode=adopt_mode,
        emergency_slots=emergency_slots,
        capacity_total=capacity_total,
        trigger_rpm=trigger_rpm,
        mem_soft_mb=mem_soft_mb,
        mem_hard_mb=mem_hard_mb,
        valid=True,
        errors=(),
    )


_MD_SIDECAR_MODES = frozenset(('off', 'shadow', 'sentinel', 'full'))
_MD_WS_ALL_VENUES = frozenset((
    'binance', 'bybit', 'okx', 'gate', 'bitget', 'aster', 'hyperliquid', 'lighter',
))
DEFAULT_MD_SOCKET = '/run/crossex-md/md.sock'


def _parse_md_venue_list(env, key, errors) -> frozenset[str]:
    raw = env.get(key)
    if raw is None:
        return frozenset()
    if isinstance(raw, bool) or not isinstance(raw, str):
        errors.append(f'{key}:type')
        return frozenset()
    tok = raw.strip().lower()
    if not tok or tok == 'none':
        return frozenset()
    if tok == 'all':
        return _MD_WS_ALL_VENUES
    venues = set()
    for part in tok.split(','):
        name = part.strip()
        if not name or name not in _MD_WS_ALL_VENUES:
            errors.append(f'{key}:invalid_venue')
            return frozenset()
        venues.add(name)
    return frozenset(venues)


def md_sidecar_settings(config=None) -> dict:
    """解析阶段 2 Rust crossex-md Sidecar 正交开关（D4）；任意非法或互斥冲突一律 fail-closed 退回 off。"""
    env = os.environ if config is None else config
    errors = []
    raw_mode = env.get('CROSSEX_MD_SIDECAR_MODE')
    if raw_mode is None:
        mode = 'off'
    elif isinstance(raw_mode, bool) or not isinstance(raw_mode, str):
        errors.append('CROSSEX_MD_SIDECAR_MODE:type')
        mode = 'off'
    else:
        tok = raw_mode.strip().lower()
        if not tok:
            mode = 'off'
        elif tok not in _MD_SIDECAR_MODES:
            errors.append('CROSSEX_MD_SIDECAR_MODE:invalid')
            mode = 'off'
        else:
            mode = tok

    ws_venues = _parse_md_venue_list(env, 'CROSSEX_MD_WS_VENUES', errors)
    ws_shadow_venues = _parse_md_venue_list(env, 'CROSSEX_MD_WS_SHADOW_VENUES', errors)

    raw_tee = env.get('CROSSEX_MD_SENTINEL_TEE')
    if raw_tee is None:
        sentinel_tee = True
    elif isinstance(raw_tee, bool) or not isinstance(raw_tee, str):
        errors.append('CROSSEX_MD_SENTINEL_TEE:type')
        sentinel_tee = True
    else:
        tok = raw_tee.strip()
        if not tok or tok == '1':
            sentinel_tee = True
        elif tok == '0':
            sentinel_tee = False
        else:
            errors.append('CROSSEX_MD_SENTINEL_TEE:invalid')
            sentinel_tee = True

    raw_sock = env.get('CROSSEX_MD_SOCKET')
    if raw_sock is None:
        socket_path = DEFAULT_MD_SOCKET
    elif isinstance(raw_sock, bool) or not isinstance(raw_sock, str):
        errors.append('CROSSEX_MD_SOCKET:type')
        socket_path = DEFAULT_MD_SOCKET
    else:
        tok = raw_sock.strip()
        socket_path = tok if tok else DEFAULT_MD_SOCKET

    # 仅在非 off 模式下检查 WS_VENUES 与 WS_SHADOW_VENUES 互斥，保证 .env 单改 MODE=off 可无阻冷回退。
    effective_ws = ws_venues if mode == 'full' else frozenset()
    effective_shadow_ws = ws_shadow_venues if mode in ('shadow', 'sentinel', 'full') else frozenset()
    if effective_ws & effective_shadow_ws:
        errors.append('CROSSEX_MD_WS_VENUES:overlap_shadow')

    if errors:
        return dict(
            mode='off',
            ws_venues=frozenset(),
            ws_shadow_venues=frozenset(),
            sentinel_tee=False,
            socket_path=DEFAULT_MD_SOCKET,
            valid=False,
            errors=tuple(errors),
        )
    return dict(
        mode=mode,
        ws_venues=effective_ws,
        ws_shadow_venues=effective_shadow_ws,
        sentinel_tee=(sentinel_tee if mode == 'shadow' else False),
        socket_path=socket_path,
        valid=True,
        errors=(),
    )
