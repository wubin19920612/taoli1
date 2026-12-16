//! 纯确定性（Sans-IO）多所 L2 订单簿引擎与单分片 WS 协议状态机。
//!
//! 实盘 `WsSupervisor` 与离线 `Golden Frame Replay` 共用同一份状态机，确保离线回放与实盘零差异。

use crate::dec::{extract_raw_decimal, parse_nonneg_u64_raw, DecError, PriceKey, QtyVal};
use crate::venues::{
    build_command_json, build_ping, group_raws, inflate_ws_binary, topic_string, PingPayload,
    Venue, VenueError, ACK_TIMEOUT_SECS, IDLE_TIMEOUT_SECS, PING_INTERVAL_SECS, PONG_TIMEOUT_SECS,
};
use bytes::Bytes;
use md_link::BookUpdate;
use md_proto::{
    RawLevel, SlotEvent, TopRecord, TouchRecord, BOOK_FLAG_CHANGED, BOOK_FLAG_DEPTH_CHANGED,
    BOOK_FLAG_SNAPSHOT_RESET, BOOK_FLAG_TOP_PX_CHANGED, SLOT_EVENT_GAP, SLOT_EVENT_TS_ANOMALY,
    TOP_LEVELS_N,
};
use serde::de::{self, Deserializer, MapAccess, SeqAccess, Visitor};
use serde_json::value::RawValue;
use serde_json::Value;
use std::collections::{BTreeMap, HashMap, HashSet, VecDeque};
use std::fmt;

/// 深度簿单边最大保留档数（严格对齐 `ws_books.py:_trim` 的 50 档）。
pub const MAX_RETAINED_DEPTH: usize = 50;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum OpKind {
    Subscribe,
    Unsubscribe,
}

