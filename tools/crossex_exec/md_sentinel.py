"""Sidecar Sentinel proxy: owns bounded Hint queue (cap=8, TTL=0.75s) and syncs plans over UDS."""

from collections import Counter, deque
from collections.abc import Callable
import math
import threading
import time

from . import _md_layout as L
from .md_link import MdLink, encode_json_frame
from .sentinel import (
    OpenGateSnapshot,
    SentinelHint,
    SentinelPlan,
    _HINT_TTL_S,
    _QUEUE_CAP,
    _ROUND_CAP,
    _number,
)


CATALOG_CHUNK_SIZE = 256
BASELINE_CHUNK_SIZE = 2000


def secs_to_ns(value: float) -> int:
    """精确拆分整数秒与纳秒余数，避免 `1.8e9 * 1e9` 超出 53 位尾数精度导致边界漂移。"""
    if not math.isfinite(value) or value <= 0.0:
        return 0
    whole = int(value)
    frac_ns = round((value - whole) * 1_000_000_000)
    return whole * 1_000_000_000 + frac_ns


def _finite_float_or_none(val) -> float | None:
    v = _number(val)
    return v if v is not None and math.isfinite(v) else None


def build_sentinel_catalog_chunks(plan: SentinelPlan, sync_id: int) -> list[dict]:
    """将 SentinelPlan 目录与 24h 成交额切片编码为 <=1MiB 的 SENTINEL_CATALOG 控制帧列表。"""
    items = []
    vols = plan.volumes_by_key
    for key, inst in plan.instruments_by_key.items():
        items.append(dict(
            key=key,
            exchange=inst.market.exchange,
            market_type=inst.market.market_type,
            raw_symbol=inst.market.raw_symbol,
            base=inst.base,
            quote=inst.spec.quote,
            tick=str(inst.tick),
            multiplier=str(inst.quantity_multiplier),
            price_grid_kind=getattr(inst, 'price_grid_kind', None),
            volume_usd=_finite_float_or_none(vols.get(key)),
        ))
    if not items:
        return [dict(sync_id=sync_id, plan_gen=int(plan.plan_gen), chunk_index=0,
                     is_final=True, reset=True, instruments=[])]
    chunks = []
    total = (len(items) + CATALOG_CHUNK_SIZE - 1) // CATALOG_CHUNK_SIZE
    for idx in range(total):
        part = items[idx * CATALOG_CHUNK_SIZE:(idx + 1) * CATALOG_CHUNK_SIZE]
        chunks.append(dict(
            sync_id=sync_id,
            plan_gen=int(plan.plan_gen),
            chunk_index=idx,
            is_final=(idx == total - 1),
            reset=(idx == 0),
            instruments=part,
        ))
    return chunks


def build_sentinel_baseline_chunks(plan: SentinelPlan, sync_id: int) -> list[dict]:
    """将 baseline_states 切片编码为 <=1MiB 的 SENTINEL_BASELINE 帧，严格保留 None 占位防 V1 回退。"""
    entries = []
    for k, st in plan.baseline_states.items():
        if st is None:
            entries.append((k, None))
        else:
            entries.append((k, dict(
                ready=(st.get('ready') is True),
                blocked=(st.get('blocked') is not False),
                baseline_bps=_finite_float_or_none(st.get('baseline_bps')),
                mad_bps=_finite_float_or_none(st.get('mad_bps')),
            )))
    if not entries:
        return [dict(sync_id=sync_id, plan_gen=int(plan.plan_gen), chunk_index=0,
                     is_final=True, reset=True, states={})]
    chunks = []
    total = (len(entries) + BASELINE_CHUNK_SIZE - 1) // BASELINE_CHUNK_SIZE
    for idx in range(total):
        part = dict(entries[idx * BASELINE_CHUNK_SIZE:(idx + 1) * BASELINE_CHUNK_SIZE])
        chunks.append(dict(
            sync_id=sync_id,
            plan_gen=int(plan.plan_gen),
            chunk_index=idx,
            is_final=(idx == total - 1),
            reset=(idx == 0),
            states=part,
        ))
    return chunks


