"""192 槽 WS 差量驻留调度器：安全腿固定 + DEX/优质/探索软配额 + 防 Churn 滞回。"""
from dataclasses import dataclass
from itertools import combinations
import math

DEX_VENUES = frozenset(("aster", "hyperliquid", "lighter"))
CROSSEX_LOW_FEE_CEX = frozenset(("binance", "okx", "bybit", "gate"))
MAX_SLOTS = 192
MIN_RESIDENCY_SECONDS = 900.0
CHALLENGER_STREAK = 3
CHALLENGER_MARGIN = 1.20
ROTATION_WINDOW_SECONDS = 300.0
MAX_ROTATIONS_PER_WINDOW = 2
MAX_DEX_PEERS = 2
MAX_CEX_LEGS = 4
EXPLORE_MIN_WAIT_BONUS = 10.0


@dataclass(frozen=True, slots=True)
class ResidencyPlan:
    markets: dict
    classes: dict
    allowed_edges: frozenset
    pinned_keys: frozenset
    pinned_overflow: bool
    buckets: dict


def _safe_float(value):
    try:
        out = float(value)
        return out if math.isfinite(out) and out > 0 else 0.0
    except (TypeError, ValueError, OverflowError):
        return 0.0


def _quote_volume(quotes, key):
    return _safe_float((quotes.get(key) or {}).get("volume"))


def _quote_mid(quotes, key):
    row = quotes.get(key) or {}
    # 严禁采用 Lighter 失真的 last_trade_price 虚高价差来挤占 HL / Aster 的 WS 槽位。
    if row.get("price_basis") == "last_trade_price" or (isinstance(key, str) and key.startswith("lighter|")):
        return 0.0
    return _safe_float(row.get("mid"))


def _max_spread_bps(quotes, legs_a, legs_b=None):
    """基于批量 ticker 中间价估算组内跨所最大价差（封顶 300bp 防脏点支配）。"""
    mids_a = [_quote_mid(quotes, i.market.key) for i in legs_a]
    mids_a = [m for m in mids_a if m > 0]
    if legs_b is None:
        if len(mids_a) < 2:
            return 0.0
        lo, hi = min(mids_a), max(mids_a)
        return min(300.0, (hi / lo - 1.0) * 10000.0) if lo > 0 else 0.0
    mids_b = [_quote_mid(quotes, i.market.key) for i in legs_b]
    mids_b = [m for m in mids_b if m > 0]
    if not mids_a or not mids_b:
        return 0.0
    best = 0.0
    for ma in mids_a:
        for mb in mids_b:
            lo, hi = (ma, mb) if ma <= mb else (mb, ma)
            bps = (hi / lo - 1.0) * 10000.0
            if bps > best:
                best = bps
    return min(300.0, best)


def _select_dex_pack(group, quotes, *, max_peers=MAX_DEX_PEERS, locked_keys=None):
    by_key = {i.market.key: i for i in group}
    if locked_keys and all(k in by_key for k in locked_keys):
        locked_pack = tuple(by_key[k] for k in locked_keys)
        if (any(i.market.exchange in DEX_VENUES for i in locked_pack)
                and any(i.market.exchange not in DEX_VENUES for i in locked_pack)):
            return locked_pack
    dex_legs = [i for i in group if i.market.exchange in DEX_VENUES]
    cex_legs = [i for i in group if i.market.exchange not in DEX_VENUES]
    if not dex_legs or not cex_legs:
        return ()
    # 选定一条最优 DEX 腿（防同币多 DEX 膨胀占槽），再配至多两条高流动性低费 CEX 腿。
    dex_sorted = sorted(
        dex_legs,
        key=lambda i: (
            _max_spread_bps(quotes, [i], cex_legs),
            _quote_volume(quotes, i.market.key),
            i.market.key,
        ),
        reverse=True,
    )
    cex_sorted = sorted(
        cex_legs,
        key=lambda i: (
            _quote_volume(quotes, i.market.key) > 0,
            i.market.exchange in CROSSEX_LOW_FEE_CEX,
            _quote_volume(quotes, i.market.key),
            i.market.key,
        ),
        reverse=True,
    )
    return (dex_sorted[0],) + tuple(cex_sorted[:max_peers])