impl OpKind {
    pub fn as_str(self) -> &'static str {
        match self {
            OpKind::Subscribe => "subscribe",
            OpKind::Unsubscribe => "unsubscribe",
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DesiredSlot {
    pub idx: u32,
    pub raw_symbol: String,
    pub slot_epoch: u32,
    pub enabled: bool,
}

#[derive(Debug, Clone)]
pub struct BookLevel {
    pub raw_px: Bytes,
    pub raw_qty: Bytes,
    pub qty: QtyVal,
}

impl PartialEq for BookLevel {
    fn eq(&self, other: &Self) -> bool {
        self.qty == other.qty
    }
}
impl Eq for BookLevel {}

#[derive(Debug, Clone)]
pub struct TopSnapshot {
    pub bids: Vec<(PriceKey, BookLevel)>,
    pub asks: Vec<(PriceKey, BookLevel)>,
    pub exch_ms: u64,
    pub exch_seq: u64,
    pub recv_mono_ns: u64,
    pub recv_wall_ns: i64,
}

impl TopSnapshot {
    pub fn same_levels(&self, other: &Self) -> bool {
        self.bids.len() == other.bids.len()
            && self.asks.len() == other.asks.len()
            && self
                .bids
                .iter()
                .zip(&other.bids)
                .all(|((ap, al), (bp, bl))| ap == bp && al.qty == bl.qty)
            && self
                .asks
                .iter()
                .zip(&other.asks)
                .all(|((ap, al), (bp, bl))| ap == bp && al.qty == bl.qty)
    }

    pub fn same_raw_literals(&self, other: &Self) -> bool {
        self.bids.len() == other.bids.len()
            && self.asks.len() == other.asks.len()
            && self
                .bids
                .iter()
                .zip(&other.bids)
                .all(|((_, al), (_, bl))| al.raw_px == bl.raw_px && al.raw_qty == bl.raw_qty)
            && self
                .asks
                .iter()
                .zip(&other.asks)
                .all(|((_, al), (_, bl))| al.raw_px == bl.raw_px && al.raw_qty == bl.raw_qty)
    }

    pub fn to_raw_levels(&self) -> (Vec<RawLevel>, Vec<RawLevel>) {
        let bids = self
            .bids
            .iter()
            .map(|(_, lvl)| RawLevel {
                px: lvl.raw_px.clone(),
                qty: lvl.raw_qty.clone(),
            })
            .collect();
        let asks = self
            .asks
            .iter()
            .map(|(_, lvl)| RawLevel {
                px: lvl.raw_px.clone(),
                qty: lvl.raw_qty.clone(),
            })
            .collect();
        (bids, asks)
    }
}

#[derive(Debug, Clone)]
pub struct SlotBookState {
    pub idx: u32,
    pub slot_epoch: u32,
    pub ack: bool,
    pub unsub_pending: bool,
    pub request_id: u64,
    pub sub_sent: bool,
    pub sub_after_rx: Option<u64>,
    pub ack_deadline_mono_ns: u64,
    pub bids: BTreeMap<PriceKey, BookLevel>,
    pub asks: BTreeMap<PriceKey, BookLevel>,
    pub built: bool,
    pub last_u: i128,
    pub last_seq: i128,
    pub stamp: u64,
    pub staged: Option<TopSnapshot>,
    pub view: Option<TopSnapshot>,
    pub revision: u64,
    pub last_received_mono_ns: u64,
    pub sent_top_once: bool,
    pub deep_anomaly_drops: u64,
    /// 记录由 post-ACK gap 触发的旧 slot_epoch；在 UDS 协作模式下等待 Python 推进 slot_epoch 后再重订。
    pub gap_epoch: Option<u32>,
}

impl SlotBookState {
    pub fn new(idx: u32, slot_epoch: u32, unsub_pending: bool) -> Self {
        Self {
            idx,
            slot_epoch,
            ack: false,
            unsub_pending,
            request_id: 0,
            sub_sent: false,
            sub_after_rx: None,
            ack_deadline_mono_ns: 0,
            bids: BTreeMap::new(),
            asks: BTreeMap::new(),
            built: false,
            last_u: -1,
            last_seq: -1,
            stamp: 0,
            staged: None,
            view: None,
            revision: 0,
            last_received_mono_ns: 0,
            sent_top_once: false,
            deep_anomaly_drops: 0,
            gap_epoch: None,
        }
    }

    pub fn discard_staged(&mut self) {
        self.staged = None;
        self.bids.clear();
        self.asks.clear();
        self.built = false;
        self.last_u = -1;
        self.last_seq = -1;
        self.stamp = 0;
    }
}

#[derive(Debug, Clone)]
pub enum FeedAction {
    SendText {
        cmd_id: u64,
        text: String,
        priority: bool,
    },
    SendPing {
        payload: Vec<u8>,
    },
    SendPong {
        payload: Vec<u8>,
    },
    SubAck {
        idx: u32,
        slot_epoch: u32,
        rust_shard_epoch: u32,
        shard_index: u32,
    },
    UnsubAck {
        idx: u32,
        slot_epoch: u32,
    },
    BookUpdate(BookUpdate),
    SlotEvent(SlotEvent),
    DropConnection {
        reason: &'static str,
    },
}

#[derive(Debug, Clone)]
struct PendingSubNotify {
    targets: Vec<(String, u32)>,
}

/// 单连接纯确定性 WS 协议与建簿状态机。
pub struct FeedMachine {
    pub venue: Venue,
    pub shard_index: u32,
    pub rust_shard_epoch: u32,
    pub is_warming: bool,
    /// `true` 时（离线单机回放）gap 退订 ACK 后直接以同 epoch 重订；实盘 UDS 模式为 `false`，等 Python 推进 slot_epoch。
    pub auto_resub_on_gap: bool,
    pub desired: BTreeMap<String, DesiredSlot>,
    pub states: HashMap<String, SlotBookState>,
    /// 记录已完成 gap 退订、等待 Python 下发新 `slot_epoch` 的合约（`raw -> (idx, gap_slot_epoch)`）。
    pub gap_waiting_resub: HashMap<String, (u32, u32)>,
    pub topics: HashMap<String, String>,
    pub ids: HashMap<String, (OpKind, Vec<(String, u32)>)>,
    pub pending_topics: HashMap<String, VecDeque<(OpKind, u64)>>,
    pub next_id: u64,
    pub connected_ready: bool,
    pub lighter_ids: BTreeMap<String, u64>,
    pub lighter_channels: HashMap<String, String>,
    pub started_mono_ns: u64,
    pub last_rx_mono_ns: u64,
    pub last_rx_wall_ns: i64,
    pub last_ping_mono_ns: u64,
    pub ping_due_mono_ns: Option<u64>,
    pub ping_sent_rx: Option<u64>,
    pub rx_seq: u64,
    pub watch_indices: HashSet<u32>,
    /// 当前活跃 UDS 会话已显式认领绑定的合约集合（linger 断连或重连认领前未绑定，抑制一切单槽对外事件防串槽污染）。
    pub session_bound: HashSet<String>,
    pending_sub_sends: HashMap<u64, PendingSubNotify>,
    pub deep_anomaly_drops_total: u64,
}

impl FeedMachine {
    pub fn new(
        venue: Venue,
        shard_index: u32,
        rust_shard_epoch: u32,
        is_warming: bool,
        now_mono_ns: u64,
        now_wall_ns: i64,
        lighter_ids: BTreeMap<String, u64>,
    ) -> Self {
        let mut lighter_channels = HashMap::new();
        if venue == Venue::Lighter {
            for (raw, mid) in &lighter_ids {
                lighter_channels.insert(format!("order_book:{mid}"), raw.clone());
                lighter_channels.insert(format!("order_book/{mid}"), raw.clone());
            }
        }
        Self {
            venue,
            shard_index,
            rust_shard_epoch,
            is_warming,
            auto_resub_on_gap: false,
            desired: BTreeMap::new(),
            states: HashMap::new(),
            gap_waiting_resub: HashMap::new(),
            topics: HashMap::new(),
            ids: HashMap::new(),
            pending_topics: HashMap::new(),
            next_id: 0,
            connected_ready: venue != Venue::Lighter,
            lighter_ids,
            lighter_channels,
            started_mono_ns: now_mono_ns,
            last_rx_mono_ns: now_mono_ns,
            last_rx_wall_ns: now_wall_ns,
            last_ping_mono_ns: now_mono_ns,
            ping_due_mono_ns: None,
            ping_sent_rx: None,
            rx_seq: 0,
            watch_indices: HashSet::new(),
            session_bound: HashSet::new(),
            pending_sub_sends: HashMap::new(),
            deep_anomaly_drops_total: 0,
        }
    }

    pub fn set_watch(&mut self, indices: HashSet<u32>) {
        self.watch_indices = indices;
    }

    pub fn set_session_bound(&mut self, bound: HashSet<String>) {
        self.session_bound = bound;
    }

    #[inline]
    fn is_bound(&self, raw: &str) -> bool {
        self.session_bound.contains(raw)
    }

    pub fn upsert_desired(&mut self, slot: DesiredSlot) {
        if !self.venue.is_per_topic_ack() {
            if let Ok(topic) = topic_string(self.venue, &slot.raw_symbol, &self.lighter_ids) {
                self.topics.insert(topic, slot.raw_symbol.clone());
            }
        }
        self.session_bound.insert(slot.raw_symbol.clone());
        // linger 热重连或目录重排时，同代启用中的在位/握手槽必须同步最新 idx，防跨合约串槽污染。
        if let Some(st) = self.states.get_mut(&slot.raw_symbol) {
            if slot.enabled && !st.unsub_pending && st.slot_epoch == slot.slot_epoch {
                st.idx = slot.idx;
            }
        }
        // 如果之前在等 gap 重订且 Python 下发了新 slot_epoch（或禁用），解除等待。
        if let Some((_, gap_ep)) = self.gap_waiting_resub.get(&slot.raw_symbol).copied() {
            if !slot.enabled || slot.slot_epoch != gap_ep {
                self.gap_waiting_resub.remove(&slot.raw_symbol);
            }
        }
        self.desired.insert(slot.raw_symbol.clone(), slot);
    }

    /// 新 UDS 会话断开或刚接管（linger 热重连认领前）时：解绑全部单槽并清空残留 gap 等待屏障，
    /// 保持上游 WS 暖连接增量建簿，但绝不向新会话发射旧 idx 的任何单槽事件，也不卡死在 gap_waiting_resub。
    pub fn on_session_detached(&mut self) {
        self.session_bound.clear();
        self.gap_waiting_resub.clear();
        for st in self.states.values_mut() {
            st.gap_epoch = None;
        }
    }

    /// 将已不在新目录中的孤儿合约标记为未绑定且禁用，发起静默退订且绝不向新会话伪发旧 idx 的 UnsubAck。
    pub fn mark_orphan_disabled(&mut self, raw: &str) {
        self.session_bound.remove(raw);
        self.gap_waiting_resub.remove(raw);
        if let Some(d) = self.desired.get_mut(raw) {
            d.enabled = false;
            d.slot_epoch = d.slot_epoch.wrapping_add(1);
        }
    }

    pub fn remove_desired(&mut self, raw: &str) {
        self.desired.remove(raw);
        self.gap_waiting_resub.remove(raw);
    }

    /// 更新 Lighter 路由表：若任何已绑定/活跃合约的 market_id 发生变更或被删除，返回 `DropConnection`。
    pub fn apply_lighter_routing(
        &mut self,
        desired_ids: &BTreeMap<String, u64>,
        now_mono_ns: u64,
        now_wall_ns: i64,
    ) -> Vec<FeedAction> {
        let mut actions = Vec::new();
        if self.venue != Venue::Lighter {
            return actions;
        }
        for (bound_raw, bound_mid) in &self.lighter_ids {
            if self.states.contains_key(bound_raw) && desired_ids.get(bound_raw) != Some(bound_mid) {
                actions.push(FeedAction::DropConnection {
                    reason: "lighter_routing_changed",
                });
                return actions;
            }
        }
        for (sym, &mid) in desired_ids {
            if !self.lighter_ids.contains_key(sym)
                && !self.lighter_channels.contains_key(&format!("order_book:{mid}"))
            {
                self.lighter_ids.insert(sym.clone(), mid);
                self.lighter_channels
                    .insert(format!("order_book:{mid}"), sym.clone());
                self.lighter_channels
                    .insert(format!("order_book/{mid}"), sym.clone());
            }
        }
        actions.extend(self.sync(None, now_mono_ns, now_wall_ns));
        actions
    }

    /// 当某条出站命令成功写入底层 socket 后通知状态机（用于 Gate/Bybit `sub_sent` 与 `sub_after_rx` 屏障）。
    pub fn on_command_flushed(&mut self, cmd_id: u64) {
        if let Some(pending) = self.pending_sub_sends.remove(&cmd_id) {
            for (raw, epoch) in pending.targets {
                if let Some(st) = self.states.get_mut(&raw) {
                    if st.slot_epoch == epoch && st.request_id == cmd_id {
                        st.sub_sent = true;
                        st.sub_after_rx = Some(self.rx_seq);
                    }
                }
            }
        }
    }

    /// 当连接断开或被丢弃时，向 Python 结算全部已绑定会话的悬空 `unsub_pending` 退订 ACK（对齐 `ws_books.py:1560-1565`）。
    pub fn drain_unsub_acks_on_drop(&mut self) -> Vec<FeedAction> {
        let mut out = Vec::new();
        for (raw, d) in &self.desired {
            if !d.enabled && self.is_bound(raw) {
                if self.states.contains_key(raw) || self.pending_topics.contains_key(raw) {
                    out.push(FeedAction::UnsubAck {
                        idx: d.idx,
                        slot_epoch: d.slot_epoch,
                    });
                }
            }
        }
        self.states.clear();
        self.ids.clear();
        self.pending_topics.clear();
        self.pending_sub_sends.clear();
        out
    }

    /// 差量同步订阅状态（严格对齐 `ws_books.py:_Feed.sync`）。
    pub fn sync(
        &mut self,
        only_raws: Option<&[String]>,
        now_mono_ns: u64,
        now_wall_ns: i64,
    ) -> Vec<FeedAction> {
        let mut actions = Vec::new();
        if self.venue == Venue::Lighter && !self.connected_ready {
            return actions;
        }
        let targets: Vec<String> = match only_raws {
            Some(list) => list.to_vec(),
            None => self.desired.keys().cloned().collect(),
        };
        let mut unsub = Vec::new();
        let mut sub = Vec::new();

        for raw in targets {
            let Some(slot) = self.desired.get(&raw).cloned() else {
                continue;
            };
            if self.venue == Venue::Lighter && !self.lighter_ids.contains_key(&raw) {
                continue;
            }
            if let Some((_, gap_ep)) = self.gap_waiting_resub.get(&raw).copied() {
                if slot.enabled && slot.slot_epoch == gap_ep {
                    continue;
                }
                self.gap_waiting_resub.remove(&raw);
                if !slot.enabled {
                    // 退订已在 gap 阶段完成，若 Python 转而禁用则立即回 UNSUB_ACK（warming 与未绑定孤儿严禁伪发）。
                    if !self.is_warming && self.is_bound(&raw) {
                        actions.push(FeedAction::UnsubAck {
                            idx: slot.idx,
                            slot_epoch: slot.slot_epoch,
                        });
                    } else if !self.is_bound(&raw) {
                        self.desired.remove(&raw);
                    }
                    continue;
                }
            }
            if let Some(st) = self.states.get(&raw) {
                if st.slot_epoch == slot.slot_epoch || st.unsub_pending {
                    continue;
                }
                // slot_epoch 变化（替换或禁用）：必须先退订旧代
                let old_gap_epoch = st.gap_epoch;
                unsub.push(raw.clone());
                if self.venue.requires_unsub_barrier() {
                    let mut next_st = SlotBookState::new(slot.idx, slot.slot_epoch, true);
                    next_st.gap_epoch = old_gap_epoch;
                    self.states.insert(raw.clone(), next_st);
                    continue;
                }
                // okx / bitget：发完 unsubscribe 后若新代启用直接发 subscribe（按 pending_topics FIFO 隔离）
                if slot.enabled {
                    self.states
                        .insert(raw.clone(), SlotBookState::new(slot.idx, slot.slot_epoch, false));
                    sub.push(raw.clone());
                } else {
                    self.states.remove(&raw);
                }
                continue;
            }

            if slot.enabled {
                self.states
                    .insert(raw.clone(), SlotBookState::new(slot.idx, slot.slot_epoch, false));
                sub.push(raw.clone());
            } else {
                // 未在本连接活跃也未在 pending_topics 中 -> 若 Python 发来退订可直接 ACK（warming 与未绑定孤儿严禁伪发）
                if !self.pending_topics.contains_key(&raw) {
                    if !self.is_warming && self.is_bound(&raw) {
                        actions.push(FeedAction::UnsubAck {
                            idx: slot.idx,
                            slot_epoch: slot.slot_epoch,
                        });
                    } else if !self.is_bound(&raw) {
                        self.desired.remove(&raw);
                    }
                }
            }
        }

        if let Err(reason) = self.queue_commands(OpKind::Unsubscribe, &unsub, now_mono_ns, now_wall_ns, &mut actions) {
            actions.push(FeedAction::DropConnection { reason });
            return actions;
        }
        if let Err(reason) = self.queue_commands(OpKind::Subscribe, &sub, now_mono_ns, now_wall_ns, &mut actions) {
            actions.push(FeedAction::DropConnection { reason });
            return actions;
        }
        actions
    }

    fn queue_commands(
        &mut self,
        op: OpKind,
        raws: &[String],
        now_mono_ns: u64,
        now_wall_ns: i64,
        actions: &mut Vec<FeedAction>,
    ) -> Result<(), &'static str> {
        if raws.is_empty() {
            return Ok(());
        }
        let groups = group_raws(self.venue, raws, op.as_str(), &self.lighter_ids)
            .map_err(|_| "command_group_failed")?;
        let now_wall_secs = now_wall_ns / 1_000_000_000;
        let ack_deadline = now_mono_ns.saturating_add(ACK_TIMEOUT_SECS * 1_000_000_000);
        for batch in groups {
            self.next_id += 1;
            let rid = self.next_id;
            if self.venue.is_per_topic_ack() {
                for raw in &batch {
                    let pending = self.pending_topics.entry(raw.clone()).or_default();
                    if pending.len() >= 8 {
                        return Err("ack_backlog");
                    }
                    pending.push_back((op, rid));
                }
            }
            if self.venue.is_id_barrier() {
                if self.ids.len() >= 2 * self.desired.len().max(1) + 2 {
                    return Err("ack_backlog");
                }
                let targets: Vec<(String, u32)> = batch
                    .iter()
                    .filter_map(|r| self.states.get(r).map(|s| (r.clone(), s.slot_epoch)))
                    .collect();
                self.ids.insert(rid.to_string(), (op, targets));
            }
            if op == OpKind::Subscribe || self.venue.is_id_barrier() {
                for raw in &batch {
                    if let Some(st) = self.states.get_mut(raw) {
                        st.request_id = rid;
                        st.ack_deadline_mono_ns = ack_deadline;
                    }
                }
            }
            if op == OpKind::Subscribe {
                let targets: Vec<(String, u32)> = batch
                    .iter()
                    .filter_map(|r| self.states.get(r).map(|s| (r.clone(), s.slot_epoch)))
                    .collect();
                self.pending_sub_sends
                    .insert(rid, PendingSubNotify { targets });
            }
            let text = build_command_json(
                self.venue,
                op.as_str(),
                &batch,
                rid,
                now_wall_secs,
                &self.lighter_ids,
            )
            .map_err(|_| "command_build_failed")?;
            actions.push(FeedAction::SendText {
                cmd_id: rid,
                text,
                priority: false,
            });
        }
        Ok(())
    }

    pub fn handle_ws_pong(&mut self, payload: &[u8], recv_mono_ns: u64, recv_wall_ns: i64) {
        self.rx_seq += 1;
        self.last_rx_mono_ns = self.last_rx_mono_ns.max(recv_mono_ns);
        self.last_rx_wall_ns = recv_wall_ns;
        if self.venue.is_binance_like() && payload == b"books" {
            self.accept_pong(recv_mono_ns);
        }
    }

    pub fn handle_ws_ping(&mut self, payload: Vec<u8>, recv_mono_ns: u64, recv_wall_ns: i64) -> Vec<FeedAction> {
        self.rx_seq += 1;
        self.last_rx_mono_ns = self.last_rx_mono_ns.max(recv_mono_ns);
        self.last_rx_wall_ns = recv_wall_ns;
        vec![FeedAction::SendPong { payload }]
    }

    pub fn handle_binary_frame(
        &mut self,
        payload: &[u8],
        recv_mono_ns: u64,
        recv_wall_ns: i64,
    ) -> Vec<FeedAction> {
        match inflate_ws_binary(payload) {
            Ok(text) => self.handle_text_frame(&text, recv_mono_ns, recv_wall_ns),
            Err(VenueError::InvalidCompressedMessage) => vec![FeedAction::DropConnection {
                reason: "invalid_compressed_message",
            }],
            Err(_) => vec![FeedAction::DropConnection {
                reason: "invalid_compression",
            }],
        }
    }

    fn accept_pong(&mut self, recv_mono_ns: u64) {
        let Some(due) = self.ping_due_mono_ns else {
            return;
        };
        let rx_ok = self.ping_sent_rx.map(|s| self.rx_seq > s).unwrap_or(true);
        if rx_ok && recv_mono_ns <= due {
            self.ping_due_mono_ns = None;
            self.ping_sent_rx = None;
        }
    }

    pub fn on_ping_sent(&mut self, now_mono_ns: u64) {
        self.ping_sent_rx = Some(self.rx_seq);
        self.ping_due_mono_ns = Some(now_mono_ns.saturating_add(PONG_TIMEOUT_SECS * 1_000_000_000));
    }

    /// 周期性心跳与超时检查（对齐 `ws_books.py:_Feed.heartbeat`）。
    pub fn heartbeat(&mut self, now_mono_ns: u64, now_wall_ns: i64) -> Vec<FeedAction> {
        let mut actions = Vec::new();
        let idle_ns = IDLE_TIMEOUT_SECS * 1_000_000_000;
        if self.ping_due_mono_ns.is_none()
            && now_mono_ns.saturating_sub(self.last_rx_mono_ns) > idle_ns
        {
            actions.push(FeedAction::DropConnection {
                reason: "heartbeat_or_ack_timeout",
            });
            return actions;
        }
        if let Some(due) = self.ping_due_mono_ns {
            if now_mono_ns > due {
                actions.push(FeedAction::DropConnection {
                    reason: "heartbeat_or_ack_timeout",
                });
                return actions;
            }
        }
        for st in self.states.values() {
            if !st.ack && st.ack_deadline_mono_ns > 0 && now_mono_ns > st.ack_deadline_mono_ns {
                actions.push(FeedAction::DropConnection {
                    reason: "heartbeat_or_ack_timeout",
                });
                return actions;
            }
        }
        let base = if self.venue.ping_uses_last_rx() {
            self.last_rx_mono_ns
        } else {
            self.last_ping_mono_ns
        };
        let ping_int_ns = PING_INTERVAL_SECS * 1_000_000_000;
        if self.ping_due_mono_ns.is_some() || now_mono_ns.saturating_sub(base) < ping_int_ns {
            return actions;
        }
        self.last_ping_mono_ns = now_mono_ns;
        self.on_ping_sent(now_mono_ns);
        match build_ping(self.venue, now_wall_ns / 1_000_000_000) {
            PingPayload::WsPing(payload) => actions.push(FeedAction::SendPing { payload }),
            PingPayload::Text(text) => actions.push(FeedAction::SendText {
                cmd_id: 0,
                text,
                priority: true,
            }),
        }
        actions
    }

    /// 处理一条完整文本 WS 消息（核心入口，实盘与 Golden Frame Replay 共享）。
    pub fn handle_text_frame(
        &mut self,
        text: &str,
        recv_mono_ns: u64,
        recv_wall_ns: i64,
    ) -> Vec<FeedAction> {
        self.rx_seq += 1;
        let frame_rx = self.rx_seq;
        self.last_rx_mono_ns = self.last_rx_mono_ns.max(recv_mono_ns);
        self.last_rx_wall_ns = recv_wall_ns;

        if text == "pong" && matches!(self.venue, Venue::Okx | Venue::Bitget) {
            self.accept_pong(recv_mono_ns);
            return Vec::new();
        }

        let top_map: HashMap<String, Box<RawValue>> = match serde_json::from_str(text) {
            Ok(m) => m,
            Err(_) => {
                return vec![FeedAction::DropConnection {
                    reason: "invalid_json_frame",
                }];
            }
        };

        let mut actions = Vec::new();
        match self.venue {
            Venue::Lighter => {
                self.handle_lighter(&top_map, recv_mono_ns, recv_wall_ns, &mut actions);
                return actions;
            }
            _ => {}
        }

        // 先识别应用层 pong（gate / hyperliquid / bybit）
        if self.is_app_pong(&top_map) {
            self.accept_pong(recv_mono_ns);
            return actions;
        }

        // 校验协议拒绝与订阅/退订 ACK
        match self.try_handle_ack(&top_map, recv_mono_ns, recv_wall_ns, &mut actions) {
            Ok(true) => return actions,
            Ok(false) => {}
            Err(reason) => {
                actions.push(FeedAction::DropConnection { reason });
                return actions;
            }
        }

        // 路由至目标合约与订单簿载荷
        let routed = match self.route_data_frame(&top_map) {
            Ok(Some(r)) => r,
            Ok(None) => return actions,
            Err(reason) => {
                actions.push(FeedAction::DropConnection { reason });
                return actions;
            }
        };

        self.process_book_frame(
            routed.raw,
            &routed.row_map,
            &top_map,
            recv_mono_ns,
            recv_wall_ns,
            frame_rx,
            &mut actions,
        );
        actions
    }

    fn is_app_pong(&self, msg: &HashMap<String, Box<RawValue>>) -> bool {
        match self.venue {
            Venue::Gate => raw_str(msg.get("channel")).as_deref() == Some("futures.pong"),
            Venue::Hyperliquid => raw_str(msg.get("channel")).as_deref() == Some("pong"),
            Venue::Bybit => {
                let op = raw_str(msg.get("op"));
                op.as_deref() == Some("pong")
                    || (op.as_deref() == Some("ping")
                        && raw_str(msg.get("ret_msg")).as_deref() == Some("pong")
                        && raw_bool(msg.get("success")) == Some(true))
            }
            _ => false,
        }
    }

    fn try_handle_ack(
        &mut self,
        msg: &HashMap<String, Box<RawValue>>,
        now_mono_ns: u64,
        now_wall_ns: i64,
        actions: &mut Vec<FeedAction>,
    ) -> Result<bool, &'static str> {
        // 统一错误拒绝检查（对齐 ws_books.py:783-785）
        if msg.get("error").map(raw_is_truthy).unwrap_or(false)
            || raw_str(msg.get("event")).as_deref() == Some("error")
            || raw_bool(msg.get("success")) == Some(false)
            || (self.venue.is_binance_like() && msg.contains_key("code"))
        {
            return Err("subscription_rejected");
        }

        match self.venue {
            Venue::Gate => {
                let event = raw_str(msg.get("event"));
                let rid_raw = msg.get("id");
                let result_map = msg
                    .get("result")
                    .and_then(|r| serde_json::from_str::<HashMap<String, Value>>(r.get()).ok());
                let has_status = result_map
                    .as_ref()
                    .map(|m| m.contains_key("status"))
                    .unwrap_or(false);
                if !matches!(event.as_deref(), Some("subscribe" | "unsubscribe"))
                    && (rid_raw.is_none() || !has_status)
                {
                    return Ok(false);
                }
                let channel = raw_str(msg.get("channel")).unwrap_or_else(|| "futures.obu".into());
                let status_ok = result_map
                    .as_ref()
                    .and_then(|m| m.get("status"))
                    .and_then(|v| v.as_str())
                    == Some("success");
                if channel != "futures.obu" || !status_ok {
                    return Err("gate_ack");
                }
                // Gate 严格要求 id 为整数类型（非字符串）
                if let Some(rid) = rid_raw.and_then(raw_strict_u64) {
                    let payload_vec = msg
                        .get("payload")
                        .and_then(|r| serde_json::from_str::<Vec<String>>(r.get()).ok());
                    self.complete_id_request(
                        &rid.to_string(),
                        event.as_deref(),
                        payload_vec.as_deref(),
                        now_mono_ns,
                        now_wall_ns,
                        actions,
                    )?;
                }
                Ok(true)
            }
            Venue::Binance | Venue::Aster => {
                let Some(rid_raw) = msg.get("id") else {
                    return Ok(false);
                };
                if msg.get("result").map(|r| r.get().trim() == "null").unwrap_or(false) {
                    let rid_str = raw_id_string(rid_raw);
                    if let Some(rid) = rid_str {
                        self.complete_id_request(
                            &rid,
                            None,
                            None,
                            now_mono_ns,
                            now_wall_ns,
                            actions,
                        )?;
                    }
                }
                Ok(true)
            }
            Venue::Bybit => {
                let op = raw_str(msg.get("op"));
                if !matches!(op.as_deref(), Some("subscribe" | "unsubscribe")) {
                    return Ok(false);
                }
                if raw_bool(msg.get("success")) == Some(true) {
                    if let Some(req_id) = msg.get("req_id").and_then(raw_id_string) {
                        self.complete_id_request(
                            &req_id,
                            op.as_deref(),
                            None,
                            now_mono_ns,
                            now_wall_ns,
                            actions,
                        )?;
                    }
                }
                Ok(true)
            }
            Venue::Hyperliquid => {
                let ch = raw_str(msg.get("channel"));
                if ch.as_deref() == Some("error") {
                    return Err("subscription_rejected");
                }
                if ch.as_deref() != Some("subscriptionResponse") {
                    return Ok(false);
                }
                let Some(data_val) = msg
                    .get("data")
                    .and_then(|r| serde_json::from_str::<Value>(r.get()).ok())
                else {
                    return Ok(true);
                };
                let event = data_val.get("method").and_then(|v| v.as_str());
                let sub = data_val.get("subscription");
                if !matches!(event, Some("subscribe" | "unsubscribe"))
                    || sub.and_then(|s| s.get("type")).and_then(|v| v.as_str()) != Some("l2Book")
                {
                    return Ok(true);
                }
                let Some(raw) = sub
                    .and_then(|s| s.get("coin"))
                    .and_then(|v| v.as_str())
                    .map(|s| s.to_string())
                else {
                    return Ok(true);
                };
                let op = if event == Some("subscribe") {
                    OpKind::Subscribe
                } else {
                    OpKind::Unsubscribe
                };
                self.complete_per_topic_ack(&raw, op, None, now_mono_ns, now_wall_ns, actions)?;
                Ok(true)
            }
            Venue::Okx | Venue::Bitget => {
                let event = raw_str(msg.get("event"));
                let op = match event.as_deref() {
                    Some("subscribe") => OpKind::Subscribe,
                    Some("unsubscribe") => OpKind::Unsubscribe,
                    _ => return Ok(false),
                };
                if let Some(raw) = self.match_okx_bitget_arg(msg) {
                    let msg_id = msg.get("id").and_then(raw_id_string);
                    self.complete_per_topic_ack(
                        &raw,
                        op,
                        msg_id.as_deref(),
                        now_mono_ns,
                        now_wall_ns,
                        actions,
                    )?;
                }
                Ok(true)
            }
            Venue::Lighter => Ok(false),
        }
    }

