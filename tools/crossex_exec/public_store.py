"""Typed public observations: no credential-bearing payloads, JSON blobs or redactor.

The three old meta keys remain compatibility projections. Production sampling
updates individual state rows; private journal/event writes still use encode().
"""
import json
import math
import os
from tools.fill_sim.core import Market, dec
from .baseline import (BATCH_URLS, active_transaction, baseline_key_base,
                       pair_key, supported_base, validate_baseline_key)

PUBLIC_KEYS = frozenset(('baseline_status', 'baseline_quotes', 'market_tickers'))
STATE_COLUMNS = ('key', 'baseline_bps', 'mad_bps', 'count', 'first_at', 'latest_at',
                 'ready', 'blocked', 'checked_at', 'at')


def state_row(row):
    result = dict(zip(STATE_COLUMNS, row))
    result.update(ready=bool(result['ready']), blocked=bool(result['blocked']))
    return result


USDC_DEX_EXCHANGES = frozenset(('hyperliquid', 'lighter'))


def quote_for_exchange(exchange):
    return 'USDC' if exchange in USDC_DEX_EXCHANGES else 'USDT'


def ticker_row(row):
    exchange = row[0].split('|', 1)[0] if isinstance(row[0], str) else ''
    return dict(market_key=row[0], mid=row[1], volume=row[2], at=row[3], received_at=row[4],
                volume_basis=row[5], quote=quote_for_exchange(exchange))


def public_read(conn, key, default=None, budget=None):
    def rows(sql):
        for row in conn.execute(sql):
            if budget is not None:
                budget.check()
                budget.bytes += sum(len(str(v).encode('utf-8')) for v in row)
                if budget.bytes > 8*1024*1024:
                    raise ValueError('api_read_budget')
            yield row
    if key == 'baseline_status':
        return {r[0]:state_row(r) for r in rows('SELECT * FROM baseline_state')}
    if key == 'baseline_quotes':
        stamp = conn.execute('SELECT at FROM public_round WHERE name=?', (key,)).fetchone()
        if stamp is None:
            return default
        mids = {}
        for ex,base,mid in rows('SELECT exchange,base,mid FROM baseline_quotes'):
            mids.setdefault(ex,{})[base] = mid
        return dict(at=stamp[0],mids=mids)
    if key == 'market_tickers':
        return {row[0]: ticker_row(row) for row in rows('SELECT * FROM market_tickers')}
    raise ValueError('unknown_public_table')


