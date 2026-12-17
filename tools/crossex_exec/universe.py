"""Exact market eligibility and explicitly confirmed denomination mappings."""
from collections import OrderedDict
from dataclasses import replace
import hashlib
import json
from itertools import combinations
import re
import threading
import time
from types import MappingProxyType

from tools.fill_sim.core import dec
from ._parse import method_unhooked, stage3c_perf_fast_path_enabled, stage3d_perf_fast_path_enabled
from .policy import BinanceCategory, Instrument, UNBOUNDED_MAX_SIZE_VENUES, validate_spec
from .settings import volume_floor
from .storage import (
    Store,
    _ORIG_STORE_MAPPING_SNAPSHOT,
    _ORIG_STORE_META,
    _ORIG_STORE_META_WITH_REVISION,
    _ORIG_STORE_READ_META_REVISION,
    _ORIG_STORE_SYMBOL_MAPPINGS_SNAPSHOT,
    _ORIG_STORE_UNIVERSE_DECISIONS_SNAPSHOT,
)


FORBIDDEN = ('pre_ipo', 'commodity')
PRE_IPO_BASES = frozenset(('ANTHROPIC', 'OPENAI'))
COMMODITY_BASES = frozenset(('PAXG', 'XAUT', 'XAU', 'XAG'))
BINANCE_CRYPTO_SUBTYPES = frozenset({
    'DEFI', 'HOT', 'BSC', 'NFT', 'AI', 'MEME', 'LAYER1', 'LAYER2', 'PAYMENTS', 'POW', 'STORAGE',
    'GAMING', 'INFRASTRUCTURE', 'METAVERSE', 'POLKADOT', 'SOLANA', 'DEX', 'CEX', 'PRIVACY',
    'FAN_TOKEN', 'ZK', 'ORACLE', 'LENDING', 'LSD',
})
PREFIXES = (('1000000', 1000000), ('100000', 100000), ('10000', 10000),
            ('1000', 1000), ('1M', 1000000), ('K', 1000))


def category(ex, row):
    """Unknown metadata stays unconfirmed; an empty field is not crypto proof."""
    tokens = {str(row.get(k, '')).upper() for k in ('underlyingType', 'symbolType', 'contract_type')}
    subs = row.get('underlyingSubType')
    if isinstance(subs, list):
        tokens.update(str(v).upper() for v in subs)
    base=str(row.get('baseAsset',row.get('baseCoin',row.get('baseCcy','')))).upper()
    if (base in PRE_IPO_BASES or row.get('isPreListing') is True or row.get('is_pre_market') is True
            or str(row.get('ruleType','')).lower() in ('pre_market','rebase_contract')
            or tokens & {'PREMARKET', 'PRE_MARKET', 'PRE_IPO'}):
        return 'pre_ipo'
    if base in COMMODITY_BASES or tokens & {'COMMODITY', 'COMMODITIES', 'METALS', 'METAL', 'GOLD', 'FOREX', 'INDICES', 'BONDS'}:
        return 'commodity'
    if tokens & {'STOCK', 'STOCKS', 'ETF'}:
        return 'listed_equity'
    if tokens & {'RWA', 'TRADFI', 'EQUITY', 'EQUITIES'}:
        return 'unconfirmed'
    if ex == 'okx':
        return {'1': 'crypto', '3': 'listed_equity', '4': 'commodity', '5': 'commodity', '6': 'commodity'}.get(row.get('instCategory'), 'unconfirmed')
    if ex == 'bitget':
        return 'crypto' if row.get('isRwa') == 'NO' else 'unconfirmed'
    if ex == 'binance' and row.get('underlyingType') == 'COIN' and isinstance(subs, list):
        if not subs:
            return 'crypto'  # 兼容旧分类，空子类不提供继承证据。
        if {str(v).upper() for v in subs} <= BINANCE_CRYPTO_SUBTYPES:
            return BinanceCategory.VERIFIED_CRYPTO
    return 'unconfirmed'


def alias(base):
    if base in ('KO', 'KAT'):
        return base, 1
    for prefix, multiplier in PREFIXES:
        if base.startswith(prefix) and len(base)-len(prefix) >= 3:
            return base[len(prefix):], multiplier
    return base, 1