    fn complete_id_request(
        &mut self,
        rid: &str,
        event: Option<&str>,
        gate_payload: Option<&[String]>,
        now_mono_ns: u64,
        now_wall_ns: i64,
        actions: &mut Vec<FeedAction>,
    ) -> Result<(), &'static str> {
        let Some((op, targets)) = self.ids.get(rid).cloned() else {
            return Ok(());
        };
        if let Some(ev) = event {
            if ev != op.as_str() {
                return Ok(());
            }
        }
        if self.venue == Venue::Gate {
            if let Some(payload) = gate_payload {
                if let Some((raw, _)) = targets.first() {
                    let expected = topic_string(Venue::Gate, raw, &self.lighter_ids)
                        .unwrap_or_default();
                    if payload != [expected] {
                        return Ok(());
                    }
                }
            }
        }
        self.ids.remove(rid);

        let mut subscribe = Vec::new();
        let mut staged_to_publish = Vec::new();

        for (raw, epoch) in targets {
            let Some(st_ref) = self.states.get(&raw) else {
                continue;
            };
            if st_ref.slot_epoch != epoch || st_ref.request_id.to_string() != rid {
                continue;
            }
            let desired_opt = self.desired.get(&raw).cloned();
            if op == OpKind::Unsubscribe {
                let gap_ep = st_ref.gap_epoch;
                let st_idx = st_ref.idx;
                if let Some(d) = desired_opt {
                    if d.enabled {
                        if let Some(gep) = gap_ep {
                            if !self.auto_resub_on_gap && d.slot_epoch == gep {
                                // 等待 Python 下发推进后的 slot_epoch 再重订，彻底消除 UDS 竞态。
                                self.states.remove(&raw);
                                self.gap_waiting_resub.insert(raw.clone(), (d.idx, gep));
                                continue;
                            }
                        }
                        self.states
                            .insert(raw.clone(), SlotBookState::new(d.idx, d.slot_epoch, false));
                        subscribe.push(raw.clone());
                    } else {
                        self.states.remove(&raw);
                        if !self.is_warming && self.is_bound(&raw) {
                            actions.push(FeedAction::UnsubAck {
                                idx: d.idx,
                                slot_epoch: d.slot_epoch,
                            });
                        } else if !self.is_bound(&raw) {
                            self.desired.remove(&raw);
                        }
                    }
                } else {
                    self.states.remove(&raw);
                    if !self.is_warming && self.is_bound(&raw) {
                        actions.push(FeedAction::UnsubAck {
                            idx: st_idx,
                            slot_epoch: epoch,
                        });
                    }
                }
            } else if let Some(d) = desired_opt {
                if d.enabled && d.slot_epoch == epoch {
                    let staged_opt = self
                        .states
                        .get_mut(&raw)
                        .and_then(|st| st.staged.take());
                    match staged_opt {
                        Some(staged) => {
                            staged_to_publish.push((raw.clone(), d.idx, d.slot_epoch, staged));
                        }
                        None => {
                            if let Some(st) = self.states.get_mut(&raw) {
                                st.ack = true;
                            }
                            if !self.is_warming && self.is_bound(&raw) {
                                actions.push(FeedAction::SubAck {
                                    idx: d.idx,
                                    slot_epoch: d.slot_epoch,
                                    rust_shard_epoch: self.rust_shard_epoch,
                                    shard_index: self.shard_index,
                                });
                            }
                        }
                    }
                }
            }
        }

