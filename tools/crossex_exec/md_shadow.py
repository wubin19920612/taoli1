"""Shadow Sentinel same-source byte Tee (MVP-1 G1) and WS dual-run parity comparator (MVP-2 G2)."""

from collections import Counter, OrderedDict, deque
import math
import threading
import time

from . import _md_layout as L
from .md_link import MdLink, encode_frame, encode_json_frame, encode_tee_payload
from .md_sentinel import (
    build_sentinel_baseline_chunks,
    build_sentinel_catalog_chunks,
    build_sentinel_hotparams,
    secs_to_ns,
)
from .sentinel import OpenGateSnapshot, SentinelHint, SentinelPlan


_MAX_PENDING_ROUNDS = 32


class ShadowSentinelTee:
    """在 shadow 模式下把 Python 原生 Sentinel 抓到的原始 ticker 字节零额外公网请求地 Tee 至 Rust 对比对账。"""

    def __init__(
        self,
        link: MdLink,
        *,
        trigger_rpm: float = 60.0,
        interval_s: float = 1.0,
        tee_enabled: bool = True,
    ):
        self._link = link
        self._trigger_rpm = float(trigger_rpm)
        self._interval_s = float(interval_s)
        self._tee_enabled = bool(tee_enabled)
        self._lock = threading.Lock()
        self._send_lock = threading.Lock()
        self._plan: SentinelPlan | None = None
        self._gate = OpenGateSnapshot(False, -1, 0.0)
        self._paused = True
        self._prewarm_enabled = True
        self._control_revision = 0
        self._sync_id = 0
        self._round_id = 0
        self._last_catalog_ref = None
        self._last_baseline_ref = None
        self._pending: OrderedDict[int, dict] = OrderedDict()
        self._metrics = Counter()
        self._max_bps_diff = 0.0
        self._last_mismatch: dict | None = None

        self._link.register_lifecycle(
            on_connect=self._on_connect,
            on_disconnect=self._on_disconnect,
        )
        self._link.set_handlers(on_sentinel_tee_result=self._on_tee_result)

    def close(self) -> None:
        """销毁或重建 shadow 代理前注销 MdLink 生命周期回调，防止旧实例重连重放过期计划。"""
        self._link.unregister_lifecycle(
            on_connect=self._on_connect,
            on_disconnect=self._on_disconnect,
        )
        with self._lock:
            self._pending.clear()

    def publish_plan(self, plan: SentinelPlan) -> None:
        with self._lock:
            if self._plan is not None and plan.plan_gen <= self._plan.plan_gen:
                return
            self._plan = plan
            self._control_revision += 1
        self._sync_to_sidecar(force_full=False)

    def publish_open_gate(self, gate: OpenGateSnapshot) -> None:
        changed = False
        with self._lock:
            if (gate.gen, gate.ts) < (self._gate.gen, self._gate.ts):
                return
            if gate.gen != self._gate.gen or gate.allowed != self._gate.allowed:
                self._control_revision += 1
                changed = True
            self._gate = gate
        if changed:
            self._send_hotparams()

    def configure_polling(self, *, interval_s=None, paused=None, prewarm_enabled=None) -> None:
        changed = False
        with self._lock:
            if interval_s is not None and math.isfinite(interval_s) and interval_s > 0:
                new_interval = float(interval_s)
                if new_interval != self._interval_s:
                    self._interval_s = new_interval
                    changed = True
            if paused is not None:
                new_paused = bool(paused)
                if new_paused != self._paused:
                    self._control_revision += 1
                    self._paused = new_paused
                    changed = True
            if prewarm_enabled is not None:
                new_prewarm = bool(prewarm_enabled)
                if new_prewarm != self._prewarm_enabled:
                    self._prewarm_enabled = new_prewarm
                    changed = True
        if changed:
            self._send_hotparams()

    def record_reject(self, buy_key: str, sell_key: str, now_mono: float) -> None:
        if not self._link.connected:
            return
        now_ns = secs_to_ns(float(now_mono)) if math.isfinite(now_mono) else 0
        self._link.send_json(
            L.MSG_SENTINEL_RECORD_REJECT,
            dict(buy_key=buy_key, sell_key=sell_key, now_mono_ns=now_ns),
            urgent=True,
        )

    def on_poll_round(
        self,
        plan: SentinelPlan,
        venue_payloads: list[tuple[str, bytes | None, float, float]],
        scan_wall: float,
        scan_mono: float,
        py_hints: list[SentinelHint],
        py_prewarm: list[str],
    ) -> int | None:
        """由 Python 原生 Sentinel 在每轮 _poll_once 结束后非阻塞回调，发送同源字节帧至 Rust。"""
        if not self._tee_enabled or not self._link.connected:
            with self._lock:
                self._metrics['tee_skipped_disconnected'] += 1
            return None
        with self._lock:
            self._round_id = (self._round_id + 1) & 0xFFFFFFFF
            if self._round_id == 0:
                self._round_id = 1
            rid = self._round_id
            ctrl_rev = self._control_revision
            self._pending[rid] = dict(
                plan_gen=int(plan.plan_gen),
                control_revision=ctrl_rev,
                py_hints=tuple(py_hints),
                py_prewarm=tuple(py_prewarm),
                excluded=plan.excluded_exchanges,
                cooldowns=plan.cooldown_keys,
            )
            while len(self._pending) > _MAX_PENDING_ROUNDS:
                self._pending.popitem(last=False)
                self._metrics['pending_evicted'] += 1
            self._metrics['tee_rounds_sent'] += 1

        frames: list[bytes] = []
        for i, (ex, raw_bytes, recv_wall, recv_mono) in enumerate(venue_payloads):
            vid = L.VENUE_NAME_TO_ID.get(ex)
            if vid is None:
                continue
            flags = L.TEE_FLAG_RESET_ROUND if i == 0 else 0
            if raw_bytes is None:
                flags |= L.TEE_FLAG_UNAVAILABLE
                body = b''
            else:
                body = raw_bytes
            payload = encode_tee_payload(
                recv_wall_ns=secs_to_ns(recv_wall),
                recv_mono_ns=secs_to_ns(recv_mono),
                round_id=rid,
                venue_id=vid,
                tee_flags=flags,
                raw_bytes=body,
            )
            frames.append(encode_frame(L.MSG_SHADOW_TICKER_TEE, payload, flags=L.FLAG_SHADOW, seq_or_req_id=rid))

        commit_flags = L.TEE_FLAG_ROUND_END | (L.TEE_FLAG_RESET_ROUND if not frames else 0)
        commit_payload = encode_tee_payload(
            recv_wall_ns=secs_to_ns(scan_wall),
            recv_mono_ns=secs_to_ns(scan_mono),
            round_id=rid,
            venue_id=L.VENUE_ROUND_COMMIT,
            tee_flags=commit_flags,
            raw_bytes=b'',
        )
        frames.append(encode_frame(L.MSG_SHADOW_TICKER_TEE, commit_payload, flags=L.FLAG_SHADOW, seq_or_req_id=rid))

        # 整轮原子入队，防止队列满时单帧丢弃撕裂单轮多所数据。
        ok = self._link.enqueue_batch(frames, urgent=False)
        if not ok:
            with self._lock:
                self._pending.pop(rid, None)
                self._metrics['tee_send_failed'] += 1
            return None
        return rid

    def _on_tee_result(self, msg: dict) -> None:
        rid = msg.get('round_id')
        with self._lock:
            expected = self._pending.pop(rid, None)
            if expected is None:
                self._metrics['orphan_tee_results'] += 1
                return
            # 若 P0 计划/门禁刷新插队先于本轮 P1 Tee 到达 Rust，跳过比对记为 race 而非伪差异。
            if (msg.get('plan_gen') != expected['plan_gen']
                    or ('control_revision' in msg and msg.get('control_revision') != expected['control_revision'])):
                self._metrics['rounds_skipped_plan_race'] += 1
                return
            self._metrics['rounds_compared'] += 1

            py_hints: tuple[SentinelHint, ...] = expected['py_hints']
            py_prewarm: tuple[str, ...] = expected['py_prewarm']
            excluded = expected['excluded']
            cooldowns = expected['cooldowns']
            rust_hints = msg.get('hints') or []
            rust_prewarm = msg.get('prewarm_keys') or []

            # 防御性检查：排除所与冷却键绝不得泄漏
            for rh in rust_hints:
                bk = rh.get('buy_key', '')
                sk = rh.get('sell_key', '')
                b_ex = bk.split('|', 1)[0] if isinstance(bk, str) else ''
                s_ex = sk.split('|', 1)[0] if isinstance(sk, str) else ''
                if b_ex in excluded or s_ex in excluded or bk in cooldowns or sk in cooldowns:
                    self._metrics['excluded_or_cooldown_leaks'] += 1

            hint_mismatch = len(py_hints) != len(rust_hints)
            side_mode_mismatch = False
            round_max_diff = 0.0
            if not hint_mismatch:
                for ph, rh in zip(py_hints, rust_hints):
                    if (ph.buy_key != rh.get('buy_key')
                            or ph.sell_key != rh.get('sell_key')
                            or ph.base != rh.get('base')):
                        hint_mismatch = True
                    if ph.side_mode != rh.get('side_mode'):
                        side_mode_mismatch = True
                    diff = abs(ph.est_net_bps - float(rh.get('est_net_bps', float('nan'))))
                    if not math.isfinite(diff):
                        hint_mismatch = True
                    else:
                        if diff > round_max_diff:
                            round_max_diff = diff
                        if diff > self._max_bps_diff:
                            self._max_bps_diff = diff
                        if diff > 1e-9:
                            hint_mismatch = True

            prewarm_mismatch = set(py_prewarm) != set(rust_prewarm)
            if hint_mismatch:
                self._metrics['hint_mismatches'] += 1
            if side_mode_mismatch:
                self._metrics['side_mode_mismatches'] += 1
            if prewarm_mismatch:
                self._metrics['prewarm_mismatches'] += 1
            if not hint_mismatch and not side_mode_mismatch and not prewarm_mismatch:
                self._metrics['rounds_exact_match'] += 1
            else:
                self._last_mismatch = dict(
                    round_id=rid,
                    py_count=len(py_hints),
                    rust_count=len(rust_hints),
                    side_mode_mismatch=side_mode_mismatch,
                    prewarm_mismatch=prewarm_mismatch,
                    round_max_bps_diff=round_max_diff,
                )

    def _on_connect(self, _session_gen: int, _welcome: dict) -> None:
        self._sync_to_sidecar(force_full=True)

    def _on_disconnect(self, _session_gen: int, _reason: str) -> None:
        with self._lock:
            self._pending.clear()
            self._last_catalog_ref = None
            self._last_baseline_ref = None

    def _sync_to_sidecar(self, *, force_full: bool) -> None:
        with self._send_lock:
            if not self._link.connected:
                return
            with self._lock:
                plan = self._plan
                gate = self._gate
                paused = self._paused
                interval_s = self._interval_s
                prewarm_enabled = self._prewarm_enabled
                trigger_rpm = self._trigger_rpm
                tee_mode = self._tee_enabled
                ctrl_rev = self._control_revision
                self._sync_id += 1
                sync_id = self._sync_id
                cat_ref = (id(plan.instruments_by_key), id(plan.volumes_by_key)) if plan is not None else None
                bs_ref = id(plan.baseline_states) if plan is not None else None
                send_cat = plan is not None and (force_full or cat_ref != self._last_catalog_ref)
                send_bs = plan is not None and (force_full or bs_ref != self._last_baseline_ref)

            frames: list[bytes] = []
            if plan is not None and send_cat:
                for chunk in build_sentinel_catalog_chunks(plan, sync_id):
                    frames.append(encode_json_frame(
                        L.MSG_SENTINEL_CATALOG, chunk, flags=L.FLAG_URGENT, seq_or_req_id=self._link.next_req_id(),
                    ))
            if plan is not None and send_bs:
                for chunk in build_sentinel_baseline_chunks(plan, sync_id):
                    frames.append(encode_json_frame(
                        L.MSG_SENTINEL_BASELINE, chunk, flags=L.FLAG_URGENT, seq_or_req_id=self._link.next_req_id(),
                    ))
            hot = build_sentinel_hotparams(
                plan,
                gate=gate,
                paused=paused,
                interval_s=interval_s,
                prewarm_enabled=prewarm_enabled,
                trigger_rpm=trigger_rpm,
                tee_mode=tee_mode,
                control_revision=ctrl_rev,
            )
            frames.append(encode_json_frame(
                L.MSG_SENTINEL_HOTPARAMS, hot, flags=L.FLAG_URGENT, seq_or_req_id=self._link.next_req_id(),
            ))
            ok = self._link.enqueue_batch(frames, urgent=True)
            with self._lock:
                if ok:
                    if send_cat:
                        self._last_catalog_ref = cat_ref
                    if send_bs:
                        self._last_baseline_ref = bs_ref
                else:
                    self._last_catalog_ref = None
                    self._last_baseline_ref = None

    def _send_hotparams(self) -> None:
        with self._send_lock:
            if not self._link.connected:
                return
            with self._lock:
                hot = build_sentinel_hotparams(
                    self._plan,
                    gate=self._gate,
                    paused=self._paused,
                    interval_s=self._interval_s,
                    prewarm_enabled=self._prewarm_enabled,
                    trigger_rpm=self._trigger_rpm,
                    tee_mode=self._tee_enabled,
                    control_revision=self._control_revision,
                )
            self._link.send_json(L.MSG_SENTINEL_HOTPARAMS, hot, urgent=True)

    def snapshot_metrics(self) -> dict:
        with self._lock:
            return dict(
                self._metrics,
                tee_enabled=self._tee_enabled,
                pending_rounds=len(self._pending),
                max_bps_diff=self._max_bps_diff,
                last_mismatch=self._last_mismatch,
            )


