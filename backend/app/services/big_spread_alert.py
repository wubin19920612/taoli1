"""Independent fast alert eligibility; AlertRule is only the delivery envelope."""

import logging
from datetime import UTC, datetime, timedelta
from math import isfinite

from app.models.alert import AlertRule
from app.models.opportunity import Opportunity
from app.models.settings import (
    RiskSettings,
    effective_leg_hl_dex,
    exchange_rule_matches,
    normalize_mute_symbol,
    venues_match_any,
)
from app.services.alert_delivery_store import AlertDeliveryState
from app.services.alert_engine import EPSILON, AlertEngine, AlertMatch
from app.services.alert_metrics import observe_alert_metrics
from app.services.data_filters import ignored_exchange_set, symbol_is_excluded
from app.services.instrument_spreads import is_price_scale_anomaly
from app.services.risk_labels import known_volume_24h_usdt

BIG_SPREAD_RULE_ID = "big_spread"
MAX_BIG_SPREAD_KEYS = 5000
SYMBOL_KEY_PREFIX = f"{BIG_SPREAD_RULE_ID}:symbol:"
logger = logging.getLogger(__name__)


def symbol_delivery_key(symbol: str) -> str:
    return f"{SYMBOL_KEY_PREFIX}{normalize_mute_symbol(symbol)}"


def delivery_rule(rules: list[AlertRule], settings: RiskSettings) -> AlertRule:
    active = [rule for rule in rules if rule.enabled]
    return AlertRule(
        id=BIG_SPREAD_RULE_ID, name="大价差提醒",
        types=sorted({kind for rule in active for kind in rule.types}) if active else ["FF"],
        exclude_exchanges=sorted({ex.lower() for rule in active for ex in rule.exclude_exchanges}),
        min_volume_24h_usdt=min((r.min_volume_24h_usdt for r in active), default=100_000),
        # With multiple rules, use the strictest freshness boundary.
        max_data_age_seconds=min((r.max_data_age_seconds for r in active), default=600),
        min_open_spread_pct=settings.big_spread_alert_pct,
        favorable_funding_open_spread_pct=None,
        consecutive_hits=settings.big_spread_alert_hits,
        cooldown_seconds=settings.big_spread_alert_cooldown_seconds,
        excluded_risk_labels=[], suppress_sf_negative_funding=False,
        severity="warning",
    )


def route_is_muted(
    symbol: str,
    buy_exchange: str,
    sell_exchange: str,
    settings: RiskSettings,
    now: datetime,
    *,
    buy_hl_dex: str | None = None,
    sell_hl_dex: str | None = None,
    buy_raw_symbol: str | None = None,
    sell_raw_symbol: str | None = None,
) -> bool:
    buy, sell = buy_exchange.strip().lower(), sell_exchange.strip().lower()
    buy_dex = effective_leg_hl_dex(buy, buy_hl_dex, buy_raw_symbol)
    sell_dex = effective_leg_hl_dex(sell, sell_hl_dex, sell_raw_symbol)
    if settings.triage_muted_exchanges:
        muted_ex = {ex.strip().lower() for ex in settings.triage_muted_exchanges if ex and ex.strip()}
        if venues_match_any(muted_ex, buy, buy_dex) or venues_match_any(muted_ex, sell, sell_dex):
            return True
    norm_symbol = normalize_mute_symbol(symbol)
    for mute in settings.big_spread_alert_mutes:
        if normalize_mute_symbol(mute.symbol) != norm_symbol or not mute.is_active(now):
            continue

        def matches(first_ex: str, first_dex: str | None, second_ex: str, second_dex: str | None) -> bool:
            return exchange_rule_matches(mute.buy_exchange, first_ex, first_dex) and exchange_rule_matches(
                mute.sell_exchange, second_ex, second_dex
            )

        if matches(buy, buy_dex, sell, sell_dex) or (
            mute.both_directions and matches(sell, sell_dex, buy, buy_dex)
        ):
            return True
    return False