        for (raw, idx, slot_epoch, staged) in staged_to_publish {
            // 对齐 ws_books.py:756：staged 盘口仅在新鲜（<= 1.0s）时确认 ACK 并发布，否则丢弃并静默重订。
            if is_snapshot_fresh(&staged, now_wall_ns, 1_000_000_000) {
                if let Some(st) = self.states.get_mut(&raw) {
                    st.ack = true;
                }
                if !self.is_warming && self.is_bound(&raw) {
                    actions.push(FeedAction::SubAck {
                        idx,
                        slot_epoch,
                        rust_shard_epoch: self.rust_shard_epoch,
                        shard_index: self.shard_index,
                    });
                }
                self.publish_snapshot(&raw, staged, false, actions);
            } else {
                if let Some(st) = self.states.get_mut(&raw) {
                    st.discard_staged();
                }
                self.trigger_gap(&raw, 0, false, now_mono_ns, now_wall_ns, actions);
            }
        }

        self.queue_commands(OpKind::Subscribe, &subscribe, now_mono_ns, now_wall_ns, actions)?;
        Ok(())
    }

    fn complete_per_topic_ack(
        &mut self,
        raw: &str,
        op: OpKind,
        msg_id: Option<&str>,
        now_mono_ns: u64,
        now_wall_ns: i64,
        actions: &mut Vec<FeedAction>,
    ) -> Result<(), &'static str> {
        let matched = match self.pending_topics.get(raw).and_then(|q| q.front().copied()) {
            Some((front_op, rid))
                if front_op == op && msg_id.map(|id| id == rid.to_string()).unwrap_or(true) =>
            {
                Some(rid)
            }
            _ => None,
        };
        let Some(rid) = matched else {
            return Ok(());
        };
        if let Some(q) = self.pending_topics.get_mut(raw) {
            q.pop_front();
            if q.is_empty() {
                self.pending_topics.remove(raw);
            }
        }
        let still_pending = self.pending_topics.contains_key(raw);

        let mut subscribe = Vec::new();
        match op {
            OpKind::Subscribe => {
                let desired_ok = self.desired.get(raw).cloned();
                let bound = self.is_bound(raw);
                if let (Some(st), Some(d)) = (self.states.get_mut(raw), desired_ok) {
                    if st.request_id == rid && d.enabled && d.slot_epoch == st.slot_epoch {
                        st.ack = true;
                        if !self.is_warming && bound {
                            actions.push(FeedAction::SubAck {
                                idx: d.idx,
                                slot_epoch: d.slot_epoch,
                                rust_shard_epoch: self.rust_shard_epoch,
                                shard_index: self.shard_index,
                            });
                        }
                    }
                }
            }
            OpKind::Unsubscribe => {
                let desired_opt = self.desired.get(raw).cloned();
                let gap_ep = self.states.get(raw).and_then(|s| s.gap_epoch);
                let st_meta = self.states.get(raw).map(|s| (s.idx, s.slot_epoch));
                if self.venue.requires_unsub_barrier() {
                    if let Some(d) = desired_opt {
                        if d.enabled {
                            if let Some(gep) = gap_ep {
                                if !self.auto_resub_on_gap && d.slot_epoch == gep {
                                    self.states.remove(raw);
                                    self.gap_waiting_resub
                                        .insert(raw.to_string(), (d.idx, gep));
                                    return Ok(());
                                }
                            }
                            self.states.insert(
                                raw.to_string(),
                                SlotBookState::new(d.idx, d.slot_epoch, false),
                            );
                            subscribe.push(raw.to_string());
                        } else {
                            self.states.remove(raw);
                            if !still_pending {
                                if !self.is_warming && self.is_bound(raw) {
                                    actions.push(FeedAction::UnsubAck {
                                        idx: d.idx,
                                        slot_epoch: d.slot_epoch,
                                    });
                                } else if !self.is_bound(raw) {
                                    self.desired.remove(raw);
                                }
                            }
                        }
                    } else {
                        self.states.remove(raw);
                        if !still_pending && !self.is_warming && self.is_bound(raw) {
                            if let Some((idx, ep)) = st_meta {
                                actions.push(FeedAction::UnsubAck {
                                    idx,
                                    slot_epoch: ep,
                                });
                            }
                        }
                    }
                } else {
                    // okx / bitget：当待确认队列排空且合约已禁用时回 UNSUB_ACK（warming 与未绑定孤儿严禁伪发）。
                    if !still_pending {
                        if let Some(d) = desired_opt {
                            if !d.enabled {
                                if !self.is_warming && self.is_bound(raw) {
                                    actions.push(FeedAction::UnsubAck {
                                        idx: d.idx,
                                        slot_epoch: d.slot_epoch,
                                    });
                                } else if !self.is_bound(raw) {
                                    self.desired.remove(raw);
                                }
                            }
                        }
                    }
                }
            }
        }
        self.queue_commands(OpKind::Subscribe, &subscribe, now_mono_ns, now_wall_ns, actions)?;
        Ok(())
    }

    fn handle_lighter(
        &mut self,
        msg: &HashMap<String, Box<RawValue>>,
        recv_mono_ns: u64,
        recv_wall_ns: i64,
        actions: &mut Vec<FeedAction>,
    ) {
        let mtype = raw_str(msg.get("type"));
        match mtype.as_deref() {
            Some("connected") => {
                self.connected_ready = true;
                actions.extend(self.sync(None, recv_mono_ns, recv_wall_ns));
                return;
            }
            Some("pong") => {
                self.accept_pong(recv_mono_ns);
                return;
            }
            Some("ping") => {
                actions.push(FeedAction::SendText {
                    cmd_id: 0,
                    text: "{\"type\":\"pong\"}".to_string(),
                    priority: true,
                });
                return;
            }
            Some("error") => {
                actions.push(FeedAction::DropConnection {
                    reason: "subscription_rejected",
                });
                return;
            }
            _ => {}
        }
        if msg.get("error").map(raw_is_truthy).unwrap_or(false) {
            actions.push(FeedAction::DropConnection {
                reason: "subscription_rejected",
            });
            return;
        }
        let ch = raw_str(msg.get("channel"));
        let raw_opt = ch
            .as_deref()
            .and_then(|c| self.lighter_channels.get(c))
            .filter(|r| self.desired.contains_key(*r))
            .cloned();

        match mtype.as_deref() {
            Some("unsubscribed/order_book") => {
                if let Some(raw) = raw_opt {
                    if let Err(reason) = self.complete_per_topic_ack(
                        &raw,
                        OpKind::Unsubscribe,
                        None,
                        recv_mono_ns,
                        recv_wall_ns,
                        actions,
                    ) {
                        actions.push(FeedAction::DropConnection { reason });
                    }
                }
            }
            Some("subscribed/order_book") => {
                let Some(raw) = raw_opt else { return };
                let Some(ob_raw) = msg.get("order_book") else { return };
                let Ok(row_map) = serde_json::from_str::<HashMap<String, Box<RawValue>>>(ob_raw.get()) else {
                    return;
                };
                let (ack, unsub_pending, request_id, state_epoch) = match self.states.get(&raw) {
                    Some(st) => (st.ack, st.unsub_pending, st.request_id, st.slot_epoch),
                    None => return,
                };
                if unsub_pending || request_id == 0 {
                    return;
                }
                if ack {
                    // 运行态重复快照不得覆盖既有盘口，立即触发 gap！
                    self.trigger_gap(&raw, 0, true, recv_mono_ns, recv_wall_ns, actions);
                    return;
                }
                let pending_ok = matches!(
                    self.pending_topics.get(&raw).and_then(|q| q.front().copied()),
                    Some((OpKind::Subscribe, rid)) if rid == request_id
                );
                let slot_ok = matches!(
                    self.desired.get(&raw),
                    Some(d) if d.enabled && d.slot_epoch == state_epoch
                );
                if !pending_ok || !slot_ok {
                    return;
                }
                let stamp = match extract_exchange_stamp(Venue::Lighter, &row_map, msg) {
                    Ok(s) => s,
                    Err(_) => {
                        self.pop_pending_topic(&raw);
                        if let Some(st) = self.states.get_mut(&raw) {
                            st.discard_staged();
                        }
                        self.trigger_gap(&raw, 0, false, recv_mono_ns, recv_wall_ns, actions);
                        return;
                    }
                };
                match apply_book_update(
                    Venue::Lighter,
                    self.states.get_mut(&raw).unwrap(),
                    &row_map,
                    msg,
                    stamp,
                    recv_mono_ns,
                    recv_wall_ns,
                ) {
                    Ok(BookApplyOutcome::Updated { snapshot, is_reset }) => {
                        self.pop_pending_topic(&raw);
                        let (idx, ep) = {
                            let st = self.states.get_mut(&raw).unwrap();
                            st.ack = true;
                            (st.idx, st.slot_epoch)
                        };
                        if !self.is_warming && self.is_bound(&raw) {
                            actions.push(FeedAction::SubAck {
                                idx,
                                slot_epoch: ep,
                                rust_shard_epoch: self.rust_shard_epoch,
                                shard_index: self.shard_index,
                            });
                        }
                        self.publish_snapshot(&raw, snapshot, is_reset, actions);
                    }
                    Ok(BookApplyOutcome::Duplicate) => {
                        self.pop_pending_topic(&raw);
                        let (idx, ep) = {
                            let st = self.states.get_mut(&raw).unwrap();
                            st.ack = true;
                            (st.idx, st.slot_epoch)
                        };
                        if !self.is_warming && self.is_bound(&raw) {
                            actions.push(FeedAction::SubAck {
                                idx,
                                slot_epoch: ep,
                                rust_shard_epoch: self.rust_shard_epoch,
                                shard_index: self.shard_index,
                            });
                        }
                    }
                    Err(_) => {
                        self.pop_pending_topic(&raw);
                        if let Some(st) = self.states.get_mut(&raw) {
                            st.discard_staged();
                        }
                        self.trigger_gap(&raw, stamp, false, recv_mono_ns, recv_wall_ns, actions);
                    }
                }
            }
            Some("update/order_book") => {
                let Some(raw) = raw_opt else { return };
                let Some(ob_raw) = msg.get("order_book") else { return };
                let Ok(row_map) = serde_json::from_str::<HashMap<String, Box<RawValue>>>(ob_raw.get()) else {
                    return;
                };
                self.process_book_frame(
                    raw,
                    &row_map,
                    msg,
                    recv_mono_ns,
                    recv_wall_ns,
                    self.rx_seq,
                    actions,
                );
            }
            _ => {}
        }
    }

    fn pop_pending_topic(&mut self, raw: &str) {
        if let Some(q) = self.pending_topics.get_mut(raw) {
            q.pop_front();
            if q.is_empty() {
                self.pending_topics.remove(raw);
            }
        }
    }

    fn match_okx_bitget_arg(&self, msg: &HashMap<String, Box<RawValue>>) -> Option<String> {
        let arg_raw = msg.get("arg")?;
        let arg: HashMap<String, Value> = serde_json::from_str(arg_raw.get()).ok()?;
        let raw = arg.get("instId")?.as_str()?;
        if !self.desired.contains_key(raw) {
            return None;
        }
        if arg.get("channel").and_then(|v| v.as_str()) != Some("books5") {
            return None;
        }
        if self.venue == Venue::Bitget
            && arg.get("instType").and_then(|v| v.as_str()) != Some("USDT-FUTURES")
        {
            return None;
        }
        Some(raw.to_string())
    }

    fn route_data_frame(
        &self,
        msg: &HashMap<String, Box<RawValue>>,
    ) -> Result<Option<RoutedFrame>, &'static str> {
        match self.venue {
            Venue::Binance | Venue::Aster => {
                let Some(stream) = raw_str(msg.get("stream")) else {
                    return Ok(None);
                };
                let Some(raw) = self.topics.get(&stream).cloned() else {
                    return Ok(None);
                };
                let row_map = msg
                    .get("data")
                    .and_then(|r| serde_json::from_str::<HashMap<String, Box<RawValue>>>(r.get()).ok())
                    .unwrap_or_default();
                Ok(Some(RoutedFrame { raw, row_map }))
            }
            Venue::Bybit => {
                let Some(topic) = raw_str(msg.get("topic")) else {
                    return Ok(None);
                };
                let Some(raw) = self.topics.get(&topic).cloned() else {
                    return Ok(None);
                };
                let row_map = msg
                    .get("data")
                    .and_then(|r| serde_json::from_str::<HashMap<String, Box<RawValue>>>(r.get()).ok())
                    .unwrap_or_default();
                Ok(Some(RoutedFrame { raw, row_map }))
            }
            Venue::Gate => {
                if raw_str(msg.get("channel")).as_deref() != Some("futures.obu") {
                    return Ok(None);
                }
                let Some(res_raw) = msg.get("result") else {
                    return Ok(None);
                };
                let Ok(row_map) =
                    serde_json::from_str::<HashMap<String, Box<RawValue>>>(res_raw.get())
                else {
                    return Ok(None);
                };
                let Some(s) = raw_str(row_map.get("s")) else {
                    return Ok(None);
                };
                let Some(raw) = self.topics.get(&s).cloned() else {
                    return Ok(None);
                };
                Ok(Some(RoutedFrame { raw, row_map }))
            }
            Venue::Hyperliquid => {
                if raw_str(msg.get("channel")).as_deref() != Some("l2Book") {
                    return Ok(None);
                }
                let Some(data_raw) = msg.get("data") else {
                    return Ok(None);
                };
                let Ok(row_map) =
                    serde_json::from_str::<HashMap<String, Box<RawValue>>>(data_raw.get())
                else {
                    return Ok(None);
                };
                let Some(coin) = raw_str(row_map.get("coin")) else {
                    return Ok(None);
                };
                if !self.desired.contains_key(&coin) {
                    return Ok(None);
                }
                Ok(Some(RoutedFrame {
                    raw: coin,
                    row_map,
                }))
            }
            Venue::Okx | Venue::Bitget => {
                let Some(raw) = self.match_okx_bitget_arg(msg) else {
                    return Ok(None);
                };
                let Some(data_raw) = msg.get("data") else {
                    return Ok(None);
                };
                let Ok(mut arr) = serde_json::from_str::<Vec<Box<RawValue>>>(data_raw.get()) else {
                    return Ok(None);
                };
                if arr.is_empty() {
                    return Ok(None);
                }
                let first = arr.remove(0);
                let Ok(row_map) =
                    serde_json::from_str::<HashMap<String, Box<RawValue>>>(first.get())
                else {
                    return Ok(None);
                };
                Ok(Some(RoutedFrame { raw, row_map }))
            }
            Venue::Lighter => Ok(None),
        }
    }

    fn process_book_frame(
        &mut self,
        raw: String,
        row_map: &HashMap<String, Box<RawValue>>,
        envelope: &HashMap<String, Box<RawValue>>,
        recv_mono_ns: u64,
        recv_wall_ns: i64,
        frame_rx: u64,
        actions: &mut Vec<FeedAction>,
    ) {
        let (ack, unsub_pending, request_id, state_epoch, sub_sent, sub_after_rx, has_staged) =
            match self.states.get(&raw) {
                Some(st) => (
                    st.ack,
                    st.unsub_pending,
                    st.request_id,
                    st.slot_epoch,
                    st.sub_sent,
                    st.sub_after_rx,
                    st.staged.is_some(),
                ),
                None => return,
            };
        if unsub_pending || request_id == 0 {
            return;
        }
        if !ack {
            // 仅 Gate / Bybit 允许在 SUB_ACK 到达前暂存新代快照与增量（严格对齐 ws_books.py:1015-1025）。
            let slot_ok = matches!(
                self.desired.get(&raw),
                Some(d) if d.slot_epoch == state_epoch
            );
            if !matches!(self.venue, Venue::Gate | Venue::Bybit)
                || !slot_ok
                || !sub_sent
                || sub_after_rx.map(|s| frame_rx <= s).unwrap_or(false)
            {
                return;
            }
            if !has_staged {
                let is_snap = if self.venue == Venue::Gate {
                    raw_bool(row_map.get("full")) == Some(true)
                } else {
                    raw_str(envelope.get("type")).as_deref() == Some("snapshot")
                };
                if !is_snap {
                    return;
                }
            }
        }
        if matches!(self.venue, Venue::Binance | Venue::Aster | Venue::Bybit)
            && raw_str(row_map.get("s")).as_deref() != Some(raw.as_str())
        {
            actions.push(FeedAction::DropConnection {
                reason: "topic_symbol_mismatch",
            });
            return;
        }

        let stamp = match extract_exchange_stamp(self.venue, row_map, envelope) {
            Ok(s) => s,
            Err(_) => {
                if !ack {
                    if let Some(st) = self.states.get_mut(&raw) {
                        st.discard_staged();
                    }
                }
                self.trigger_gap(&raw, 0, ack, recv_mono_ns, recv_wall_ns, actions);
                return;
            }
        };

        let before_drops = self.states.get(&raw).map(|s| s.deep_anomaly_drops).unwrap_or(0);
        let outcome = apply_book_update(
            self.venue,
            self.states.get_mut(&raw).unwrap(),
            row_map,
            envelope,
            stamp,
            recv_mono_ns,
            recv_wall_ns,
        );
        if let Some(st) = self.states.get(&raw) {
            self.deep_anomaly_drops_total += st.deep_anomaly_drops.saturating_sub(before_drops);
        }

        match outcome {
            Err(_) => {
                if !ack {
                    if let Some(st) = self.states.get_mut(&raw) {
                        st.discard_staged();
                    }
                }
                self.trigger_gap(&raw, stamp, ack, recv_mono_ns, recv_wall_ns, actions);
            }
            Ok(BookApplyOutcome::Updated { snapshot, is_reset }) => {
                if !ack {
                    let mono_ok = {
                        let st = self.states.get_mut(&raw).unwrap();
                        if snapshot.recv_mono_ns == 0
                            || snapshot.recv_mono_ns < st.last_received_mono_ns
                        {
                            false
                        } else {
                            st.last_received_mono_ns = snapshot.recv_mono_ns;
                            st.staged = Some(snapshot);
                            true
                        }
                    };
                    if !mono_ok {
                        if let Some(st) = self.states.get_mut(&raw) {
                            st.discard_staged();
                            st.view = None;
                        }
                        self.trigger_gap(&raw, stamp, false, recv_mono_ns, recv_wall_ns, actions);
                    }
                } else {
                    self.publish_snapshot(&raw, snapshot, is_reset, actions);
                }
            }
            Ok(BookApplyOutcome::Duplicate) => {
                // 对齐 ws_books.py:1048-1053：即使序列重复，若处于对冲 watch 且交易所时间戳异常（未来或超 1s 滞后），
                // 上报 P0 SLOT_EVENT_TS_ANOMALY 交由 Python CandidateBus.hedge_timestamp_fault 权威裁决。
                if ack && !self.is_warming {
                    if let Some(st) = self.states.get(&raw) {
                        if st.view.is_some()
                            && self.watch_indices.contains(&st.idx)
                            && self.session_bound.contains(&raw)
                        {
                            let recv_wall_ms = (recv_wall_ns / 1_000_000) as i128;
                            let diff_ms = recv_wall_ms - (stamp as i128);
                            if !(0..=1_000).contains(&diff_ms) {
                                actions.push(FeedAction::SlotEvent(SlotEvent {
                                    idx: st.idx,
                                    slot_epoch: st.slot_epoch,
                                    rust_shard_epoch: self.rust_shard_epoch,
                                    kind: SLOT_EVENT_TS_ANOMALY,
                                    flags: 0,
                                    exch_stamp_ms: stamp,
                                    event_mono_ns: recv_mono_ns,
                                }));
                            }
                        }
                    }
                }
            }
        }
    }

    fn publish_snapshot(
        &mut self,
        raw: &str,
        snapshot: TopSnapshot,
        is_reset: bool,
        actions: &mut Vec<FeedAction>,
    ) {
        let bound = self.session_bound.contains(raw);
        let Some(d) = self.desired.get(raw) else {
            return;
        };
        let Some(st) = self.states.get_mut(raw) else {
            return;
        };
        if !d.enabled || d.slot_epoch != st.slot_epoch {
            return;
        }
        // 单调钟不倒退防线：立即按 SLOT_EVENT_GAP 触发 fail-closed 清零与退订重订屏障，
        // 避免绕过非对冲槽或被墙钟过滤的 TS_ANOMALY 路径。
        let mono_regressed =
            snapshot.recv_mono_ns == 0 || snapshot.recv_mono_ns < st.last_received_mono_ns;
        let last_mono = st.last_received_mono_ns;
        if mono_regressed {
            st.revision += 1;
            st.view = None;
            let gap_mono = if snapshot.recv_mono_ns > 0 {
                snapshot.recv_mono_ns
            } else {
                last_mono
            };
            self.trigger_gap(
                raw,
                snapshot.exch_ms,
                true,
                gap_mono,
                snapshot.recv_wall_ns,
                actions,
            );
            return;
        }
        st.last_received_mono_ns = snapshot.recv_mono_ns;
        st.revision += 1;

        let old = st.view.as_ref();
        let (changed, top_px_changed, depth_changed, same_raw) = match old {
            None => (true, true, true, false),
            Some(prev) => {
                let same_num = prev.same_levels(&snapshot);
                let changed = !same_num;
                let top_px_changed = changed
                    && (prev.bids[0].0 != snapshot.bids[0].0
                        || prev.asks[0].0 != snapshot.asks[0].0);
                let depth_changed = changed
                    && (prev.bids.len() != snapshot.bids.len()
                        || prev.asks.len() != snapshot.asks.len()
                        || prev.bids[0].1.qty != snapshot.bids[0].1.qty
                        || prev.asks[0].1.qty != snapshot.asks[0].1.qty
                        || prev.bids[1..]
                            .iter()
                            .zip(&snapshot.bids[1..])
                            .any(|((ap, al), (bp, bl))| ap != bp || al.qty != bl.qty)
                        || prev.asks[1..]
                            .iter()
                            .zip(&snapshot.asks[1..])
                            .any(|((ap, al), (bp, bl))| ap != bp || al.qty != bl.qty));
                let same_raw = prev.same_raw_literals(&snapshot);
                (changed, top_px_changed, depth_changed, same_raw)
            }
        };

        let mut flags: u16 = 0;
        if changed {
            flags |= BOOK_FLAG_CHANGED;
        }
        if top_px_changed {
            flags |= BOOK_FLAG_TOP_PX_CHANGED;
        }
        if depth_changed {
            flags |= BOOK_FLAG_DEPTH_CHANGED;
        }
        if is_reset {
            flags |= BOOK_FLAG_SNAPSHOT_RESET;
        }

        let revision = st.revision;
        let idx = st.idx;
        let slot_epoch = st.slot_epoch;
        let sent_top_once = st.sent_top_once;

        if !self.is_warming && bound {
            if !changed && same_raw && sent_top_once {
                actions.push(FeedAction::BookUpdate(BookUpdate::Touch(TouchRecord {
                    idx,
                    slot_epoch,
                    rust_shard_epoch: self.rust_shard_epoch,
                    record_flags: flags,
                    revision,
                    recv_mono_ns: snapshot.recv_mono_ns,
                    recv_wall_ns: snapshot.recv_wall_ns,
                    exch_ms: snapshot.exch_ms,
                    exch_seq: snapshot.exch_seq,
                })));
            } else {
                let (bids, asks) = snapshot.to_raw_levels();
                st.sent_top_once = true;
                actions.push(FeedAction::BookUpdate(BookUpdate::Top(TopRecord {
                    idx,
                    slot_epoch,
                    rust_shard_epoch: self.rust_shard_epoch,
                    record_flags: flags,
                    revision,
                    recv_mono_ns: snapshot.recv_mono_ns,
                    recv_wall_ns: snapshot.recv_wall_ns,
                    exch_ms: snapshot.exch_ms,
                    exch_seq: snapshot.exch_seq,
                    bids,
                    asks,
                })));
            }
        }
        st.view = Some(snapshot);
    }

    fn trigger_gap(
        &mut self,
        raw: &str,
        stamp: u64,
        notify_python: bool,
        now_mono_ns: u64,
        now_wall_ns: i64,
        actions: &mut Vec<FeedAction>,
    ) {
        if self.is_warming {
            actions.push(FeedAction::DropConnection {
                reason: "warming_book_gap",
            });
            return;
        }
        let Some((idx, old_epoch)) = self.states.get(raw).map(|s| (s.idx, s.slot_epoch)) else {
            return;
        };
        // linger 断连或重连认领前（!session_bound）仅静默退订重订修复暖连接，不发旧 idx 的 GAP 也不挂死锁屏障。
        let notify_py = notify_python && self.is_bound(raw);
        if notify_py {
            actions.push(FeedAction::SlotEvent(SlotEvent {
                idx,
                slot_epoch: old_epoch,
                rust_shard_epoch: self.rust_shard_epoch,
                kind: SLOT_EVENT_GAP,
                flags: 0,
                exch_stamp_ms: stamp,
                event_mono_ns: now_mono_ns,
            }));
        }
        // 立刻发起退订屏障清理旧流
        let mut next_st = SlotBookState::new(idx, old_epoch, true);
        if notify_py {
            next_st.gap_epoch = Some(old_epoch);
        }
        if self.venue.requires_unsub_barrier() {
            self.states.insert(raw.to_string(), next_st);
            if let Err(reason) = self.queue_commands(
                OpKind::Unsubscribe,
                &[raw.to_string()],
                now_mono_ns,
                now_wall_ns,
                actions,
            ) {
                actions.push(FeedAction::DropConnection { reason });
            }
        } else {
            // okx / bitget：发 unsubscribe；若需等待 Python 推进 epoch 则先移出 states 并记入 gap_waiting_resub。
            self.states.remove(raw);
            if let Err(reason) = self.queue_commands(
                OpKind::Unsubscribe,
                &[raw.to_string()],
                now_mono_ns,
                now_wall_ns,
                actions,
            ) {
                actions.push(FeedAction::DropConnection { reason });
                return;
            }
            if notify_py && !self.auto_resub_on_gap {
                self.gap_waiting_resub
                    .insert(raw.to_string(), (idx, old_epoch));
            } else if let Some(d) = self.desired.get(raw).cloned() {
                if d.enabled {
                    self.states.insert(
                        raw.to_string(),
                        SlotBookState::new(d.idx, d.slot_epoch, false),
                    );
                    if let Err(reason) = self.queue_commands(
                        OpKind::Subscribe,
                        &[raw.to_string()],
                        now_mono_ns,
                        now_wall_ns,
                        actions,
                    ) {
                        actions.push(FeedAction::DropConnection { reason });
                    }
                }
            }
        }
    }

    /// 检查作为 Binance/Aster 22h 轮换 warming 连接是否已对全部启用合约追平 active（对齐 `ws_books.py:_rotate`）。
    pub fn can_promote_over(
        &self,
        active: Option<&FeedMachine>,
        now_wall_ns: i64,
        now_mono_ns: u64,
    ) -> bool {
        if !self.is_warming {
            return false;
        }
        for (raw, d) in &self.desired {
            if !d.enabled || !self.session_bound.contains(raw) {
                continue;
            }
            let Some(st) = self.states.get(raw) else {
                if active.is_none() {
                    continue;
                }
                return false;
            };
            let Some(view) = st.view.as_ref() else {
                if active.is_none() {
                    continue;
                }
                return false;
            };
            if !st.ack || st.slot_epoch != d.slot_epoch {
                if active.is_none() {
                    continue;
                }
                return false;
            }
            if !is_snapshot_fresh(view, now_wall_ns, 1_000_000_000)
                || now_mono_ns.saturating_sub(view.recv_mono_ns) > 1_000_000_000
            {
                if active.is_none() {
                    continue;
                }
                return false;
            }
            if let Some(act) = active {
                if let Some(prior) = act.states.get(raw) {
                    if prior.view.is_some()
                        && (prior.last_u > st.last_u || prior.stamp > st.stamp)
                    {
                        return false;
                    }
                }
            }
        }
        true
    }

    /// 晋升 warming 为 active：切 `is_warming = false` 并向 Python 原子发出新 `rust_shard_epoch` 的 `SUB_ACK` + 最新 `TopRecord`。
    pub fn promote_to_active(&mut self) -> Vec<FeedAction> {
        self.is_warming = false;
        let mut actions = Vec::new();
        for (raw, d) in &self.desired {
            if !d.enabled || !self.session_bound.contains(raw) {
                continue;
            }
            let Some(st) = self.states.get_mut(raw) else {
                continue;
            };
            if !st.ack || st.slot_epoch != d.slot_epoch {
                continue;
            }
            actions.push(FeedAction::SubAck {
                idx: d.idx,
                slot_epoch: d.slot_epoch,
                rust_shard_epoch: self.rust_shard_epoch,
                shard_index: self.shard_index,
            });
            if let Some(view) = st.view.as_ref() {
                let (bids, asks) = view.to_raw_levels();
                st.sent_top_once = true;
                actions.push(FeedAction::BookUpdate(BookUpdate::Top(TopRecord {
                    idx: st.idx,
                    slot_epoch: st.slot_epoch,
                    rust_shard_epoch: self.rust_shard_epoch,
                    record_flags: BOOK_FLAG_CHANGED
                        | BOOK_FLAG_TOP_PX_CHANGED
                        | BOOK_FLAG_DEPTH_CHANGED
                        | BOOK_FLAG_SNAPSHOT_RESET,
                    revision: st.revision,
                    recv_mono_ns: view.recv_mono_ns,
                    recv_wall_ns: view.recv_wall_ns,
                    exch_ms: view.exch_ms,
                    exch_seq: view.exch_seq,
                    bids,
                    asks,
                })));
            }
        }
        actions
    }
}