def build_sentinel_hotparams(
    plan: SentinelPlan | None,
    *,
    gate: OpenGateSnapshot,
    paused: bool,
    interval_s: float,
    prewarm_enabled: bool,
    trigger_rpm: float,
    tee_mode: bool,
    control_revision: int = 0,
) -> dict:
    if plan is None:
        return dict(
            plan_gen=0,
            control_revision=int(control_revision),
            fee_bps_by_exchange={},
            maker_fee_bps_by_exchange={},
            maker_enabled=False,
            min_excess_bps=15.0,
            min_target_net_bps=5.0,
            min_quote_volume_usd=1_000_000.0,
            max_baseline_bps=None,
            max_baseline_mad_bps=None,
            max_open_tick_bps=None,
            convergence_fraction=0.5,
            fx_drift_buffer_bps=2.5,
            cooldown_keys=[],
            ws_covered_edges=[],
            excluded_exchanges=[],
            open_gate_allowed=bool(gate.allowed),
            open_gate_gen=int(gate.gen),
            open_gate_ts=float(gate.ts) if math.isfinite(gate.ts) else 0.0,
            paused=True,
            interval_s=float(interval_s),
            prewarm_enabled=bool(prewarm_enabled),
            trigger_rpm=float(trigger_rpm),
            tee_mode=bool(tee_mode),
            clear_plan=True,
        )

    # 显式保留 None/NaN 费率键，防止 Rust 侧因键缺失误回退 DEFAULT_LEG_FEE_BPS(6.0bp)。
    fee_map = {ex: _finite_float_or_none(raw) for ex, raw in plan.fee_bps_by_exchange.items()}
    maker_fee_map = {ex: _finite_float_or_none(raw) for ex, raw in plan.maker_fee_bps_by_exchange.items()}

    return dict(
        plan_gen=int(plan.plan_gen),
        control_revision=int(control_revision),
        fee_bps_by_exchange=fee_map,
        maker_fee_bps_by_exchange=maker_fee_map,
        maker_enabled=bool(plan.maker_enabled),
        min_excess_bps=float(plan.min_excess_bps),
        min_target_net_bps=float(plan.min_target_net_bps),
        min_quote_volume_usd=float(plan.min_quote_volume_usd),
        max_baseline_bps=_finite_float_or_none(plan.max_baseline_bps),
        max_baseline_mad_bps=_finite_float_or_none(plan.max_baseline_mad_bps),
        max_open_tick_bps=_finite_float_or_none(plan.max_open_tick_bps),
        convergence_fraction=float(plan.convergence_fraction),
        fx_drift_buffer_bps=float(plan.fx_drift_buffer_bps),
        cooldown_keys=sorted(plan.cooldown_keys),
        ws_covered_edges=sorted([a, b] for a, b in plan.ws_covered_edges),
        excluded_exchanges=sorted(plan.excluded_exchanges),
        open_gate_allowed=bool(gate.allowed),
        open_gate_gen=int(gate.gen),
        open_gate_ts=float(gate.ts) if math.isfinite(gate.ts) else 0.0,
        paused=bool(paused),
        interval_s=float(interval_s),
        prewarm_enabled=bool(prewarm_enabled),
        trigger_rpm=float(trigger_rpm),
        tee_mode=bool(tee_mode),
        clear_plan=False,
    )