def matching_exchange_symbol_mutes(
    symbol: str,
    buy_exchange: str,
    sell_exchange: str,
    settings: RiskSettings,
    now: datetime,
    *,
    buy_hl_dex: str | None = None,
    sell_hl_dex: str | None = None,
    buy_raw_symbol: str | None = None,
    sell_raw_symbol: str | None = None,
) -> list[str]:
    """返回命中当前路线的「单交易所/子DEX + 单标的」屏蔽键列表（升序去重）。"""
    buy, sell = buy_exchange.strip().lower(), sell_exchange.strip().lower()
    buy_dex = effective_leg_hl_dex(buy, buy_hl_dex, buy_raw_symbol)
    sell_dex = effective_leg_hl_dex(sell, sell_hl_dex, sell_raw_symbol)
    norm_symbol = normalize_mute_symbol(symbol)
    hit: set[str] = set()
    for mute in settings.big_spread_alert_mutes:
        if normalize_mute_symbol(mute.symbol) != norm_symbol or not mute.is_active(now):
            continue
        if (mute.buy_exchange == "*") == (mute.sell_exchange == "*"):
            continue
        direct = exchange_rule_matches(mute.buy_exchange, buy, buy_dex) and exchange_rule_matches(
            mute.sell_exchange, sell, sell_dex
        )
        reverse = (
            mute.both_directions
            and exchange_rule_matches(mute.buy_exchange, sell, sell_dex)
            and exchange_rule_matches(mute.sell_exchange, buy, buy_dex)
        )
        if direct or reverse:
            ex = mute.sell_exchange if mute.buy_exchange == "*" else mute.buy_exchange
            if ex and ex != "*":
                hit.add(ex)
    return sorted(hit)


def big_spread_is_muted(opportunity: Opportunity, settings: RiskSettings, now: datetime) -> bool:
    return route_is_muted(
        opportunity.symbol,
        opportunity.buy_exchange,
        opportunity.sell_exchange,
        settings,
        now,
        buy_hl_dex=opportunity.buy_dex,
        sell_hl_dex=opportunity.sell_dex,
        buy_raw_symbol=opportunity.buy_raw_symbol,
        sell_raw_symbol=opportunity.sell_raw_symbol,
    )


def big_spread_eligible(
    opportunity: Opportunity, rule: AlertRule, settings: RiskSettings, now: datetime,
) -> bool:
    if not settings.big_spread_alert_enabled or big_spread_is_muted(opportunity, settings, now):
        return False
    # #T055: 归一化价格比 >= 2.0× 的未核验量级/面值异常绝不推送大价差提醒
    if is_price_scale_anomaly(
        opportunity.buy_bid,
        opportunity.buy_ask,
        opportunity.sell_bid,
        opportunity.sell_ask,
    )[0]:
        return False
    if opportunity.identity_enforced and (
        opportunity.validation is None
        or not opportunity.validation.capabilities.strategy_alert
        or opportunity.validation.expires_at <= now
    ):
        return False
    if opportunity.type not in rule.types or symbol_is_excluded(opportunity.symbol, settings):
        return False
    excluded = ignored_exchange_set(settings) | set(rule.exclude_exchanges)
    if {opportunity.buy_exchange.lower(), opportunity.sell_exchange.lower()} & excluded:
        return False
    volume = known_volume_24h_usdt(opportunity)
    return (
        isfinite(opportunity.open_spread_pct)
        and opportunity.open_spread_pct + EPSILON >= settings.big_spread_alert_pct
        and volume is not None and isfinite(volume) and volume >= rule.min_volume_24h_usdt
        and (now - opportunity.last_seen_at).total_seconds() <= rule.max_data_age_seconds
    )