struct RoutedFrame {
    raw: String,
    row_map: HashMap<String, Box<RawValue>>,
}

enum BookApplyOutcome {
    Duplicate,
    Updated {
        snapshot: TopSnapshot,
        is_reset: bool,
    },
}

fn is_snapshot_fresh(snap: &TopSnapshot, now_wall_ns: i64, max_age_ns: i64) -> bool {
    if snap.exch_ms == 0 {
        return false;
    }
    let local_age = now_wall_ns - snap.recv_wall_ns;
    let exch_wall_ns = (snap.exch_ms as i64).saturating_mul(1_000_000);
    let exch_age = now_wall_ns - exch_wall_ns;
    (0..=max_age_ns).contains(&local_age) && (0..=max_age_ns).contains(&exch_age)
}

fn extract_exchange_stamp(
    venue: Venue,
    row: &HashMap<String, Box<RawValue>>,
    envelope: &HashMap<String, Box<RawValue>>,
) -> Result<u64, &'static str> {
    let raw_val = match venue {
        Venue::Bybit => envelope.get("cts"),
        Venue::Hyperliquid => row.get("time"),
        Venue::Lighter => row.get("last_updated_at"),
        Venue::Gate => row.get("t"),
        Venue::Binance | Venue::Aster => row.get("T"),
        Venue::Okx | Venue::Bitget => row.get("ts"),
    }
    .ok_or("missing_exchange_time")?;
    let val = parse_nonneg_u64_raw(raw_val).map_err(|_| "invalid_integer")?;
    if venue == Venue::Lighter {
        if val >= 100_000_000_000_000 {
            return Ok(val / 1000);
        }
        if val >= 100_000_000_000 {
            return Ok(val);
        }
        return Err("missing_exchange_time");
    }
    if val == 0 {
        return Err("missing_exchange_time");
    }
    Ok(val)
}

