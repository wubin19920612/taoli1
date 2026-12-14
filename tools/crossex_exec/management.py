"""Bounded read projections and separately authenticated local administration."""
import json
import sys
import os
from pathlib import Path
import re
import tempfile
import time

from tools.fill_sim.core import dec
from .api_data import readonly, ProjectionCache, Budget, number, utc
from .settings import Settings, validate
from .storage import Store
from .universe import Universe
from .public_store import PUBLIC_KEYS, public_read


READS = {'config', 'config/audit', 'phase3-runtime', 'universe', 'mappings', 'external-positions', 'external-liabilities'}


def phase3_runtime(store, env_mode=None):
    """显式管理写入优先，其次为启动配置，最后使用模式零。"""
    missing = ...
    try:
        meta = getattr(store, 'cached_meta', store.meta)
        row = meta('phase3_runtime', missing)
    except (ValueError, TypeError, RecursionError):
        row = None
    if row is not missing:
        if (not isinstance(row, dict) or set(row) != {'mode', 'version', 'source', 'updated_at'}
                or type(row['mode']) is not int or row['mode'] not in range(4)
                or type(row['version']) is not int or row['version'] < 1 or row['source'] != 'admin_api'
                or type(row['updated_at']) not in (int, float) or not 0 <= row['updated_at'] <= sys.float_info.max):
            version = row.get('version') if isinstance(row, dict) else None
            return dict(version=version if type(version) is int and version > 0 else 0,
                        mode=0, updated_at=None, source='invalid', corrupted=True)
        return row
    value = os.environ.get('CROSSEX_PHASE3_MODE') if env_mode is None else env_mode
    valid = value in ('0', '1', '2', '3')
    return dict(version=0, mode=int(value) if valid else 0, updated_at=None, source='env' if valid else 'default')


class WriteConflict(ValueError):
    """Fixed public response, with a separate bounded audit of the precondition."""
    def __init__(self, kind, response, expected, **identity):
        super().__init__(response['error'])
        self.kind, self.response = kind, response
        self.audit = dict(at=time.time(), source='admin_api', **identity, **expected, **response)
        if kind == 'CONFIG_CONFLICT':
            self.audit.update(version=response['current_version'], old={}, new={})


def mapping_multiplier(row):
    legs = sorted(row['legs'], key=lambda leg: leg['market_key'])
    if len(legs) != 2 or any(dec(leg['quantity_multiplier']) <= 0 for leg in legs):
        raise ValueError('mapping_unavailable')
    return format((dec(legs[0]['quantity_multiplier'])/dec(legs[1]['quantity_multiplier'])).normalize(), 'f')


def mapping_view(row):
    return dict(id=row['id'],base=row['base'],status=row['status'],multiplier=mapping_multiplier(row),at=utc(row['at']),ratio=number(row['ratio']),
                legs=[dict(market_key=leg['market_key'],raw_base=leg['raw_base'],
                           quantity_multiplier=number(leg['quantity_multiplier'])) for leg in row['legs']])


def equity_view(row):
    """Project an audit without changing exact Decimal strings in the journal."""
    result=dict(row)
    for key in ('at','captured_at'):
        if key in result:
            result[key]=utc(result[key])
    for name in ('old','new'):
        if name not in result:
            continue
        values=dict(result[name])
        equities=values.get('account_equity_baseline')
        if equities is not None:
            values['account_equity_baseline']={v:number(q) for v,q in equities.items()}
        values['equity_baseline']=number(values.get('equity_baseline'))
        for field,amounts in (('daily_equity',('equity',)),('daily_upnl',('upnl',)),
                             ('risk_pnl_baseline',('total','daily'))):
            raw=values.get(field)
            if raw is None:
                continue
            item=dict(raw)
            for amount in amounts:
                item[amount]=number(item.get(amount))
            if field=='daily_upnl':
                item['captured_at']=utc(item.get('captured_at'))
                item['positions']={k:number(v) for k,v in item.get('positions',{}).items()}
            values[field]=item
        result[name]=values
    return result


def write_route(method, path):
    if method == 'PUT' and path == '/api/v1/phase3-runtime':
        return ('phase3-runtime',)
    if method == 'PUT' and path == '/api/v1/config':
        return ('config',)
    if method == 'POST':
        if path in ('/api/v1/opening/pause', '/api/v1/opening/resume',
                    '/api/v1/opening/auto-pause', '/api/v1/opening/auto-resume'):
            return ('opening', path.rsplit('/', 1)[1])
        if path in ('/api/v1/external-positions/register','/api/v1/external-positions/unregister'):
            return ('external-positions',path.rsplit('/',1)[1])
        if path in ('/api/v1/external-liabilities/register','/api/v1/external-liabilities/unregister'):
            return ('external-liabilities',path.rsplit('/',1)[1])
        if path == '/api/v1/equity/rebaseline':
            return ('equity','rebaseline')
        match = re.fullmatch('/api/v1/universe/([A-Z0-9]{1,40})/(exclude|unexclude|classify)', path)
        if match:
            return ('universe', *match.groups())
        match = re.fullmatch('/api/v1/mappings/([0-9a-f]{24})/(confirm|reject)', path)
        if match:
            return ('mappings', *match.groups())
        match = re.fullmatch('/api/v1/positions/([0-9a-f]{32})/close', path)
        if match:
            return ('positions', match.group(1), 'close')
    return None