def validate_resolved_market(market, instrument, store=None):
    """确认映射允许上游按原生或共同单位报价，其余规格仍逐项校验。"""
    spec = instrument.spec
    confirmed = False
    if instrument.mapping_id and instrument.canonical_base and instrument.multiplier != 1:
        if store is None:
            confirmed = True
        else:
            row = (store.meta('symbol_mappings', {}) or {}).get(instrument.mapping_id, {})
            confirmed = (row.get('status') == 'confirmed' and any(
                leg.get('market_key') == instrument.market.key and dec(leg.get('quantity_multiplier')) == instrument.multiplier
                for leg in row.get('legs', ())))
    if confirmed and dec(market.price_multiplier) == dec(spec.price_multiplier) / instrument.multiplier:
        market = replace(market, price_multiplier=spec.price_multiplier)
    if (instrument.market.exchange == 'bitget' and instrument.market.market_type == 'future'
            and dec(spec.contract_size) == 1 and dec(spec.qty_step) > 0
            and market.contract_size_multiplier is not None
            and dec(market.contract_size_multiplier) == dec(spec.qty_step)):
        # Bitget 的 sizeMultiplier 在此表示数量步长，规格校验仍使用原生合约面值。
        market = replace(market, contract_size_multiplier=spec.contract_size)
    is_dex = market.exchange in UNBOUNDED_MAX_SIZE_VENUES
    return validate_spec(spec, market, allow_usdc=is_dex, allow_unbounded_max_qty=is_dex)


def check_mapping_ratio(instruments, books):
    if not any(i.mapping_id for i in instruments):
        return
    try:
        mids = [(dec(b.bids[0][0])+dec(b.asks[0][0]))/2/i.multiplier for i, b in zip(instruments, books)]
        if len(mids) != 2 or min(mids) <= 0 or max(mids)/min(mids)-1 > dec('.01'):
            raise ValueError('bad_ratio')
    except (ValueError, IndexError, TypeError, AttributeError):
        raise ValueError('mapping_ratio_mismatch') from None