def _select_cex_pack(group, quotes, *, max_legs=MAX_CEX_LEGS, locked_keys=None):
    by_key = {i.market.key: i for i in group}
    if locked_keys and len(locked_keys) >= 2 and all(k in by_key for k in locked_keys):
        return tuple(by_key[k] for k in locked_keys)
    cex_legs = [i for i in group if i.market.exchange not in DEX_VENUES]
    if len(cex_legs) < 2:
        return ()
    cex_sorted = sorted(
        cex_legs,
        key=lambda i: (_quote_volume(quotes, i.market.key), i.market.exchange in CROSSEX_LOW_FEE_CEX, i.market.key),
        reverse=True,
    )
    return tuple(cex_sorted[:max_legs])


def _pack_score(pack, quotes, *, is_dex=False):
    vols = sorted(_quote_volume(quotes, i.market.key) for i in pack)
    weak_vol = vols[0] if vols else 0.0
    second_vol = vols[-2] if len(vols) >= 2 else weak_vol
    vol_term = math.log10(max(1.0, weak_vol if is_dex else second_vol))
    if is_dex:
        dex_legs = [i for i in pack if i.market.exchange in DEX_VENUES]
        cex_legs = [i for i in pack if i.market.exchange not in DEX_VENUES]
        spread_bps = _max_spread_bps(quotes, dex_legs, cex_legs)
    else:
        spread_bps = _max_spread_bps(quotes, pack)
    return spread_bps * 0.5 + vol_term * 2.0


def _build_allowed_edges(markets, classes):
    by_class = {}
    for key, inst in markets.items():
        cid = classes.get(key)
        if cid is not None:
            by_class.setdefault(cid, []).append(inst)
    edges = set()
    for members in by_class.values():
        for a, b in combinations(members, 2):
            if a.market.exchange != b.market.exchange:
                edges.add((a.market.key, b.market.key))
                edges.add((b.market.key, a.market.key))
    return frozenset(edges)