def _quantiles_ms(samples: deque[float]) -> dict:
    vals = sorted(samples)
    if not vals:
        return dict(count=0, p50=0.0, p95=0.0, p99=0.0, max=0.0)
    n = len(vals)
    return dict(
        count=n,
        p50=round(vals[(n - 1) // 2], 4),
        p95=round(vals[(95 * n - 1) // 100], 4),
        p99=round(vals[(99 * n - 1) // 100], 4),
        max=round(vals[-1], 4),
    )


def _exact_levels_match(lhs_levels: tuple, rhs_levels: tuple) -> bool:
    if len(lhs_levels) != len(rhs_levels):
        return False
    for (lp, lq), (rp, rq) in zip(lhs_levels, rhs_levels):
        if lp.as_tuple() != rp.as_tuple() or lq.as_tuple() != rq.as_tuple():
            return False
    return True


class WsShadowComparator:
    """MVP-2 G2 影子双跑对账器：
    - 轴一：按 `(market_key, exchange_ms)` 配对比较顶 5 档 `Decimal.as_tuple()`、配对率、`Δrecv_ms` 与 `e2e_ms`；
    - 轴二：7 态 `hedge_stale_status` 一致率与逐所 gap 计数对比。
    """

    def __init__(
        self,
        shadow_venues: frozenset[str],
        *,
        ring_per_key: int = 16,
        sample_cap: int = 512,
        mono_clock=time.monotonic,
    ):
        self._venues = frozenset(shadow_venues)
        self._ring_per_key = max(4, int(ring_per_key))
        self._mono = mono_clock
        self._lock = threading.Lock()
        self._py_buf: dict[str, OrderedDict[int, tuple]] = {}
        self._rust_buf: dict[str, OrderedDict[int, tuple]] = {}
        self._delta_recv_ms: deque[float] = deque(maxlen=sample_cap)
        self._e2e_ms: deque[float] = deque(maxlen=sample_cap)
        self._metrics = Counter()
        self._gaps_by_venue: dict[str, Counter] = {}
        self._last_mismatch: dict | None = None

    @property
    def venues(self) -> frozenset[str]:
        return self._venues

    def _venue_of(self, key: str) -> str:
        return key.split('|', 1)[0] if isinstance(key, str) else ''

    def _record_and_pair(self, side: str, key: str, view, ipc_arrival_mono: float | None = None) -> None:
        venue = self._venue_of(key)
        if venue not in self._venues or view is None:
            return
        exch_ms = int(view.exchange_ms or round(view.exchange_at * 1000))
        if exch_ms <= 0:
            return
        # 仅影子所且在对账路径按需提取顶 5 档 Decimal，避免非影子所额外开销。
        bids = view.bids
        asks = view.asks
        recv_mono = float(view.received_mono)
        e2e_ms = None
        if side == 'rust' and ipc_arrival_mono is not None and recv_mono > 0:
            diff_ms = (float(ipc_arrival_mono) - recv_mono) * 1000.0
            if math.isfinite(diff_ms) and diff_ms >= 0.0:
                e2e_ms = diff_ms

        with self._lock:
            self._metrics[f'{side}_updates'] += 1
            if e2e_ms is not None:
                self._e2e_ms.append(e2e_ms)
            own_map = self._py_buf if side == 'py' else self._rust_buf
            peer_map = self._rust_buf if side == 'py' else self._py_buf
            peer_ring = peer_map.get(key)
            peer_entry = peer_ring.pop(exch_ms, None) if peer_ring is not None else None
            if peer_entry is not None:
                self._compare_pair_locked(
                    key,
                    venue,
                    exch_ms,
                    py_entry=(bids, asks, recv_mono) if side == 'py' else peer_entry,
                    rust_entry=peer_entry if side == 'py' else (bids, asks, recv_mono),
                )
                return
            ring = own_map.get(key)
            if ring is None:
                ring = own_map[key] = OrderedDict()
            ring[exch_ms] = (bids, asks, recv_mono)
            ring.move_to_end(exch_ms)
            while len(ring) > self._ring_per_key:
                ring.popitem(last=False)
                self._metrics[f'{side}_unpaired_evicted'] += 1

    def _compare_pair_locked(
        self,
        key: str,
        venue: str,
        exch_ms: int,
        *,
        py_entry: tuple,
        rust_entry: tuple,
    ) -> None:
        py_bids, py_asks, py_mono = py_entry
        ru_bids, ru_asks, ru_mono = rust_entry
        self._metrics['paired'] += 1
        if py_mono > 0 and ru_mono > 0:
            delta_ms = (ru_mono - py_mono) * 1000.0
            if math.isfinite(delta_ms):
                self._delta_recv_ms.append(delta_ms)
        bids_ok = _exact_levels_match(py_bids, ru_bids)
        asks_ok = _exact_levels_match(py_asks, ru_asks)
        if bids_ok and asks_ok:
            self._metrics['exact_matches'] += 1
        else:
            self._metrics['top5_mismatches'] += 1
            self._last_mismatch = dict(
                key=key,
                venue=venue,
                exch_ms=exch_ms,
                py_top=(str(py_bids[0]) if py_bids else None, str(py_asks[0]) if py_asks else None),
                rust_top=(str(ru_bids[0]) if ru_bids else None, str(ru_asks[0]) if ru_asks else None),
            )

    def on_py_book(self, key: str, view) -> None:
        self._record_and_pair('py', key, view)

    def on_rust_book(self, key: str, view, *, ipc_arrival_mono: float | None = None) -> None:
        self._record_and_pair('rust', key, view, ipc_arrival_mono=self._mono() if ipc_arrival_mono is None else ipc_arrival_mono)

    def on_py_gap(self, key: str) -> None:
        venue = self._venue_of(key)
        if venue not in self._venues:
            return
        with self._lock:
            self._metrics['py_gaps'] += 1
            self._gaps_by_venue.setdefault(venue, Counter())['py'] += 1

    def on_rust_gap(self, key: str) -> None:
        venue = self._venue_of(key)
        if venue not in self._venues:
            return
        with self._lock:
            self._metrics['rust_gaps'] += 1
            self._gaps_by_venue.setdefault(venue, Counter())['rust'] += 1

    def record_hedge_status_compare(self, key: str, py_status: str, rust_status: str) -> bool:
        venue = self._venue_of(key)
        if venue not in self._venues:
            return True
        matched = (py_status == rust_status)
        with self._lock:
            self._metrics['axis2_samples'] += 1
            if matched:
                self._metrics['axis2_matches'] += 1
            else:
                self._metrics['axis2_mismatches'] += 1
                self._last_mismatch = dict(
                    kind='axis2_hedge_stale_status',
                    key=key,
                    venue=venue,
                    py_status=py_status,
                    rust_status=rust_status,
                )
        return matched

    def clear_pending(self) -> None:
        with self._lock:
            self._py_buf.clear()
            self._rust_buf.clear()

    def snapshot_metrics(self) -> dict:
        with self._lock:
            paired = self._metrics.get('paired', 0)
            py_u = self._metrics.get('py_updates', 0)
            ru_u = self._metrics.get('rust_updates', 0)
            denom = min(py_u, ru_u)
            pair_rate = round(paired / denom, 6) if denom > 0 else 1.0
            a2_total = self._metrics.get('axis2_samples', 0)
            a2_match = self._metrics.get('axis2_matches', 0)
            a2_rate = round(a2_match / a2_total, 6) if a2_total > 0 else 1.0
            return dict(
                self._metrics,
                venues=sorted(self._venues),
                pair_rate=pair_rate,
                axis2_match_rate=a2_rate,
                delta_recv_ms=_quantiles_ms(self._delta_recv_ms),
                e2e_ms=_quantiles_ms(self._e2e_ms),
                gaps_by_venue={v: dict(c) for v, c in sorted(self._gaps_by_venue.items())},
                last_mismatch=self._last_mismatch,
            )