class Universe:
    def __init__(self, store, clock=time.time):
        self.store, self.clock = store, clock
        self._inheritance_cache = None
        self._resolve_lock = threading.Lock()
        self._resolve_cache = OrderedDict()

    def catalog(self):
        if hasattr(self.store, 'mapping_snapshot'):
            _, instruments, _ = self.store.mapping_snapshot()
            return dict(instruments)
        return {k: Instrument.load(v) for k, v in (self.store.meta('mapping', {}) or {}).get('instruments', {}).items()}

    def _inheritance_snapshot(self):
        """Read-only decoded catalog and base index; decisions and incoming legs stay uncached."""
        # The mapping blob is ~2MB (~43ms to read on prod); reading it only to compare
        # `at` costs as much as a rebuild. Refreshes are hourly, so a pure 5s TTL bounds staleness.
        now = self.clock()
        cached = self._inheritance_cache
        if cached is None or not 0 <= now-cached[1] < 5:
            if hasattr(self.store, 'mapping_snapshot'):
                stamp, catalog, by_base = self.store.mapping_snapshot()
            else:
                mapping = self.store.meta('mapping', {}) or {}
                stamp = mapping.get('at')
                loaded = {k: Instrument.load(v) for k, v in mapping.get('instruments', {}).items()}
                groups = {}
                for inst in loaded.values():
                    groups.setdefault(inst.spec.base, []).append(inst)
                catalog = MappingProxyType(loaded)
                by_base = MappingProxyType({base: tuple(group) for base, group in groups.items()})
            cached = self._inheritance_cache = (stamp, now, catalog, by_base)
        return cached[2], cached[3]

    def _inheritance_catalog(self):
        return self._inheritance_snapshot()[0]

    def _decisions(self):
        return self.store.meta('universe_decisions', {})

    def _decisions_ro(self):
        if hasattr(self.store, 'universe_decisions_snapshot'):
            return self.store.universe_decisions_snapshot()
        return self._decisions()

    def administrative_statuses(self, catalog=None, decisions=None):
        """Stable across quotes; changes on decisions, ABA writes or catalog rules."""
        catalog = self.catalog() if catalog is None else catalog
        decisions = self._decisions_ro() if decisions is None else decisions
        groups = {}
        for key, instrument in sorted(catalog.items()):
            groups.setdefault(instrument.spec.base, {})[key] = instrument.dump()
        return {base: self._status(decisions.get(base, {}), groups.get(base, {}))
                for base in set(groups) | set(decisions)}

    @staticmethod
    def _status(decision, instruments):
        raw = json.dumps([decision, instruments], sort_keys=True, separators=(',', ':'), allow_nan=False)
        return 'u1:'+hashlib.sha256(raw.encode('utf-8')).hexdigest()

    def administrative_status(self, base):
        return self.administrative_statuses().get(base, self._status({}, {}))

    def classify(self, base, value):
        catalog = self.catalog()
        if not isinstance(value, dict) or set(value)-{'category', 'underlying_market', 'markets'}:
            raise ValueError('invalid_classification')
        selected = value.get('markets')
        kind = value.get('category')
        if (kind not in ('crypto', 'listed_equity', *FORBIDDEN) or not isinstance(selected, list) or not selected
                or any(not isinstance(k, str) for k in selected) or len(set(selected)) != len(selected)
                or (alias(base)[0] in PRE_IPO_BASES|COMMODITY_BASES and kind not in FORBIDDEN)
                or any(k not in catalog or catalog[k].spec.base != base
                       or (catalog[k].trading_blocked and kind not in FORBIDDEN)
                       or (catalog[k].category in FORBIDDEN and kind not in FORBIDDEN) for k in selected)):
            raise ValueError('invalid_classification')
        underlying = value.get('underlying_market')
        if kind == 'listed_equity' and underlying not in ('US', 'KRX'):
            raise ValueError('underlying_market_required')
        if kind != 'listed_equity' and underlying is not None:
            raise ValueError('invalid_classification')
        if kind == 'crypto' and any(catalog[k].category == 'listed_equity' for k in selected):
            raise ValueError('invalid_classification')
        with self.store.transaction():
            decisions = self._decisions()
            old = decisions.get(base, {})
            decisions[base] = dict(old, category=kind, underlying_market=underlying, markets=selected,
                                   revision=old.get('revision', 0)+1)
            self.store.set_meta('universe_decisions', decisions)
            self.store.event('UNIVERSE_CHANGED', dict(base=base, old=old, new=decisions[base], at=self.clock(), source='admin_api'))
        return decisions[base]

    def exclude(self, base, excluded):
        if type(excluded) is not bool or not isinstance(base, str) or not re.fullmatch('[A-Z0-9]{1,40}', base):
            raise ValueError('invalid_base')
        with self.store.transaction():
            decisions = self._decisions()
            old = decisions.get(base, {})
            decisions[base] = dict(old, excluded=excluded, revision=old.get('revision', 0)+1)
            self.store.set_meta('universe_decisions', decisions)
            self.store.event('UNIVERSE_CHANGED', dict(base=base, old=old, new=decisions[base], at=self.clock(), source='admin_api'))
        return decisions[base]

    def eligibility(self, i, *, catalog=None, decisions=None, by_base=None):
        result = self.eligibility_details(i, catalog=catalog, decisions=decisions, by_base=by_base)
        return result['category'], result['underlying_market']

    def eligibility_details(self, i, *, catalog=None, decisions=None, by_base=None):
        """Resolve a category for admission without rewriting raw metadata."""
        decisions = self._decisions_ro() if decisions is None else decisions
        choice = decisions.get(i.spec.base, {})
        if choice.get('excluded') or decisions.get(i.base, {}).get('excluded'):
            raise ValueError('excluded')
        if i.trading_blocked or i.category in FORBIDDEN or choice.get('category') in FORBIDDEN or alias(i.spec.base)[0] in PRE_IPO_BASES|COMMODITY_BASES:
            raise ValueError('category_unconfirmed')
        if i.market.key in choice.get('markets', []):
            return dict(category=choice['category'], underlying_market=choice.get('underlying_market'), category_source='admin')
        if choice.get('category') == 'listed_equity':
            raise ValueError('category_unconfirmed')
        if i.category == 'crypto':
            return dict(category='crypto', underlying_market=None, category_source='metadata')
        # 解禁后恢复精确同名继承；手动分类和市场选择仍优先。
        if (i.category == 'unconfirmed' and 'category' not in choice
                and not choice.get('excluded') and not choice.get('markets')):
            if by_base is not None:
                same_base = by_base.get(i.spec.base, ())
            elif catalog is None:
                _, by_base = self._inheritance_snapshot()
                same_base = by_base.get(i.spec.base, ())
            else:
                same_base = [other for other in catalog.values() if other.spec.base == i.spec.base]
            if not any(other.category in ('listed_equity', *FORBIDDEN) for other in same_base):
                sources = sorted({other.market.exchange for other in same_base
                                  if other.market.exchange in ('okx', 'bitget', 'binance') and other.market.market_type == 'future'
                                  and (other.market.exchange != 'binance' or other.category is BinanceCategory.VERIFIED_CRYPTO)
                                  and other.category == 'crypto' and not other.trading_blocked})
                if sources:
                    return dict(category='crypto', underlying_market=None, category_source='inherited:'+sources[0])
        raise ValueError('category_unconfirmed')

    def check_identity_prices(self, instruments, books):
        """Inherited identities require <=5% deviation in already-common units."""
        if (stage3d_perf_fast_path_enabled()
                and method_unhooked(self, 'eligibility_details', _ORIG_UNIVERSE_ELIGIBILITY_DETAILS)):
            decisions = self._decisions_ro()
            if not any(self.eligibility_details(i, decisions=decisions)['category_source'].startswith('inherited:')
                       for i in instruments):
                return
        elif not any(self.eligibility_details(i)['category_source'].startswith('inherited:') for i in instruments):
            return
        try:
            if len(instruments) != 2 or len(books) != 2:
                raise ValueError('missing_book')
            mids = []
            for book in books:
                bid, ask = dec(book.bids[0][0]), dec(book.asks[0][0])
                if not 0 < bid <= ask:
                    raise ValueError('invalid_mid')
                mids.append((bid+ask)/2)
            # Match the symmetric ratio convention of check_mapping_ratio.
            if max(mids)/min(mids)-1 > dec('.05'):
                raise ValueError('bad_ratio')
        except (ValueError, IndexError, TypeError, AttributeError, ArithmeticError):
            raise ValueError('identity_price_mismatch') from None

    def discover(self):
        # Discovery is also a mapping writer: serialize across SQLite connections
        # and processes, so a refresh cannot restore a stale admin decision.
        with self.store.transaction():
            self._discover()

    def _discover(self):
        catalog = self.catalog()
        quotes = self.store.meta('market_tickers', {})
        old = self.store.meta('symbol_mappings', {})
        groups, current = {}, {}
        for i in catalog.values():
            if not i.trading_blocked and i.category not in FORBIDDEN and alias(i.spec.base)[0] not in PRE_IPO_BASES|COMMODITY_BASES:
                base, factor = alias(i.spec.base)
                groups.setdefault(base, []).append((i, factor))
        for base, members in groups.items():
            for (a, fa), (b, fb) in combinations(members, 2):
                if a.market.exchange == b.market.exchange or a.spec.base == b.spec.base or fa == fb:
                    continue
                try:
                    qa, qb = quotes[a.market.key], quotes[b.market.key]
                    if any(not 0 <= self.clock()-q['at'] <= 300 for q in (qa, qb)):
                        continue
                    ma, mb = dec(qa['mid'])/fa, dec(qb['mid'])/fb
                    if min(ma, mb) <= 0 or max(ma, mb)/min(ma, mb)-1 > dec('.01'):
                        continue
                except (KeyError, ValueError, TypeError):
                    continue
                legs = sorted([dict(market_key=i.market.key, raw_base=i.spec.base, quantity_multiplier=str(f))
                               for i, f in ((a, fa), (b, fb))], key=lambda r: r['market_key'])
                identity = hashlib.sha256('|'.join(r['market_key']+':'+r['quantity_multiplier'] for r in legs).encode()).hexdigest()[:24]
                current[identity] = dict(id=identity, base=base, legs=legs, status=old.get(identity, {}).get('status', 'pending'),
                    at=self.clock(),ratio=str(dec(quotes[legs[0]['market_key']]['mid'])/dec(quotes[legs[1]['market_key']]['mid'])))
        # Keep decisions for absent rows without exposing stale candidates.
        for identity, row in old.items():
            if identity not in current:
                current[identity] = dict(row, available=False)
        for identity in set(current)-set(old):
            self.store.event('MAPPING_PENDING', dict(id=identity))
        self.store.set_meta('symbol_mappings', current)

    @staticmethod
    def _mapping_leg_allowed(key, catalog, decisions):
        inst = catalog.get(key)
        return (inst is not None and inst.category not in FORBIDDEN and not inst.trading_blocked
                and decisions.get(inst.spec.base, {}).get('category') not in FORBIDDEN)

    def mappings(self):
        catalog = self.store.mapping_snapshot()[1] if hasattr(self.store, 'mapping_snapshot') else self.catalog()
        decisions = self._decisions_ro()
        raw = (self.store.symbol_mappings_snapshot()[0] if hasattr(self.store, 'symbol_mappings_snapshot')
               else (self.store.meta('symbol_mappings', {}) or {}))
        return [r for r in raw.values()
                if r.get('available', True) and r['base'] not in PRE_IPO_BASES
                and all(self._mapping_leg_allowed(k['market_key'], catalog, decisions) for k in r['legs'])]

    def decide_mapping(self, identity, status):
        if status not in ('confirmed', 'rejected'):
            raise ValueError('invalid_mapping_status')
        with self.store.transaction():
            mappings = self.store.meta('symbol_mappings', {})
            row = mappings.get(identity)
            if not row or not row.get('available', True) or not 0 <= self.clock()-row['at'] <= 300:
                raise ValueError('mapping_unavailable')
            row = dict(row, status=status)
            mappings[identity] = row
            self.store.set_meta('symbol_mappings', mappings)
            self.store.event('MAPPING_CHANGED', dict(id=identity, status=status, at=self.clock(), source='admin_api'))
        return row

    def _confirmed_mappings_for(self, required_keys, catalog, *, exact=False, decisions=None):
        if hasattr(self.store, 'symbol_mappings_snapshot'):
            probe_key = next(iter(required_keys), None)
            if probe_key is None:
                return []
            _, confirmed_by_key = self.store.symbol_mappings_snapshot()
            candidates = confirmed_by_key.get(probe_key, ())
        else:
            raw = self.store.meta('symbol_mappings', {}) or {}
            candidates = raw.values()
        matches = []
        for row in candidates:
            if not row.get('available', True) or row.get('status') != 'confirmed' or row['base'] in PRE_IPO_BASES:
                continue
            leg_keys = {leg['market_key'] for leg in row['legs']}
            if exact:
                if leg_keys != required_keys:
                    continue
            elif not required_keys <= leg_keys:
                continue
            if decisions is None:
                decisions = self._decisions_ro()
            if all(self._mapping_leg_allowed(key, catalog, decisions) for key in leg_keys):
                matches.append(row)
        return matches

    def resolve(self, instruments, *, catalog=None, by_base=None, decisions=None):
        instruments = list(instruments)
        if len(instruments) != 2 or instruments[0].market.exchange == instruments[1].market.exchange:
            raise ValueError('identity_mismatch')
        use_cache = (
            stage3c_perf_fast_path_enabled()
            and catalog is None and by_base is None and decisions is None
            and isinstance(self.store, Store)
            and hasattr(self.store, 'universe_resolve_version')
            and method_unhooked(self, 'eligibility', _ORIG_UNIVERSE_ELIGIBILITY)
            and method_unhooked(self, 'eligibility_details', _ORIG_UNIVERSE_ELIGIBILITY_DETAILS)
            and method_unhooked(self, 'catalog', _ORIG_UNIVERSE_CATALOG)
            and method_unhooked(self, '_inheritance_snapshot', _ORIG_UNIVERSE_INHERITANCE_SNAPSHOT)
            and method_unhooked(self, '_decisions_ro', _ORIG_UNIVERSE_DECISIONS_RO)
            and method_unhooked(self, '_confirmed_mappings_for', _ORIG_UNIVERSE_CONFIRMED_MAPPINGS_FOR)
            and method_unhooked(self.store, 'meta', _ORIG_STORE_META)
            and method_unhooked(self.store, 'meta_with_revision', _ORIG_STORE_META_WITH_REVISION)
            and method_unhooked(self.store, '_read_meta_revision', _ORIG_STORE_READ_META_REVISION)
            and method_unhooked(self.store, 'mapping_snapshot', _ORIG_STORE_MAPPING_SNAPSHOT)
            and method_unhooked(self.store, 'universe_decisions_snapshot', _ORIG_STORE_UNIVERSE_DECISIONS_SNAPSHOT)
            and method_unhooked(self.store, 'symbol_mappings_snapshot', _ORIG_STORE_SYMBOL_MAPPINGS_SNAPSHOT)
        )
        cache_ver = None
        cache_key = None
        rlock = getattr(self, '_resolve_lock', None)
        if use_cache and rlock is not None:
            cache_ver = self.store.universe_resolve_version()
            if cache_ver is not None:
                i0, i1 = instruments[0], instruments[1]
                cache_key = (id(i0), id(i1))
                with rlock:
                    rc = getattr(self, '_resolve_cache', None)
                    if rc is not None:
                        entry = rc.get(cache_key)
                        if entry is not None and entry[0] == cache_ver and entry[1] is i0 and entry[2] is i1:
                            rc.move_to_end(cache_key)
                            return list(entry[3])
        explicit_catalog = catalog is not None
        if decisions is None:
            decisions = self._decisions_ro()
        if instruments[0].spec.base != instruments[1].spec.base:
            keys = {i.market.key for i in instruments}
            if catalog is None:
                if hasattr(self.store, 'mapping_snapshot'):
                    _, catalog, snap_by_base = self.store.mapping_snapshot()
                    if by_base is None:
                        by_base = snap_by_base
                else:
                    catalog = self.catalog()
            matches = self._confirmed_mappings_for(keys, catalog, exact=True, decisions=decisions)
            if len(matches) != 1:
                raise ValueError('mapping_unconfirmed')
            row = matches[0]
            factors = {leg['market_key']: leg['quantity_multiplier'] for leg in row['legs']}
            instruments = [replace(i, canonical_base=row['base'], quantity_multiplier=factors[i.market.key], mapping_id=row['id']) for i in instruments]
        elig_catalog = catalog if (explicit_catalog and by_base is None) else None
        kinds = [self.eligibility(i, catalog=elig_catalog, decisions=decisions, by_base=by_base) for i in instruments]
        if kinds[0] != kinds[1]:
            raise ValueError('category_unconfirmed')
        if cache_ver is not None and cache_key is not None and rlock is not None:
            if self.store.universe_resolve_version() == cache_ver:
                with rlock:
                    rc = getattr(self, '_resolve_cache', None)
                    if rc is None:
                        rc = self._resolve_cache = OrderedDict()
                    rc[cache_key] = (cache_ver, i0, i1, tuple(instruments))
                    rc.move_to_end(cache_key)
                    while len(rc) > 512:
                        rc.popitem(last=False)
        return instruments

    def volume_venues(self, instruments, values):
        """Count only compatible, confirmed identities in the selected market."""
        candidates = self.compatible_markets(instruments)
        if not candidates:
            return set()
        lookup = getattr(self.store, 'market_tickers', None)
        quotes = (lookup([c.market.key for c in candidates]) if lookup is not None
                  else (self.store.meta('market_tickers', {}) or {}))
        venues = set()
        for candidate in candidates:
            try:
                row = quotes[candidate.market.key]
                if 0<=self.clock()-row['at']<=300 and dec(row['volume'])>=dec(volume_floor(candidate.market.exchange, values)):
                    venues.add(candidate.market.exchange)
            except (ValueError,KeyError,TypeError):
                continue
        return venues

    def compatible_markets(self, instruments):
        anchor = instruments[0]
        decisions = self._decisions_ro()
        catalog_map = by_base = None
        if hasattr(self.store, 'mapping_snapshot'):
            _, catalog_map, by_base = self.store.mapping_snapshot()
            candidates = []
            seen = set()
            for inst in by_base.get(anchor.spec.base, ()):
                seen.add(inst.market.key)
                candidates.append(inst)
            if anchor.market.key not in seen:
                anchor_inst = catalog_map.get(anchor.market.key)
                if anchor_inst is not None:
                    seen.add(anchor_inst.market.key)
                    candidates.append(anchor_inst)
            for row in self._confirmed_mappings_for({anchor.market.key}, catalog_map, decisions=decisions):
                for leg in row['legs']:
                    other_key = leg['market_key']
                    if other_key not in seen:
                        other_inst = catalog_map.get(other_key)
                        if other_inst is not None:
                            seen.add(other_key)
                            candidates.append(other_inst)
        else:
            candidates = self.catalog().values()
        result = []
        for candidate in candidates:
            try:
                if candidate.market.key==anchor.market.key:
                    self.eligibility(candidate, decisions=decisions, by_base=by_base)
                else:
                    resolved=self.resolve((anchor,candidate), catalog=catalog_map, by_base=by_base, decisions=decisions)
                    if resolved[0].base!=anchor.base or resolved[1].base!=anchor.base:
                        continue
                result.append(candidate)
            except (ValueError,KeyError,TypeError):
                continue
        return result

    def description_catalog(self):
        decisions = self._decisions_ro()
        catalog = self.catalog()
        by_base = {}
        for instrument in catalog.values():
            by_base.setdefault(instrument.spec.base, []).append(instrument)
        return catalog, decisions, by_base, self.administrative_statuses(catalog, decisions)

    def describe(self, *, snapshot=None):
        quotes = self.store.meta('market_tickers', {})
        catalog, decisions, by_base, statuses = snapshot or self.description_catalog()
        result = {}
        for i in catalog.values():
            if (i.category=='pre_ipo' or i.rule_type in ('pre_market','rebase_contract')
                    or decisions.get(i.spec.base,{}).get('category')=='pre_ipo'
                    or alias(i.spec.base)[0] in PRE_IPO_BASES):
                continue
            decision = decisions.get(i.spec.base, {})
            row = result.setdefault(i.spec.base, dict(base=i.spec.base, status=statuses[i.spec.base], excluded=bool(decision.get('excluded')),
                category=decision.get('category', i.category), underlying_market=decision.get('underlying_market'), markets=[]))
            quote = quotes.get(i.market.key, {})
            try:
                details = self.eligibility_details(i, catalog=catalog, decisions=decisions, by_base=by_base)
                effective,market = details['category'],details['underlying_market']
                source = details['category_source']
                eligible = True
            except ValueError:
                effective,market,eligible = decision.get('category',i.category),decision.get('underlying_market'),False
                source = 'admin' if 'category' in decision else 'metadata'
            row['markets'].append(dict(market_key=i.market.key, raw_symbol=i.market.raw_symbol, exchange=i.market.exchange,
                category=i.category, rule_type=i.rule_type, trading_blocked=i.trading_blocked,
                volume_usd=quote.get('volume') if 0 <= self.clock()-quote.get('at', 0) <= 300 else None,
                volume_basis=quote.get('volume_basis'),at=quote.get('at'),selected=i.market.key in decision.get('markets', []),
                effective_category=effective,underlying_market=market,eligible=eligible,category_source=source,
                needs_classification=not eligible and not i.trading_blocked and effective not in FORBIDDEN and not decision.get('excluded',False)))
        return list(result.values())


_ORIG_UNIVERSE_ELIGIBILITY = Universe.eligibility
_ORIG_UNIVERSE_ELIGIBILITY_DETAILS = Universe.eligibility_details
_ORIG_UNIVERSE_CATALOG = Universe.catalog
_ORIG_UNIVERSE_INHERITANCE_SNAPSHOT = Universe._inheritance_snapshot
_ORIG_UNIVERSE_DECISIONS_RO = Universe._decisions_ro
_ORIG_UNIVERSE_CONFIRMED_MAPPINGS_FOR = Universe._confirmed_mappings_for