class BigSpreadAlertEngine(AlertEngine):
    """Delivery retries share the normal engine; hit and escalation state is bounded."""

    def __init__(self) -> None:
        super().__init__()
        self._last_spread: dict[str, float] = {}
        self._seen: dict[str, datetime] = {}
        self._active: set[str] = set()
        self._capacity_warning_logged = False
        self._symbol_last_sent: dict[str, datetime] = {}
        self._symbol_last_spread: dict[str, float] = {}
        self._symbol_cooldown_seconds = RiskSettings().big_spread_alert_symbol_cooldown_seconds

    def restore(self, states, now):
        symbol_states = [state for state in states if state.key.startswith(SYMBOL_KEY_PREFIX)]
        states = [state for state in states if not state.key.startswith(SYMBOL_KEY_PREFIX)]
        self._symbol_last_sent = {
            state.key: state.pending_since or state.last_sent_at
            for state in symbol_states if state.pending_since or state.last_sent_at
        }
        self._symbol_last_spread.clear()
        self._last_spread.clear()
        self._active.clear()
        self._capacity_warning_logged = False
        self._seen = {state.key: now for state in states}
        unknown = super().restore(states, now)
        # Settings have not loaded yet: preserve the longest supported cooldown.
        self._prune(now, 604800)
        self._prune_symbols(now, 604800)
        unknown += [state.key for state in symbol_states if state.pending_since is not None]
        return unknown

    def export_state(self, key: str) -> AlertDeliveryState:
        if key.startswith(SYMBOL_KEY_PREFIX):
            return AlertDeliveryState(key=key, last_sent_at=self._symbol_last_sent.get(key))
        return super().export_state(key)

    def _prune_symbols(self, now: datetime, cooldown: int) -> None:
        for key, sent_at in list(self._symbol_last_sent.items()):
            if (now - sent_at).total_seconds() >= cooldown:
                self._symbol_last_sent.pop(key, None)
                self._symbol_last_spread.pop(key, None)

    def _prune(self, now: datetime, cooldown: int, *, reserve: int = 0) -> None:
        cutoff = now - timedelta(seconds=max(cooldown, 3600))
        removable = {
            key for key in self._seen
            if key not in self._active
            and (key not in self._last_sent
                 or (now - self._last_sent[key]).total_seconds() >= cooldown)
            and self._retry_after.get(key, now) <= now
        }
        expired = {key for key in removable if self._seen[key] < cutoff}
        overflow = len(self._seen) - len(expired) - MAX_BIG_SPREAD_KEYS + reserve
        if overflow > 0:
            expired.update(sorted(removable - expired, key=self._seen.__getitem__)[:overflow])
        for key in expired:
            for state in (self._seen, self._hits, self._observations, self._last_sent,
                          self._last_spread, self._retry_after, self._retry_attempts):
                state.pop(key, None)

    def evaluate(self, opportunities, rules, now=None, risk_settings=None) -> list[AlertMatch]:
        current = now or datetime.now(UTC)
        settings = risk_settings or RiskSettings()
        self._symbol_cooldown_seconds = settings.big_spread_alert_symbol_cooldown_seconds
        self._prune_symbols(current, self._symbol_cooldown_seconds)
        rule = delivery_rule(rules, settings)
        candidates = {}
        for item in opportunities:
            if big_spread_eligible(item, rule, settings, current):
                candidates.setdefault(f"{BIG_SPREAD_RULE_ID}:{item.id}", item)
        self._active = self._seen.keys() & candidates.keys()
        self._prune(current, rule.cooldown_seconds)
        active = set()
        matches = []
        matched_symbols: set[str] = set()
        reserved_symbols = set(self._symbol_last_sent)
        for key, item in candidates.items():
            if key not in self._seen:
                if len(self._seen) >= MAX_BIG_SPREAD_KEYS:
                    self._prune(current, rule.cooldown_seconds, reserve=1)
                if len(self._seen) >= MAX_BIG_SPREAD_KEYS:
                    if not self._capacity_warning_logged:
                        logger.warning("big spread alert capacity reached; new keys paused to preserve cooldowns")
                        self._capacity_warning_logged = True
                    continue
                self._capacity_warning_logged = False
            active.add(key)
            self._active.add(key)
            self._seen[key] = current
            count = min(self._hits.get(key, (0, current))[0] + 1, rule.consecutive_hits)
            self._hits[key] = (count, current)
            if count < rule.consecutive_hits:
                continue
            last_sent = self._last_sent.get(key)
            if last_sent is not None and (current - last_sent).total_seconds() < rule.cooldown_seconds:
                last_spread = self._last_spread.get(key)
                # Restored cooldowns have no price baseline: wait out the cooldown.
                if last_spread is None or item.open_spread_pct + EPSILON < last_spread * 1.5:
                    continue
            retry_after = self._retry_after.get(key)
            if retry_after is not None and current < retry_after:
                continue
            if self._symbol_cooldown_seconds > 0:
                symbol_key = symbol_delivery_key(item.symbol)
                if symbol_key in matched_symbols:
                    continue
                if symbol_key in self._symbol_last_sent:
                    baseline = self._symbol_last_spread.get(symbol_key)
                    if baseline is None or item.open_spread_pct + EPSILON < baseline * 2:
                        continue
                elif len(reserved_symbols) >= MAX_BIG_SPREAD_KEYS:
                    # Preserve live cooldowns rather than evicting them to admit new symbols.
                    continue
                matched_symbols.add(symbol_key)
                reserved_symbols.add(symbol_key)
            matches.append(AlertMatch(rule, item, [observe_alert_metrics(item, current)]))
        for key in list(self._hits):
            if key not in active:
                self._hits.pop(key, None)
        self._prune(current, rule.cooldown_seconds)
        return [match for match in matches if f"{BIG_SPREAD_RULE_ID}:{match.opportunity.id}" in self._seen]

    def record_delivery_result(self, match, status, now=None) -> None:
        current = now or datetime.now(UTC)
        super().record_delivery_result(match, status, now=current)
        key = f"{BIG_SPREAD_RULE_ID}:{match.opportunity.id}"
        self._seen[key] = current
        if status == "sent":
            self._last_spread[key] = match.opportunity.open_spread_pct
            if self._symbol_cooldown_seconds > 0:
                symbol_key = symbol_delivery_key(match.opportunity.symbol)
                self._symbol_last_sent[symbol_key] = current
                self._symbol_last_spread[symbol_key] = match.opportunity.open_spread_pct
        self._prune(current, match.rule.cooldown_seconds)
        self._prune_symbols(current, self._symbol_cooldown_seconds)