class ResidencyPlanner:
    """有界 192 槽调度器：安全腿固定 + 50/35/15 软配额 + 滞回防抖。"""

    def __init__(
        self,
        *,
        capacity=MAX_SLOTS,
        min_residency_seconds=MIN_RESIDENCY_SECONDS,
        challenger_streak=CHALLENGER_STREAK,
        challenger_margin=CHALLENGER_MARGIN,
        rotation_window_seconds=ROTATION_WINDOW_SECONDS,
        max_rotations_per_window=MAX_ROTATIONS_PER_WINDOW,
    ):
        self.capacity = int(capacity)
        self.min_residency_seconds = float(min_residency_seconds)
        self.challenger_streak = int(challenger_streak)
        self.challenger_margin = float(challenger_margin)
        self.rotation_window_seconds = float(rotation_window_seconds)
        self.max_rotations_per_window = int(max_rotations_per_window)
        self._resident_groups = {}     # identity -> {'entered_at': float, 'bucket': str, 'keys': tuple, 'is_dex': bool}
        self._challenger_streaks = {}  # identity -> int
        self._rotations = []           # timestamps of non-pinned evictions
        self._last_seen_in_ws = {}     # identity -> float

    def reset(self):
        self._resident_groups.clear()
        self._challenger_streaks.clear()
        self._rotations.clear()
        self._last_seen_in_ws.clear()

    def _prune_rotations(self, now):
        cutoff = now - self.rotation_window_seconds
        self._rotations = [t for t in self._rotations if t >= cutoff]

    def plan(self, eligible_groups, quotes, *, pinned_keys=(), pinned_instruments=None, now=0.0):
        self._prune_rotations(now)
        pinned_set = frozenset(pinned_keys)
        by_key = {}
        key_class = {}
        for identity, group in eligible_groups:
            for inst in group:
                by_key[inst.market.key] = inst
                key_class[inst.market.key] = identity
        if pinned_instruments:
            for key, inst in pinned_instruments.items():
                if key not in by_key:
                    by_key[key] = inst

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

        pinned_overflow = len(markets) > self.capacity
        if pinned_overflow:
            # 溢出提前返回前同样结算状态：清零所有挑战计数，并将被移出普通组记为离开时间。
            self._challenger_streaks = {}
            for ident in self._resident_groups:
                self._last_seen_in_ws[ident] = now
            self._resident_groups = {}
            return ResidencyPlan(
                markets=markets,
                classes=classes,
                allowed_edges=_build_allowed_edges(markets, classes),
                pinned_keys=frozenset(active_pinned),
                pinned_overflow=True,
                buckets={"pinned": len(markets), "dex": 0, "cex": 0, "explore": 0},
            )

        # 构建候选包：未满最小驻留期且原腿仍在场的已驻留组全局锁包预留，防止配额波动或新增 DEX 腿导致提前失锁。
        locked_residents = []
        dex_candidates = []
        cex_candidates = []
        eligible_identities = set()
        for identity, group in eligible_groups:
            group_by_key = {i.market.key: i for i in group}
            prev_res = self._resident_groups.get(identity)
            if (prev_res is not None
                    and len(prev_res["keys"]) >= 2
                    and all(k in group_by_key for k in prev_res["keys"])):
                orig_pack = tuple(group_by_key[k] for k in prev_res["keys"])
                is_dex = bool(prev_res.get("is_dex"))
                score = _pack_score(orig_pack, quotes, is_dex=is_dex)
                if now - prev_res["entered_at"] < self.min_residency_seconds:
                    locked_residents.append((identity, prev_res["bucket"], orig_pack, score, is_dex, prev_res["entered_at"]))
                elif is_dex:
                    dex_candidates.append((identity, orig_pack, score, True))
                else:
                    cex_candidates.append((identity, orig_pack, score, False))
                eligible_identities.add(identity)
                continue

            locked_keys = prev_res["keys"] if prev_res is not None else None
            dpack = _select_dex_pack(group, quotes, locked_keys=locked_keys if (prev_res and prev_res.get("is_dex")) else None)
            if len(dpack) >= 2:
                dex_candidates.append((identity, dpack, _pack_score(dpack, quotes, is_dex=True), True))
                eligible_identities.add(identity)
                continue
            cpack = _select_cex_pack(group, quotes, locked_keys=locked_keys if (prev_res and not prev_res.get("is_dex")) else None)
            if len(cpack) >= 2:
                cex_candidates.append((identity, cpack, _pack_score(cpack, quotes, is_dex=False), False))
                eligible_identities.add(identity)

        for ident in list(self._resident_groups):
            if ident not in eligible_identities:
                self._last_seen_in_ws[ident] = now
                del self._resident_groups[ident]
                self._challenger_streaks.pop(ident, None)

        has_dex = bool(dex_candidates) or any(item[4] for item in locked_residents)
        has_cex = bool(cex_candidates) or any(not item[4] for item in locked_residents)
        free_total = max(0, self.capacity - len(markets))
        target_dex = int(free_total * 0.35)
        target_cex = int(free_total * 0.50)
        if not has_cex:
            target_dex = free_total
            target_cex = 0
        elif not has_dex:
            target_cex = int(free_total * 0.85)
            target_dex = 0
        target_explore = max(0, free_total - target_dex - target_cex)

        chosen_entries = []  # list of (identity, bucket, keys, is_dex)
        chosen_identities = set()
        bucket_counts = {"pinned": len(markets), "dex": 0, "cex": 0, "explore": 0}
        # 独立规划轮次内每组最多累加一次挑战胜出；本轮未胜出者清零。
        round_won_challengers = set()
        round_promoted_challengers = set()

        def marginal_cost(pack, extra_existing=None):
            existing = markets if extra_existing is None else (markets.keys() | extra_existing)
            return sum(1 for i in pack if i.market.key not in existing)

        def add_pack(identity, pack, bucket, is_dex):
            if identity in chosen_identities:
                return False
            cost = marginal_cost(pack)
            if len(markets) + cost > self.capacity:
                return False
            for inst in pack:
                k = inst.market.key
                if k not in markets:
                    markets[k] = inst
                classes[k] = identity
            chosen_entries.append((identity, bucket, tuple(i.market.key for i in pack), is_dex))
            chosen_identities.add(identity)
            bucket_counts[bucket] += cost
            return True

        # 1) 全局预留所有仍合格的已驻留组（未满 15m 锁定原包优先，满 15m 成熟驻留组次之），
        # 任何新挑战者都绝不可借跨桶配额绕过滞回/连胜/轮换窗口直接挤掉现有驻留组。
        locked_residents.sort(key=lambda item: (item[5], -item[3], item[0]))
        for identity, bucket, pack, _, is_dex, _ in locked_residents:
            add_pack(identity, pack, bucket if bucket in ("dex", "cex", "explore") else ("dex" if is_dex else "cex"), is_dex)

        # 构建成熟驻留组（可被挑战但先保留在位）与挑战者列表。
        mature_residents = []  # list of [identity, bucket, pack, score, is_dex]
        dex_challengers = []
        cex_challengers = []
        for identity, pack, score, is_dex in dex_candidates + cex_candidates:
            if identity in chosen_identities:
                continue
            prev_res = self._resident_groups.get(identity)
            if prev_res is not None:
                bname = prev_res["bucket"] if prev_res["bucket"] in ("dex", "cex", "explore") else ("dex" if is_dex else "cex")
                mature_residents.append((identity, bname, pack, score, is_dex))
            elif is_dex:
                dex_challengers.append((identity, pack, score, True))
            else:
                cex_challengers.append((identity, pack, score, False))

        # 成熟驻留组按得分优先保位（不超出总容量）。
        mature_residents.sort(key=lambda x: (x[3], x[0]), reverse=True)
        kept_mature = []  # mutable list of (identity, bucket, pack, score, is_dex)
        for item in mature_residents:
            identity, bname, pack, score, is_dex = item
            if add_pack(identity, pack, bname, is_dex):
                kept_mature.append(item)

        # 2) 先按 35/50/15 软配额填充真正空闲的剩余槽位（无需驱逐，不触发滞回）。
        def fill_free_bucket(challengers, bucket_name, slot_cap):
            if slot_cap <= 0 or not challengers:
                return
            used = 0
            for identity, pack, _, is_dex in sorted(challengers, key=lambda x: (x[2], x[0]), reverse=True):
                if identity in chosen_identities:
                    continue
                cost = marginal_cost(pack)
                if used + cost <= slot_cap and len(markets) + cost <= self.capacity:
                    target_bucket = ("dex" if is_dex else "cex") if bucket_name == "overflow" else bucket_name
                    if add_pack(identity, pack, target_bucket, is_dex):
                        used += cost
                        round_promoted_challengers.add(identity)

        fill_free_bucket(dex_challengers, "dex", max(0, target_dex - bucket_counts["dex"]))
        fill_free_bucket(cex_challengers, "cex", max(0, target_cex - bucket_counts["cex"]))
        explore_free = []
        for identity, pack, base_score, is_dex in dex_challengers + cex_challengers:
            if identity in chosen_identities:
                continue
            last_seen = self._last_seen_in_ws.get(identity)
            wait_bonus = EXPLORE_MIN_WAIT_BONUS if last_seen is None else min(
                EXPLORE_MIN_WAIT_BONUS, max(0.0, (now - last_seen) / 3600.0)
            )
            explore_free.append((identity, pack, base_score + wait_bonus, is_dex))
        fill_free_bucket(explore_free, "explore", max(0, target_explore - bucket_counts["explore"]))
        if len(markets) < self.capacity:
            fill_free_bucket(dex_challengers + cex_challengers, "overflow", self.capacity - len(markets))

        # 3) 全局滞回挑战替换：仅对已满 15m 的成熟驻留组，逐个检验得分边际、3 轮连胜、5m 轮换上限与净槽位容量。
        rotations_left = max(0, self.max_rotations_per_window - len(self._rotations))
        if rotations_left > 0 and kept_mature:
            # 将未入场的挑战者按对应桶顺序聚合（每个 identity 至多挑战 1 次）。
            remaining_chals = []
            for identity, pack, score, is_dex in sorted(dex_challengers, key=lambda x: (x[2], x[0]), reverse=True):
                if identity not in chosen_identities:
                    remaining_chals.append((identity, "dex", pack, score, is_dex))
            for identity, pack, score, is_dex in sorted(cex_challengers, key=lambda x: (x[2], x[0]), reverse=True):
                if identity not in chosen_identities:
                    remaining_chals.append((identity, "cex", pack, score, is_dex))

            # 重建可变集合以精确核算换出某成熟组后剩余总占用（包含 pinned + locked + 其余已选）。
            fixed_entries = [e for e in chosen_entries if e[0] not in {m[0] for m in kept_mature}]
            active_mature = list(kept_mature)  # (identity, bucket, pack, score, is_dex)
            swapped = False
            for cident, cbucket, cpack, cscore, cis_dex in remaining_chals:
                if cident in round_won_challengers or cident in chosen_identities:
                    continue
                # 若上一轮替换已释放出足够净空槽，直接接纳当前挑战者而不再驱逐其他成熟组。
                base_keys = set(active_pinned)
                for _, _, fkeys, _ in fixed_entries:
                    base_keys.update(fkeys)
                for _, _, mpack, _, _ in active_mature:
                    for inst in mpack:
                        base_keys.add(inst.market.key)
                if len(base_keys | {inst.market.key for inst in cpack}) <= self.capacity:
                    fixed_entries.append((cident, cbucket, tuple(i.market.key for i in cpack), cis_dex))
                    round_promoted_challengers.add(cident)
                    swapped = True
                    continue
                if rotations_left <= 0:
                    continue
                # 查找最弱且满足 1.20x 边际与净槽位合法的成熟驻留组
                ordered_victims = sorted(range(len(active_mature)), key=lambda i: (active_mature[i][3], active_mature[i][0]))
                evict_pos = None
                for idx in ordered_victims:
                    vident, _, vpack, vscore, _ = active_mature[idx]
                    res_meta = self._resident_groups.get(vident)
                    if res_meta is None or now - res_meta["entered_at"] < self.min_residency_seconds:
                        continue
                    threshold = max(vscore * self.challenger_margin, vscore + 1.0)
                    if cscore < threshold:
                        continue
                    trial_keys = set(active_pinned)
                    for _, _, fkeys, _ in fixed_entries:
                        trial_keys.update(fkeys)
                    for j, (_, _, mpack, _, _) in enumerate(active_mature):
                        if j != idx:
                            for inst in mpack:
                                trial_keys.add(inst.market.key)
                    for inst in cpack:
                        trial_keys.add(inst.market.key)
                    if len(trial_keys) <= self.capacity:
                        evict_pos = idx
                        break
                if evict_pos is None:
                    continue
                round_won_challengers.add(cident)
                next_streak = self._challenger_streaks.get(cident, 0) + 1
                if next_streak >= self.challenger_streak:
                    active_mature.pop(evict_pos)
                    fixed_entries.append((cident, cbucket, tuple(i.market.key for i in cpack), cis_dex))
                    self._rotations.append(now)
                    rotations_left -= 1
                    round_promoted_challengers.add(cident)
                    swapped = True

            # 若发生替换或空槽接纳，按最终集合原子重建 markets / classes / chosen_entries / bucket_counts。
            if swapped:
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
                bucket_counts = {"pinned": len(markets), "dex": 0, "cex": 0, "explore": 0}
                for identity, bucket, keys, is_dex in fixed_entries:
                    pack = tuple(by_key[k] for k in keys if k in by_key)
                    add_pack(identity, pack, bucket, is_dex)
                for identity, bucket, pack, _, is_dex in active_mature:
                    add_pack(identity, pack, bucket, is_dex)

        # 统一结算本轮挑战计数：未在本轮胜出者全部清零；已晋升者清除计数。
        new_streaks = {}
        for ident in round_won_challengers:
            if ident not in chosen_identities and ident not in round_promoted_challengers and ident in eligible_identities:
                new_streaks[ident] = self._challenger_streaks.get(ident, 0) + 1
        self._challenger_streaks = new_streaks

        new_residents = {}
        for identity, bucket, keys, is_dex in chosen_entries:
            prev = self._resident_groups.get(identity)
            entered_at = prev["entered_at"] if prev is not None else now
            new_residents[identity] = {"entered_at": entered_at, "bucket": bucket, "keys": keys, "is_dex": is_dex}
            self._last_seen_in_ws[identity] = now
        for ident in set(self._resident_groups) - set(new_residents):
            self._last_seen_in_ws[ident] = now
        self._resident_groups = new_residents

        return ResidencyPlan(
            markets=markets,
            classes=classes,
            allowed_edges=_build_allowed_edges(markets, classes),
            pinned_keys=frozenset(active_pinned),
            pinned_overflow=False,
            buckets=bucket_counts,
        )