/// 解析单条档位行（同时支持数组 `[px, qty, ...]` 与对象 `{"p"/"px"/"price", "s"/"sz"/"size"}`）。
struct RawLevelPair {
    px: Box<RawValue>,
    qty: Box<RawValue>,
}

fn parse_level_rows(
    raw_array: &RawValue,
    dict_keys: (&'static str, &'static str),
    slice_limit: Option<usize>,
    max_rows: usize,
) -> Result<Vec<RawLevelPair>, &'static str> {
    let items: Vec<Box<RawValue>> =
        serde_json::from_str(raw_array.get()).map_err(|_| "invalid_depth")?;
    let effective = match slice_limit {
        Some(lim) => &items[..items.len().min(lim)],
        None => &items[..],
    };
    if effective.len() > max_rows {
        return Err("invalid_depth");
    }
    let mut out = Vec::with_capacity(effective.len());
    for item in effective {
        let mut de = serde_json::Deserializer::from_str(item.get());
        let pair = de
            .deserialize_any(LevelRowVisitor {
                pk: dict_keys.0,
                qk: dict_keys.1,
            })
            .map_err(|_| "invalid_level_shape")?;
        out.push(pair);
    }
    Ok(out)
}

struct LevelRowVisitor {
    pk: &'static str,
    qk: &'static str,
}