class SidecarSentinelProxy:
    """Drop-in 替代原生 Sentinel：Rust 执行 5 所抓取与 9 步粗筛，Python 保留队列(cap=8, TTL=0.75s)与门禁权威。"""

    def __init__(
        self,
        link: MdLink,
        *,
        plan: SentinelPlan | None = None,
        open_gate: OpenGateSnapshot | None = None,
        trigger_rpm: float = 60.0,
        interval_s: float = 1.0,
        wall_clock: Callable[[], float] = time.time,
        mono_clock: Callable[[], float] = time.monotonic,
        prewarm_fn: Callable[[list[str]], None] | None = None,
    ):
        if not (math.isfinite(trigger_rpm) and trigger_rpm > 0):
            raise ValueError('invalid_sentinel_trigger_rpm')
        if not (math.isfinite(interval_s) and interval_s > 0):
            raise ValueError('invalid_sentinel_interval')
        self._link = link
        self._wall_clock = wall_clock
        self._mono_clock = mono_clock
        self._prewarm_fn = prewarm_fn
        self._plan = plan
        self._gate = open_gate if open_gate is not None else OpenGateSnapshot(False, -1, 0.0)
        self._trigger_rpm = float(trigger_rpm)
        self._interval_s = float(interval_s)
        self._paused = False
        self._prewarm_enabled = True
        self._control_revision = 0
        self._lock = threading.Lock()
        self._send_lock = threading.Lock()
        self._queue: deque[SentinelHint] = deque(maxlen=_QUEUE_CAP)
        self._metrics = Counter()
        self._storm_until: float | None = None
        self._storm_active = False
        self._sync_id = 0
        self._last_catalog_ref = None
        self._last_baseline_ref = None

        self._link.register_lifecycle(
            on_connect=self._on_connect,
            on_disconnect=self._on_disconnect,
            on_clock_drift=self._on_clock_drift,
        )
        self._link.set_handlers(on_sentinel_round=self._on_sentinel_round)

    def start(self) -> None:
        self._link.start()
        if self._link.connected:
            self._sync_plan_to_sidecar(force_full=True)

    def stop(self, timeout: float = 1.0) -> bool:
        with self._lock:
            self._paused = True
            self._control_revision += 1
            self._queue.clear()
        self._send_hotparams()
        self._link.unregister_lifecycle(
            on_connect=self._on_connect,
            on_disconnect=self._on_disconnect,
            on_clock_drift=self._on_clock_drift,
        )
        return True

    def publish_plan(self, plan: SentinelPlan) -> None:
        with self._lock:
            if self._plan is not None and plan.plan_gen <= self._plan.plan_gen:
                return
            self._plan = plan
            self._control_revision += 1
            self._queue.clear()
        self._sync_plan_to_sidecar(force_full=False)

    def publish_open_gate(self, gate: OpenGateSnapshot) -> None:
        changed = False
        with self._lock:
            if (gate.gen, gate.ts) < (self._gate.gen, self._gate.ts):
                return
            gen_changed = gate.gen != self._gate.gen
            allowed_changed = gate.allowed != self._gate.allowed
            if gen_changed or not gate.allowed:
                self._queue.clear()
            if gen_changed or allowed_changed:
                self._control_revision += 1
                changed = True
            self._gate = gate
        if changed:
            self._send_hotparams()

    def configure_polling(self, *, interval_s=None, paused=None, prewarm_enabled=None) -> None:
        if interval_s is not None and not (math.isfinite(interval_s) and interval_s > 0):
            raise ValueError('invalid_sentinel_interval')
        changed = False
        with self._lock:
            if interval_s is not None:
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
                if self._paused:
                    self._queue.clear()
            if prewarm_enabled is not None:
                new_prewarm = bool(prewarm_enabled)
                if new_prewarm != self._prewarm_enabled:
                    self._prewarm_enabled = new_prewarm
                    changed = True
        if changed:
            self._send_hotparams()

    def record_reject(self, buy_key: str, sell_key: str, now_mono: float) -> None:
        edge = (buy_key, sell_key)
        with self._lock:
            for hint in tuple(self._queue):
                if (hint.buy_key, hint.sell_key) == edge:
                    self._queue.remove(hint)
            self._metrics['rejections'] += 1
        now_ns = secs_to_ns(float(now_mono)) if math.isfinite(now_mono) else time.monotonic_ns()
        self._link.send_json(
            L.MSG_SENTINEL_RECORD_REJECT,
            dict(buy_key=buy_key, sell_key=sell_key, now_mono_ns=now_ns),
            urgent=True,
        )

    def _discard_expired_locked(self, now_mono: float) -> None:
        for hint in tuple(self._queue):
            age = now_mono - hint.recv_mono
            if not math.isfinite(age) or age < 0.0 or age > _HINT_TTL_S:
                self._queue.remove(hint)
                self._metrics['queue_expired'] += 1

    def pop_ready(self, now_mono: float, *, max_inflight: int = 2, current_inflight: int = 0) -> SentinelHint | None:
        with self._lock:
            self._discard_expired_locked(now_mono)
            if (not self._link.connected or self._paused or not self._gate.allowed
                    or not self._queue or current_inflight >= min(max_inflight, _ROUND_CAP)):
                return None
            hint = max(self._queue, key=lambda item: item.score_bps)
            self._queue.remove(hint)
            self._metrics['hints_popped'] += 1
            return hint

    def snapshot_metrics(self) -> dict:
        with self._lock:
            return dict(
                self._metrics,
                queue_size=len(self._queue),
                storm_until=self._storm_until,
                storm_active=self._storm_active,
                paused=self._paused,
                poll_interval_s=self._interval_s,
                sidecar_connected=self._link.connected,
                mode='sidecar',
            )

    def _on_connect(self, _session_gen: int, _welcome: dict) -> None:
        self._sync_plan_to_sidecar(force_full=True)

    def _on_disconnect(self, _session_gen: int, _reason: str) -> None:
        # 严格 fail-closed：断连即刻清空未消费 Hint，不切回 Python 原生轮询。
        with self._lock:
            self._queue.clear()
            self._last_catalog_ref = None
            self._last_baseline_ref = None
            self._metrics['disconnect_clears'] += 1

    def _on_clock_drift(self, _drift_ms: float) -> None:
        # 墙钟/单调钟漂移 > 50ms：仅告警并清空未绑定 Hint（不主动断连）。
        with self._lock:
            self._queue.clear()
            self._metrics['clock_drift_clears'] += 1

    def _sync_plan_to_sidecar(self, *, force_full: bool) -> None:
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
                tee_mode=False,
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
                    tee_mode=False,
                    control_revision=self._control_revision,
                )
            self._link.send_json(L.MSG_SENTINEL_HOTPARAMS, hot, urgent=True)

    def _on_sentinel_round(self, msg: dict) -> None:
        now_mono = self._mono_clock()
        prewarm_to_call = None
        with self._lock:
            plan = self._plan
            if (plan is None or self._paused or not self._gate.allowed
                    or msg.get('plan_gen') != plan.plan_gen
                    or msg.get('open_gate_gen') != self._gate.gen
                    or ('control_revision' in msg and msg.get('control_revision') != self._control_revision)):
                self._metrics['stale_rounds_dropped'] += 1
                return
            self._metrics['scan_rounds'] += 1
            self._metrics['matched_directions'] += int(msg.get('matched_directions', 0))
            self._metrics['ticker_errors'] += int(msg.get('ticker_errors', 0))
            self._metrics['ticker_unavailable'] += int(msg.get('ticker_unavailable', 0))
            self._storm_active = bool(msg.get('storm_active', False))
            self._storm_until = msg.get('storm_until')
            self._discard_expired_locked(now_mono)

            inst_by_key = plan.instruments_by_key
            excluded = plan.excluded_exchanges
            cooldowns = plan.cooldown_keys
            for raw_h in msg.get('hints', ()):
                try:
                    buy_k = raw_h['buy_key']
                    sell_k = raw_h['sell_key']
                    recv_mono = float(raw_h['recv_mono'])
                    exch_ts = float(raw_h['exch_ts'])
                    score_bps = float(raw_h['score_bps'])
                    est_net_bps = float(raw_h['est_net_bps'])
                    age = now_mono - recv_mono
                    if not (math.isfinite(recv_mono) and math.isfinite(exch_ts)
                            and math.isfinite(score_bps) and math.isfinite(est_net_bps)
                            and 0.0 <= age <= _HINT_TTL_S):
                        self._metrics['hint_clock_rejected'] += 1
                        continue
                    b_inst = inst_by_key.get(buy_k)
                    s_inst = inst_by_key.get(sell_k)
                    if (b_inst is None or s_inst is None
                            or b_inst.market.exchange in excluded or s_inst.market.exchange in excluded
                            or buy_k in cooldowns or sell_k in cooldowns):
                        self._metrics['hint_guard_rejected'] += 1
                        continue
                    hint = SentinelHint(
                        buy_key=buy_k,
                        sell_key=sell_k,
                        base=str(raw_h['base']),
                        side_mode=str(raw_h['side_mode']),
                        buy_bid=float(raw_h['buy_bid']),
                        buy_ask=float(raw_h['buy_ask']),
                        sell_bid=float(raw_h['sell_bid']),
                        sell_ask=float(raw_h['sell_ask']),
                        score_bps=score_bps,
                        est_net_bps=est_net_bps,
                        exch_ts=exch_ts,
                        recv_mono=recv_mono,
                        plan_gen=int(raw_h['plan_gen']),
                        hint_id=int(raw_h['hint_id']),
                    )
                except (KeyError, TypeError, ValueError):
                    self._metrics['hint_parse_errors'] += 1
                    continue

                if len(self._queue) == _QUEUE_CAP:
                    lowest = min(self._queue, key=lambda h: h.score_bps)
                    if hint.score_bps <= lowest.score_bps:
                        self._metrics['queue_dropped'] += 1
                        continue
                    self._queue.remove(lowest)
                    self._metrics['queue_replaced'] += 1
                self._queue.append(hint)
                self._metrics['hints_emitted'] += 1

            raw_prewarm = msg.get('prewarm_keys') or ()
            if self._prewarm_enabled and raw_prewarm and self._prewarm_fn is not None:
                valid_prewarm = [k for k in raw_prewarm if k in inst_by_key]
                if valid_prewarm:
                    prewarm_to_call = valid_prewarm

        if prewarm_to_call is not None:
            try:
                self._prewarm_fn(prewarm_to_call)
            except Exception:
                with self._lock:
                    self._metrics['prewarm_errors'] += 1