class ReadStore:
    def __init__(self, conn, budget):
        self.conn, self.budget, self.cache = conn, budget, {}

    def meta(self, key, default=None):
        if key not in self.cache:
            if key in PUBLIC_KEYS:
                self.cache[key] = public_read(self.conn,key,default,budget=self.budget)
                return self.cache[key]
            row = self.conn.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
            self.cache[key] = self.budget.decode(row[0]) if row else default
        return self.cache[key]

    def events(self):
        return [dict(kind=kind, value=raw) for kind, raw in reversed(self.conn.execute(
            "SELECT kind,value FROM events WHERE kind IN ('CONFIG_CHANGED','CONFIG_CONFLICT') ORDER BY id DESC LIMIT 500").fetchall())]


class Management:
    def __init__(self, path, equity_admin=None, external_admin=None, *, stop_file=None, env_mode=None, wake_hub=None,
                 config=None, close_admin=None):
        self.env_mode, self.wake_hub = env_mode, wake_hub
        self.config = dict(config) if config is not None else None
        self.path = Path(path)
        self.stop_file = Path(stop_file) if stop_file is not None else None
        self.equity_admin=equity_admin
        self.external_admin=external_admin
        self.close_admin=close_admin
        self._catalog = ProjectionCache()

    def get(self, endpoint):
        budget = Budget()
        pre_id = ProjectionCache.stat_id(self.path) if endpoint == 'universe' else None
        with readonly(self.path, budget) as conn:
            if endpoint == 'universe':
                version = self._catalog.begin(conn, self.path, ('mapping', 'universe_decisions'), meta=True, pre_id=pre_id)
            else:
                conn.execute('BEGIN')
            store = ReadStore(conn, budget)
            if endpoint == 'phase3-runtime':
                return phase3_runtime(store, self.env_mode)
            if endpoint in ('external-positions', 'external-liabilities'):
                from .external_liabilities import ExternalLiabilityAllowances
                allowances = ExternalLiabilityAllowances(store).describe()
                if endpoint == 'external-liabilities':
                    return allowances
            if endpoint == 'external-positions':
                from .external import ExternalRegistry
                return dict(ExternalRegistry(store).describe(),income=store.meta('external_income'),
                    flatten_status=store.meta('flatten_status'),projection=store.meta('program_projection'),
                    external_liability_allowances=allowances)
            if endpoint == 'config':
                return Settings(store, config=self.config).describe()
            if endpoint == 'config/audit':
                return [dict(row,at=utc(row['at'])) for row in Settings(store).audit()]
            if endpoint == 'universe':
                universe = Universe(store)
                snapshot = self._catalog.resolve(version, universe.description_catalog)
                rows = universe.describe(snapshot=snapshot)
                for row in rows:
                    row['markets']=[dict(m,at=utc(m['at']),volume_usd=number(m['volume_usd'])) for m in row['markets']]
                return rows
            if endpoint == 'mappings':
                return [mapping_view(row) for row in Universe(store).mappings()]
        raise ValueError('unknown_endpoint')

    def write(self, route, body):
        if not self.path.is_file():
            raise OSError('database_unavailable')
        if not isinstance(body, dict):
            raise ValueError('invalid_body')
        if route[0]=='external-positions':
            from .external import checked_identity
            if set(body)!={'identity','expected_status','reason'} or route[1] not in ('register','unregister'):
                raise ValueError('invalid_body')
            checked_identity(body['identity'])
            if self.external_admin is None:
                raise OSError('running_executor_required')
            return self.external_admin(**body,registered=route[1]=='register',source='admin_api')
        if route==('equity','rebaseline'):
            reason=body.get('reason')
            if (set(body)!={'confirm','reason'} or body['confirm'] is not True
                    or not isinstance(reason,str) or not reason.strip() or len(reason)>200
                    or any(ord(c)<32 for c in reason)):
                raise ValueError('invalid_body')
            if self.equity_admin is None:
                raise OSError('running_executor_required')
            return equity_view(self.equity_admin(confirm=True,reason=reason,source='admin_api'))
        if route[0]=='positions' and len(route)==3 and route[2]=='close':
            reason=body.get('reason')
            allowed_keys={'confirm','reason','allow_close_position_api'}
            allow_cp = body.get('allow_close_position_api', False)
            if (not {'confirm','reason'}.issubset(body) or not set(body).issubset(allowed_keys)
                    or body['confirm'] is not True or type(allow_cp) is not bool
                    or not isinstance(reason,str) or not reason.strip() or len(reason)>200
                    or not reason.isprintable() or any(ord(c)<32 for c in reason)):
                raise ValueError('invalid_body')
            if self.close_admin is None:
                raise OSError('running_executor_required')
            kw = {'allow_close_position_api': allow_cp} if allow_cp else {}
            result = self.close_admin(route[1], confirm=True, reason=reason.strip(), source='admin_api', **kw)
            if self.wake_hub is not None:
                self.wake_hub.notify('manual_close')
            return result
        # Keep in-process managers serialized through commit and the resume unlink.
        with Store(self.path) as store, store.lock:
            conflict = None
            with store.transaction():
                try:
                    result = self._update(store, route, body)
                except WriteConflict as error:
                    # Commit the conflict event, but no mutation. Raising inside
                    # this transaction would incorrectly roll the audit back.
                    store.event(error.kind, error.audit)
                    conflict = error
            if conflict is not None:
                raise conflict
            if route == ('phase3-runtime',) and self.wake_hub is not None:
                self.wake_hub.notify('phase3_runtime')
            if route == ('opening', 'resume'):
                # Only a successfully committed audit may release the STOP gate.
                try:
                    self.stop_file.unlink()
                except OSError:
                    try:
                        with store.transaction():
                            store.event('OPENING_RESUME_FAILED', dict(at=time.time(), source='admin_api',
                                        paused=True, error='stop_file_unlink_failed'))
                    except Exception:
                        # Best effort: preserve the original filesystem error.
                        pass
                    raise
            if route[0] == 'opening' and self.wake_hub is not None:
                self.wake_hub.notify('opening')
            return result

    def _opening(self, store, action, body):
        expected = body.get('expected_paused')
        if (set(body) != {'expected_paused'} or type(expected) is not bool
                or action not in ('pause', 'resume', 'auto-pause', 'auto-resume')):
            raise ValueError('invalid_body')
        if action.startswith('auto-'):
            current = store.meta('auto_opening_paused', False)
            paused = action == 'auto-pause'
            if current is not expected or paused == current:
                raise WriteConflict('AUTO_OPENING_CONFLICT', dict(error='opening_conflict', auto_opening_paused=current),
                                    dict(expected_paused=expected), action=action)
            store.set_meta('auto_opening_paused', paused)
            store.set_meta('pause_epoch', store.meta('pause_epoch', 0) + 1)
            store.event('AUTO_OPENING_PAUSED' if paused else 'AUTO_OPENING_RESUMED',
                        dict(at=time.time(), source='admin_api', auto_opening_paused=paused))
            return dict(auto_opening_paused=paused)
        if self.stop_file is None:
            raise OSError('stop_file_unavailable')
        current, paused = self.stop_file.exists(), action == 'pause'
        if expected != current or paused == current:
            raise WriteConflict('OPENING_CONFLICT', dict(error='opening_conflict', paused=current),
                                dict(expected_paused=expected), action=action)
        store.set_meta('pause_epoch', store.meta('pause_epoch', 0) + 1)
        payload = dict(at=time.time(), source='admin_api')
        # Pause publishes STOP before commit, so a failed commit stays safe.
        # Resume only removes STOP in write() after this audit is committed.
        store.event('OPENING_PAUSED' if paused else 'OPENING_RESUMED', dict(payload, paused=paused))
        if paused:
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=self.stop_file.parent,
                                                 prefix='.'+self.stop_file.name+'.', suffix='.tmp', delete=False) as stream:
                    temporary = Path(stream.name)
                    os.chmod(temporary, 0o600)
                    json.dump(payload, stream)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, self.stop_file)
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
        return dict(paused=paused)

    def _liability_allowance(self, store, action, body):
        from .external_liabilities import (
            ALLOWANCE_KEY, ExternalLiabilityAllowances, checked_group, checked_cap, checked_reason)
        fields = {'exchange_type', 'coin', 'expected_revision'}
        if action == 'register':
            fields |= {'cap', 'reason'}
        if action not in ('register', 'unregister') or set(body) != fields:
            raise ValueError('invalid_body')
        group = checked_group(body['exchange_type'], body['coin'])
        expected = body['expected_revision']
        if type(expected) is not int or expected < 0:
            raise ValueError('invalid_expected_revision')
        now = time.time()
        new = None
        if action == 'register':
            new = dict(exchange_type=group[0], coin=group[1], cap=str(checked_cap(body['cap'])),
                       reason=checked_reason(body['reason']), registered_at=now)
        current = ExternalLiabilityAllowances(store).records()
        if expected != current['revision']:
            raise WriteConflict('EXTERNAL_LIABILITY_ALLOWANCE_CONFLICT',
                                dict(error='revision_conflict', current_revision=current['revision']),
                                dict(expected_revision=expected), exchange_type=group[0], coin=group[1], action=action)
        old = next((r for r in current['items'] if (r['exchange_type'], r['coin']) == group), None)
        items = [r for r in current['items'] if (r['exchange_type'], r['coin']) != group]
        if new is not None:
            items.append(new)
        value = dict(revision=current['revision']+1,
                     items=sorted(items, key=lambda r: (r['exchange_type'], r['coin'])))
        store.set_meta(ALLOWANCE_KEY, value)
        store.event('EXTERNAL_LIABILITY_ALLOWANCE_'+('REGISTERED' if new else 'UNREGISTERED'),
                    dict(at=now, source='admin_api', exchange_type=group[0], coin=group[1],
                         expected_revision=expected, revision=value['revision'], old=old, new=new))
        return value

    def _update(self, store, route, body):
        if route == ('phase3-runtime',):
            if (set(body) != {'mode', 'expected_version'} or type(body['mode']) is not int
                    or body['mode'] not in range(4) or type(body['expected_version']) is not int
                    or body['expected_version'] < 0):
                raise ValueError('invalid_phase3_runtime')
            current = phase3_runtime(store, self.env_mode)
            if current['version'] != body['expected_version']:
                raise WriteConflict('PHASE3_RUNTIME_CONFLICT',
                                    dict(error='PHASE3_RUNTIME_CONFLICT', current_version=current['version']),
                                    dict(expected_version=body['expected_version']))
            record = dict(version=current['version'] + 1, mode=body['mode'], updated_at=time.time(), source='admin_api')
            store.set_meta('phase3_runtime', record)
            store.event('PHASE3_RUNTIME_CHANGED', record)
            return record
        if route[0] == 'external-liabilities':
            return self._liability_allowance(store, route[1], body)
        if route[0] == 'opening':
            return self._opening(store, route[1], body)
        if route == ('config',):
            expected = body.get('expected_version')
            if type(expected) is not int or expected < 0:
                raise ValueError('invalid_expected_version')
            changes = validate({k: v for k, v in body.items() if k != 'expected_version'})
            settings = Settings(store, config=self.config)
            current = settings.read()
            if current['fallback']:
                raise ValueError('config_unreadable')
            if expected != current['version']:
                raise WriteConflict('CONFIG_CONFLICT', dict(error='version_conflict', current_version=current['version']),
                                    dict(expected_version=expected))
            return settings.update(changes, source='admin_api')
        universe = Universe(store)
        expected = body.get('expected_status')
        if route[0] == 'universe':
            _, base, action = route
            if not isinstance(expected, str) or not re.fullmatch(r'u1:[0-9a-f]{64}', expected):
                raise ValueError('invalid_expected_status')
            fields = {k: v for k, v in body.items() if k != 'expected_status'}
            if action not in ('classify', 'exclude', 'unexclude') or (action != 'classify' and fields):
                raise ValueError('invalid_body')
            current = universe.administrative_status(base)
            if expected != current:
                raise WriteConflict('UNIVERSE_CONFLICT', dict(error='status_conflict', current_status=current),
                                    dict(expected_status=expected), base=base, action=action)
            value = universe.classify(base, fields) if action == 'classify' else universe.exclude(base, action == 'exclude')
            return dict(value, status=universe.administrative_status(base))
        if route[0] == 'mappings':
            multiplier = body.get('expected_multiplier')
            if (set(body) != {'expected_status', 'expected_multiplier'}
                    or not isinstance(expected, str) or expected not in ('pending', 'confirmed', 'rejected')
                    or not isinstance(multiplier, str) or not re.fullmatch(r'[0-9.eE+\-]{1,80}', multiplier)):
                raise ValueError('invalid_body')
            row = store.meta('symbol_mappings', {}).get(route[1])
            if not row or not row.get('available', True) or not 0 <= universe.clock()-row['at'] <= 300:
                raise ValueError('mapping_unavailable')
            current = mapping_multiplier(row)
            if expected != row['status'] or multiplier != current:
                raise WriteConflict('MAPPING_CONFLICT', dict(error='mapping_conflict', current_status=row['status'], current_multiplier=current),
                                    dict(expected_status=expected, expected_multiplier=multiplier), id=route[1], action=route[2])
            return mapping_view(universe.decide_mapping(route[1], 'confirmed' if route[2] == 'confirm' else 'rejected'))
        raise ValueError('unknown_route')