impl<'de> Visitor<'de> for LevelRowVisitor {
    type Value = RawLevelPair;

    fn expecting(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("orderbook level array or object")
    }

    fn visit_seq<A>(self, mut seq: A) -> Result<Self::Value, A::Error>
    where
        A: SeqAccess<'de>,
    {
        let px: Box<RawValue> = seq
            .next_element()?
            .ok_or_else(|| de::Error::invalid_length(0, &self))?;
        let qty: Box<RawValue> = seq
            .next_element()?
            .ok_or_else(|| de::Error::invalid_length(1, &self))?;
        // 消费 OKX 等交易所附带的额外字段（如强平/挂单笔数）
        while seq.next_element::<de::IgnoredAny>()?.is_some() {}
        Ok(RawLevelPair { px, qty })
    }

    fn visit_map<A>(self, mut map: A) -> Result<Self::Value, A::Error>
    where
        A: MapAccess<'de>,
    {
        let mut px: Option<Box<RawValue>> = None;
        let mut qty: Option<Box<RawValue>> = None;
        while let Some(k) = map.next_key::<String>()? {
            if k == self.pk {
                px = Some(map.next_value()?);
            } else if k == self.qk {
                qty = Some(map.next_value()?);
            } else {
                let _ = map.next_value::<de::IgnoredAny>()?;
            }
        }
        let px = px.ok_or_else(|| de::Error::missing_field(self.pk))?;
        let qty = qty.ok_or_else(|| de::Error::missing_field(self.qk))?;
        Ok(RawLevelPair { px, qty })
    }
}

fn apply_side(
    table: &mut BTreeMap<PriceKey, BookLevel>,
    rows: &[RawLevelPair],
    delta: bool,
) -> Result<(), &'static str> {
    for row in rows {
        let raw_px = extract_raw_decimal(&row.px).map_err(dec_err_name)?;
        let raw_qty = extract_raw_decimal(&row.qty).map_err(dec_err_name)?;
        let px_key = PriceKey::parse(&raw_px).map_err(dec_err_name)?;
        let qty_val = QtyVal::parse(&raw_qty).map_err(dec_err_name)?;
        if qty_val.is_zero() {
            if delta {
                table.remove(&px_key);
            }
            // 对齐 ws_books.py:300-303：snapshot 中 qty==0 不覆盖也不删除先插入的同价档。
        } else if let Some(existing) = table.get_mut(&px_key) {
            // 对齐 Python dict[p] = q：更新已有价格键时保留旧键原始字面量，仅替换数量。
            existing.raw_qty = raw_qty;
            existing.qty = qty_val;
        } else {
            table.insert(
                px_key,
                BookLevel {
                    raw_px,
                    raw_qty,
                    qty: qty_val,
                },
            );
        }
    }
    Ok(())
}

fn dec_err_name(e: DecError) -> &'static str {
    match e {
        DecError::InvalidType => "invalid_level_shape",
        DecError::InvalidNumber => "invalid_number",
        DecError::NonFinite => "nonfinite_number",
        DecError::InvalidLevel => "invalid_level",
    }
}

fn trim_and_extract_top(
    table: &mut BTreeMap<PriceKey, BookLevel>,
    is_bids: bool,
    deep_drops: &mut u64,
) -> Result<Vec<(PriceKey, BookLevel)>, &'static str> {
    while table.len() > MAX_RETAINED_DEPTH {
        if is_bids {
            table.pop_first();
        } else {
            table.pop_last();
        }
    }
    // 深档超 255B 异常仅丢档计数不置 gap；顶 5 档超 255B 则 fail-closed 置 gap（对齐蓝图 1.1 #2）。
    let mut bad_deep_keys = Vec::new();
    let mut top = Vec::with_capacity(TOP_LEVELS_N);
    let mut rank = 0usize;
    if is_bids {
        for (k, v) in table.iter().rev() {
            if v.raw_px.len() > u8::MAX as usize || v.raw_qty.len() > u8::MAX as usize {
                if rank < TOP_LEVELS_N {
                    return Err("top_literal_too_long");
                }
                bad_deep_keys.push(k.clone());
            } else if top.len() < TOP_LEVELS_N {
                top.push((k.clone(), v.clone()));
            }
            rank += 1;
        }
    } else {
        for (k, v) in table.iter() {
            if v.raw_px.len() > u8::MAX as usize || v.raw_qty.len() > u8::MAX as usize {
                if rank < TOP_LEVELS_N {
                    return Err("top_literal_too_long");
                }
                bad_deep_keys.push(k.clone());
            } else if top.len() < TOP_LEVELS_N {
                top.push((k.clone(), v.clone()));
            }
            rank += 1;
        }
    }
    for k in bad_deep_keys {
        table.remove(&k);
        *deep_drops += 1;
    }
    Ok(top)
}