class PublicStore:
    def initialize_public(self):
        self.db.executescript('''
            PRAGMA cache_size=-4096;
            CREATE TABLE IF NOT EXISTS public_round (name TEXT PRIMARY KEY, at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS baseline_quotes (
                exchange TEXT NOT NULL, base TEXT NOT NULL, mid TEXT NOT NULL, PRIMARY KEY(exchange,base));
            CREATE INDEX IF NOT EXISTS baseline_quotes_base ON baseline_quotes(base);
            CREATE TABLE IF NOT EXISTS baseline_state (
                key TEXT PRIMARY KEY, baseline_bps TEXT, mad_bps TEXT, count INTEGER NOT NULL,
                first_at REAL, latest_at REAL, ready INTEGER NOT NULL, blocked INTEGER NOT NULL,
                checked_at REAL, at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS market_tickers (
                market_key TEXT PRIMARY KEY, mid TEXT NOT NULL, volume TEXT NOT NULL,
                at REAL NOT NULL, received_at REAL NOT NULL, volume_basis TEXT NOT NULL);
        ''')
        # Migrate only existing legacy rows, atomically. Never erase structural
        # latches on restart and never re-import an old blob over newer rows.
        with self.transaction():
            for key in PUBLIC_KEYS:
                row = self.db.execute('SELECT value FROM meta WHERE key=?',(key,)).fetchone()
                if row:
                    self.write_public(key,json.loads(row[0]))
                    self.db.execute('DELETE FROM meta WHERE key=?',(key,))

    def read_public(self, key, default=None):
        with self.lock:
            return public_read(self.db,key,default)

    def market_tickers(self, keys):
        if os.environ.get('CROSSEX_OPTW_P4B_FAST_PATH', '1') != '0':
            return self._planner_rows(keys, 'market_tickers', 'market_key', '*', ticker_row)
        with self.lock:
            keys = list(dict.fromkeys(keys))
            result = {}
            own_snapshot = len(keys) > 500 and not self.db.in_transaction
            if own_snapshot:
                self.db.execute('BEGIN')
            try:
                for start in range(0, len(keys), 500):
                    batch = keys[start:start+500]
                    params = ','.join('?' for _ in batch)
                    rows = self.db.execute(f'SELECT * FROM market_tickers WHERE market_key IN ({params})', batch)
                    result.update((row[0], ticker_row(row)) for row in rows)
                return result
            finally:
                if own_snapshot and self.db.in_transaction:
                    self.db.execute('ROLLBACK')

    def _planner_rows(self, keys, table, key_column, columns, decode):
        with self.lock:
            key_set = dict.fromkeys(keys)
            own_snapshot = len(key_set) > 500 and not self.db.in_transaction
            if own_snapshot:
                self.db.execute('BEGIN')
            try:
                select = f'SELECT {columns} FROM {table}'
                if len(key_set) >= 1000:
                    total = self.db.execute(f'SELECT count(*) FROM {table}').fetchone()[0]
                    if total > 0 and len(key_set) >= total * 0.35:
                        return {r[0]: decode(r) for r in self.db.execute(select) if r[0] in key_set}
                keys = list(key_set)
                result = {}
                for start in range(0, len(keys), 500):
                    batch = keys[start:start+500]
                    params = ','.join('?' for _ in batch)
                    rows = self.db.execute(f'{select} WHERE {key_column} IN ({params})', batch)
                    result.update((r[0], decode(r)) for r in rows)
                return result
            finally:
                if own_snapshot and self.db.in_transaction:
                    self.db.execute('ROLLBACK')

    def initialize_state_revision(self):
        previous = self.db.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='baseline_state_rev_upd'"
        ).fetchone()
        upgrade = previous and 'OLD.key != NEW.key' not in previous[0]
        prefix = 'DROP TRIGGER IF EXISTS baseline_state_rev_upd;' if upgrade else ''
        self.db.executescript('BEGIN IMMEDIATE;' + prefix + '''
            CREATE TABLE IF NOT EXISTS baseline_state_revision (
                key TEXT PRIMARY KEY, rev INTEGER NOT NULL DEFAULT 0);
            CREATE TRIGGER IF NOT EXISTS baseline_state_rev_ins AFTER INSERT ON baseline_state BEGIN
                INSERT INTO baseline_state_revision(key, rev) VALUES (NEW.key, 1)
                ON CONFLICT(key) DO UPDATE SET rev = rev + 1;
            END;
            CREATE TRIGGER IF NOT EXISTS baseline_state_rev_upd AFTER UPDATE ON baseline_state BEGIN
                INSERT INTO baseline_state_revision(key, rev) VALUES (NEW.key, 1)
                ON CONFLICT(key) DO UPDATE SET rev = rev + 1;
                INSERT INTO baseline_state_revision(key, rev)
                SELECT OLD.key, 1 WHERE OLD.key != NEW.key
                ON CONFLICT(key) DO UPDATE SET rev = rev + 1;
            END;
            CREATE TRIGGER IF NOT EXISTS baseline_state_rev_del AFTER DELETE ON baseline_state BEGIN
                INSERT INTO baseline_state_revision(key, rev) VALUES (OLD.key, 1)
                ON CONFLICT(key) DO UPDATE SET rev = rev + 1;
            END;
            COMMIT;
        ''')

    def baseline_states_for_planner(self, keys):
        def decode(row):
            r1, r2 = row[1], row[2]
            return {
                'ready': bool(r1) if type(r1) is int and (r1 == 0 or r1 == 1) else r1,
                'blocked': bool(r2) if type(r2) is int and (r2 == 0 or r2 == 1) else r2,
                'baseline_bps': row[3],
                'mad_bps': row[4],
            }

        return self._planner_rows(keys, 'baseline_state', 'key', 'key, ready, blocked, baseline_bps, mad_bps', decode)

    def write_public(self, key, value):
        # Caller holds transaction/lock. All persisted fields are allowlisted and
        # numerically normalized; arbitrary fields and remote text are discarded.
        if key == 'baseline_status':
            self.db.execute('DELETE FROM baseline_state')
            for identity,state in value.items():
                self.save_baseline_state(dict(state,key=identity))
        elif key == 'baseline_quotes':
            rows = []
            for ex,values in value['mids'].items():
                if ex not in BATCH_URLS:
                    raise ValueError('invalid_public_exchange')
                for base,mid in values.items():
                    pair_key(base,'binance','bitget')
                    mid = dec(mid)
                    if mid <= 0:
                        raise ValueError('invalid_public_mid')
                    rows.append((ex,base,str(mid)))
            stamp = float(dec(value['at']))
            self.replace_public_rows('baseline_quotes',('exchange','base','mid'),2,rows)
            self.db.execute('INSERT INTO public_round VALUES (?,?) ON CONFLICT(name) DO UPDATE SET at=excluded.at '
                            'WHERE public_round.at IS NOT excluded.at',(key,stamp))
        elif key == 'market_tickers':
            rows = []
            for identity,q in value.items():
                ex,kind,raw = identity.split('|')
                if ex in USDC_DEX_EXCHANGES:
                    if kind != 'future' or ':' in raw or not supported_base(raw):
                        raise ValueError('unsupported_market')
                else:
                    Market.from_payload(dict(exchange=ex,market_type=kind,raw_symbol=raw))
                mid,volume = dec(q['mid']),dec(q['volume'])
                if kind != 'future' or mid <= 0 or volume < 0:
                    raise ValueError('invalid_public_ticker')
                basis = q.get('volume_basis','quote_volume')
                if basis not in ('quote_volume','base_times_low24h_lower_bound'):
                    raise ValueError('invalid_volume_basis')
                rows.append((identity,str(mid),str(volume),float(dec(q['at'])),
                             float(dec(q.get('received_at',q['at']))),basis))
            self.replace_public_rows('market_tickers',('market_key','mid','volume','at','received_at','volume_basis'),1,rows)
        else:
            raise ValueError('unknown_public_table')

    def baseline_state(self, key):
        with self.lock:
            row = self.db.execute('SELECT * FROM baseline_state WHERE key=?',(key,)).fetchone()
            return state_row(row) if row else {}

    def baseline_states(self, keys):
        with self.lock:
            keys = list(dict.fromkeys(keys))
            result = {}
            own_snapshot = len(keys) > 500 and not self.db.in_transaction
            if own_snapshot:
                self.db.execute('BEGIN')
            try:
                for start in range(0, len(keys), 500):
                    batch = keys[start:start+500]
                    params = ','.join('?' for _ in batch)
                    for row in self.db.execute(f'SELECT * FROM baseline_state WHERE key IN ({params})', batch):
                        result[row[0]] = state_row(row)
                return result
            finally:
                if own_snapshot and self.db.in_transaction:
                    self.db.execute('ROLLBACK')

    def replace_public_rows(self, table, columns, key_count, rows):
        """Diff a complete round: unchanged rows stay put, absent rows are revoked."""
        if table not in ('baseline_quotes','market_tickers'):
            raise ValueError('unknown_public_table')
        old={tuple(r[:key_count]):tuple(r) for r in self.db.execute('SELECT * FROM '+table)}
        new={tuple(r[:key_count]):tuple(r) for r in rows}
        self.db.executemany('DELETE FROM '+table+' WHERE '+' AND '.join(k+'=?' for k in columns[:key_count]),
                            (key for key in old if key not in new))
        self.db.executemany('INSERT INTO '+table+' VALUES ('+','.join('?' for _ in columns)+') '
            'ON CONFLICT('+','.join(columns[:key_count])+') DO UPDATE SET '+
            ','.join(k+'=excluded.'+k for k in columns[key_count:]),
            (row for key,row in new.items() if old.get(key)!=row))

    @staticmethod
    def _baseline_state_row(state):
        validate_baseline_key(state['key'])
        row = [state['key']]
        for name in STATE_COLUMNS[1:]:
            value = state[name]
            if name in ('ready','blocked'):
                if type(value) is not bool:
                    raise ValueError('invalid_public_state')
                value = int(value)
            elif value is not None:
                if (name not in ('baseline_bps','mad_bps')
                        and ((type(value) is float and math.isfinite(value))
                             or (type(value) is int and -1e300 < value < 1e300))):
                    value = float(value)
                else:
                    number = dec(value)
                    value = str(number) if name in ('baseline_bps','mad_bps') else float(number)
            row.append(value)
        return row

    def save_baseline_state(self, state):
        row = self._baseline_state_row(state)
        with self.lock:
            fields=STATE_COLUMNS[1:]
            changed = self.db.execute('INSERT INTO baseline_state VALUES (?,?,?,?,?,?,?,?,?,?) '
                'ON CONFLICT(key) DO UPDATE SET '+','.join(k+'=excluded.'+k for k in fields)+
                ' WHERE '+' OR '.join('baseline_state.'+k+' IS NOT excluded.'+k for k in fields),row)
            if changed.rowcount:
                self._record_floor_changes_locked({row[0]})

    def save_baseline_states(self, states, *, _encoded=False):
        rows = list(states) if _encoded else [self._baseline_state_row(state) for state in states]
        if not rows:
            return
        with self.lock:
            fields=STATE_COLUMNS[1:]
            changed = self.db.executemany('INSERT INTO baseline_state VALUES (?,?,?,?,?,?,?,?,?,?) '
                'ON CONFLICT(key) DO UPDATE SET '+','.join(k+'=excluded.'+k for k in fields)+
                ' WHERE '+' OR '.join('baseline_state.'+k+' IS NOT excluded.'+k for k in fields),rows)
            if changed.rowcount:
                self._record_floor_changes_locked({row[0] for row in rows})

    def prune_baseline_states(self, bases, active=lambda: True, *, include_v2=True):
        bases = set(bases)
        after = ''
        while True:
            with self.lock:
                if not active():
                    return
                keys = [r[0] for r in self.db.execute(
                    'SELECT key FROM baseline_state WHERE key>? ORDER BY key LIMIT 512', (after,))]
            if not keys:
                return
            # V1 周期清理传 include_v2=False，绝不擦除 V2 有向基线及 600s 结构性价差锁存；显式调用默认维持全量清理语义。
            stale = [
                (key,) for key in keys
                if (include_v2 or not key.startswith('v2|')) and baseline_key_base(key) not in bases
            ]
            if stale:
                with self._floor_delivery(), active_transaction(self, active) as accepted:
                    if not accepted:
                        return
                    self.db.executemany('DELETE FROM baseline_state WHERE key=?', stale)
                    self._record_floor_changes_locked({row[0] for row in stale})
            if len(keys) < 512:
                return
            after = keys[-1]

    def latest_baseline(self, base):
        with self.lock:
            stamp = self.db.execute("SELECT at FROM public_round WHERE name='baseline_quotes'").fetchone()
            return dict(at=stamp[0] if stamp else None, mids=dict(self.db.execute(
                'SELECT exchange,mid FROM baseline_quotes WHERE base=?',(base,))))


_ORIGINAL_BASELINE_STATE_ROW = PublicStore._baseline_state_row
_ORIGINAL_SAVE_BASELINE_STATES = PublicStore.save_baseline_states
_ORIG_STORE_BASELINE_STATE = PublicStore.baseline_state