fn apply_book_update(
    venue: Venue,
    state: &mut SlotBookState,
    row: &HashMap<String, Box<RawValue>>,
    envelope: &HashMap<String, Box<RawValue>>,
    stamp: u64,
    recv_mono_ns: u64,
    recv_wall_ns: i64,
) -> Result<BookApplyOutcome, &'static str> {
    let is_depth = venue.is_depth();
    let mut u: i128 = -1;
    let mut seq: i128 = -1;
    let mut delta = false;

    if venue.is_binance_like() {
        let u_val = parse_nonneg_u64_raw(row.get("u").ok_or("missing_u")?)
            .map_err(|_| "invalid_integer")?;
        if venue == Venue::Aster {
            let cap_u = parse_nonneg_u64_raw(row.get("U").ok_or("missing_U")?)
                .map_err(|_| "invalid_integer")?;
            if cap_u > u_val {
                return Err("update_range_invalid");
            }
            let pu = parse_nonneg_u64_raw(row.get("pu").ok_or("missing_pu")?)
                .map_err(|_| "invalid_integer")?;
            if pu > u_val {
                return Err("update_prev_invalid");
            }
        } else {
            if let Some(raw_cap_u) = row.get("U") {
                let cap_u = parse_nonneg_u64_raw(raw_cap_u).map_err(|_| "invalid_integer")?;
                if cap_u > u_val {
                    return Err("update_range_invalid");
                }
            }
            if let Some(raw_pu) = row.get("pu") {
                let pu = parse_nonneg_u64_raw(raw_pu).map_err(|_| "invalid_integer")?;
                if pu > u_val {
                    return Err("update_prev_invalid");
                }
            }
        }
        u = u_val as i128;
        if u == state.last_u {
            return Ok(BookApplyOutcome::Duplicate);
        }
        if u < state.last_u {
            return Err("update_regression");
        }
    } else if is_depth {
        let built = state.built;
        match venue {
            Venue::Lighter => {
                let kind = raw_str(envelope.get("type"));
                match kind.as_deref() {
                    Some("subscribed/order_book") => {
                        if state.ack || built {
                            return Err("lighter_unexpected_snapshot");
                        }
                        delta = false;
                        u = parse_nonneg_u64_raw(row.get("nonce").ok_or("missing_nonce")?)
                            .map_err(|_| "invalid_integer")? as i128;
                        let off_raw = row
                            .get("offset")
                            .or_else(|| envelope.get("offset"))
                            .ok_or("missing_offset")?;
                        seq = parse_nonneg_u64_raw(off_raw).map_err(|_| "invalid_integer")? as i128;
                    }
                    Some("update/order_book") => {
                        delta = true;
                        if !built {
                            return Err("lighter_gap");
                        }
                        let begin_nonce =
                            parse_nonneg_u64_raw(row.get("begin_nonce").ok_or("missing_begin_nonce")?)
                                .map_err(|_| "invalid_integer")? as i128;
                        u = parse_nonneg_u64_raw(row.get("nonce").ok_or("missing_nonce")?)
                            .map_err(|_| "invalid_integer")? as i128;
                        let off_raw = row
                            .get("offset")
                            .or_else(|| envelope.get("offset"))
                            .ok_or("missing_offset")?;
                        seq = parse_nonneg_u64_raw(off_raw).map_err(|_| "invalid_integer")? as i128;
                        if begin_nonce != state.last_u || u < state.last_u || seq < state.last_seq {
                            return Err("lighter_gap");
                        }
                        if u == state.last_u && seq == state.last_seq {
                            let bids_empty = row
                                .get("bids")
                                .map(|r| r.get().trim() == "[]" || r.get().trim() == "null")
                                .unwrap_or(true);
                            let asks_empty = row
                                .get("asks")
                                .map(|r| r.get().trim() == "[]" || r.get().trim() == "null")
                                .unwrap_or(true);
                            if bids_empty && asks_empty {
                                return Ok(BookApplyOutcome::Duplicate);
                            }
                            return Err("lighter_gap");
                        }
                    }
                    _ => return Err("lighter_type"),
                }
            }
            Venue::Gate => {
                u = parse_nonneg_u64_raw(row.get("u").ok_or("missing_u")?)
                    .map_err(|_| "invalid_integer")? as i128;
                delta = raw_bool(row.get("full")) != Some(true);
                if delta {
                    if !built {
                        return Err("gate_gap");
                    }
                    let cap_u = parse_nonneg_u64_raw(row.get("U").ok_or("gate_gap")?)
                        .map_err(|_| "invalid_integer")? as i128;
                    if cap_u != state.last_u + 1 || u < state.last_u + 1 {
                        return Err("gate_gap");
                    }
                }
            }
            Venue::Bybit => {
                u = parse_nonneg_u64_raw(row.get("u").ok_or("missing_u")?)
                    .map_err(|_| "invalid_integer")? as i128;
                seq = parse_nonneg_u64_raw(row.get("seq").ok_or("missing_seq")?)
                    .map_err(|_| "invalid_integer")? as i128;
                let kind = raw_str(envelope.get("type")).ok_or("bybit_type")?;
                if kind != "snapshot" && kind != "delta" {
                    return Err("bybit_type");
                }
                if built && (u < state.last_u || seq < state.last_seq) {
                    return Err("bybit_regression");
                }
                delta = kind != "snapshot" && u != 1;
                if delta && (kind != "delta" || !built || u <= state.last_u || seq < state.last_seq) {
                    return Err("bybit_gap");
                }
            }
            _ => {}
        }
    }

    if stamp == 0 {
        return Err("missing_exchange_time");
    }
    if matches!(venue, Venue::Bitget | Venue::Okx | Venue::Hyperliquid) && stamp < state.stamp {
        return Ok(BookApplyOutcome::Duplicate);
    }

    let dict_keys = match venue {
        Venue::Hyperliquid => ("px", "sz"),
        Venue::Lighter => ("price", "size"),
        _ => ("p", "s"),
    };
    let slice_limit = venue.level_slice();
    let max_rows = venue.max_rows();

    let (bid_rows, ask_rows) = if venue == Venue::Hyperliquid {
        let levels_raw = row.get("levels").ok_or("invalid_depth")?;
        let levels: Vec<Box<RawValue>> =
            serde_json::from_str(levels_raw.get()).map_err(|_| "invalid_depth")?;
        if levels.len() != 2 {
            return Err("invalid_depth");
        }
        (
            parse_level_rows(&levels[0], dict_keys, slice_limit, max_rows)?,
            parse_level_rows(&levels[1], dict_keys, slice_limit, max_rows)?,
        )
    } else {
        let (bk, ak) = if matches!(venue, Venue::Okx | Venue::Bitget | Venue::Lighter) {
            ("bids", "asks")
        } else {
            ("b", "a")
        };
        let bids = match row.get(bk) {
            Some(r) => parse_level_rows(r, dict_keys, slice_limit, max_rows)?,
            None if delta => Vec::new(),
            None => return Err("missing_bids"),
        };
        let asks = match row.get(ak) {
            Some(r) => parse_level_rows(r, dict_keys, slice_limit, max_rows)?,
            None if delta => Vec::new(),
            None => return Err("missing_asks"),
        };
        (bids, asks)
    };

    let (mut next_bids, mut next_asks) = if delta {
        (state.bids.clone(), state.asks.clone())
    } else {
        (BTreeMap::new(), BTreeMap::new())
    };
    apply_side(&mut next_bids, &bid_rows, delta)?;
    apply_side(&mut next_asks, &ask_rows, delta)?;

    let mut drops = 0u64;
    let top_bids = trim_and_extract_top(&mut next_bids, true, &mut drops)?;
    let top_asks = trim_and_extract_top(&mut next_asks, false, &mut drops)?;
    state.deep_anomaly_drops += drops;

    if top_bids.is_empty() || top_asks.is_empty() || top_bids[0].0 >= top_asks[0].0 {
        return Err("empty_or_crossed_book");
    }

    let exch_seq = if seq >= 0 {
        seq as u64
    } else if u >= 0 {
        u as u64
    } else {
        0
    };
    let candidate = TopSnapshot {
        bids: top_bids,
        asks: top_asks,
        exch_ms: stamp,
        exch_seq,
        recv_mono_ns,
        recv_wall_ns,
    };

    if !delta && u == state.last_u && seq == state.last_seq {
        let duplicate = if is_depth {
            state.built && state.bids == next_bids && state.asks == next_asks
        } else {
            state
                .view
                .as_ref()
                .map(|old| stamp == state.stamp && old.same_levels(&candidate))
                .unwrap_or(false)
        };
        if duplicate {
            return Ok(BookApplyOutcome::Duplicate);
        }
    }
    if venue == Venue::Bybit && u == state.last_u {
        return Err("bybit_conflicting_update");
    }

    if is_depth {
        state.bids = next_bids;
        state.asks = next_asks;
        state.built = true;
    }
    state.last_u = u;
    state.last_seq = seq;
    state.stamp = stamp;

    Ok(BookApplyOutcome::Updated {
        snapshot: candidate,
        is_reset: !delta,
    })
}

fn raw_str(v: Option<&Box<RawValue>>) -> Option<String> {
    let raw = v?;
    serde_json::from_str::<String>(raw.get()).ok()
}

fn raw_bool(v: Option<&Box<RawValue>>) -> Option<bool> {
    let raw = v?;
    serde_json::from_str::<bool>(raw.get()).ok()
}

fn raw_strict_u64(v: &Box<RawValue>) -> Option<u64> {
    let s = v.get().trim();
    if s.is_empty() || !s.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    s.parse::<u64>().ok()
}

fn raw_id_string(v: &Box<RawValue>) -> Option<String> {
    let s = v.get().trim();
    if s.starts_with('"') {
        serde_json::from_str::<String>(s).ok()
    } else if s.bytes().all(|b| b.is_ascii_digit()) && !s.is_empty() {
        Some(s.to_string())
    } else {
        None
    }
}

fn raw_is_truthy(v: &Box<RawValue>) -> bool {
    match serde_json::from_str::<Value>(v.get()) {
        Ok(Value::Null) => false,
        Ok(Value::Bool(b)) => b,
        Ok(Value::Number(n)) => n.as_f64().map(|x| x != 0.0).unwrap_or(true),
        Ok(Value::String(s)) => !s.is_empty(),
        Ok(Value::Array(a)) => !a.is_empty(),
        Ok(Value::Object(o)) => !o.is_empty(),
        Err(_) => true,
    }
}
