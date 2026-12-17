//! P0 紧急插队 + watch 独立 FIFO + P1 可配置 latest-wins 合并出站队列。

use bytes::BytesMut;
use md_proto::{
    BatchHeader, FeedState, Frame, ProtoError, SlotEvent, TopRecord, TouchRecord,
    BOOK_FLAG_COALESCED, FLAG_BATCH_CONT, FLAG_URGENT, MAX_DATA_PAYLOAD_LEN, MSG_BOOK_BATCH,
    MSG_FEED_STATE, MSG_SLOT_EVENT, SLOT_EVENT_DISABLED, SLOT_EVENT_GAP, SLOT_EVENT_RESUB,
    SLOT_EVENT_SHARD_DOWN,
};
use std::collections::{HashMap, HashSet, VecDeque};
use thiserror::Error;

pub const P0_RING_CAP: usize = 4096;
pub const WATCH_FIFO_CAP: usize = 64;
pub const P1_FLUSH_DIRTY_THRESHOLD: usize = 64;
pub const P1_FLUSH_INTERVAL_MS: u64 = 6;
pub const P1_FLUSH_INTERVAL_MIN_MS: u64 = 1;
pub const P1_FLUSH_INTERVAL_MAX_MS: u64 = 10;
pub const P1_FLUSH_INTERVAL_ENV: &str = "CROSSEX_MD_P1_FLUSH_MS";

/// 解析 P1 刷批间隔（毫秒）：允许 `1..=10`，缺失或越界回退默认 `6ms`（设 `2` 可秒退原 2ms）。
/// 返回 `(effective_ms, invalid_input)`。
pub fn parse_p1_flush_interval_ms(raw: Option<&str>) -> (u64, bool) {
    let Some(raw_s) = raw else {
        return (P1_FLUSH_INTERVAL_MS, false);
    };
    let trimmed = raw_s.trim();
    if trimmed.is_empty() {
        return (P1_FLUSH_INTERVAL_MS, false);
    }
    match trimmed.parse::<u64>() {
        Ok(v) if (P1_FLUSH_INTERVAL_MIN_MS..=P1_FLUSH_INTERVAL_MAX_MS).contains(&v) => (v, false),
        _ => (P1_FLUSH_INTERVAL_MS, true),
    }
}

/// 读取环境变量 `CROSSEX_MD_P1_FLUSH_MS`，返回 `(effective_ms, ignored_invalid_raw)`。
pub fn resolve_p1_flush_interval_ms() -> (u64, Option<String>) {
    match std::env::var(P1_FLUSH_INTERVAL_ENV) {
        Ok(val) => {
            let (ms, invalid) = parse_p1_flush_interval_ms(Some(&val));
            (ms, if invalid { Some(val) } else { None })
        }
        Err(_) => (P1_FLUSH_INTERVAL_MS, None),
    }
}

#[derive(Debug, Error)]
pub enum OutboxError {
    #[error("p0 urgent ring overflow (cap={P0_RING_CAP})")]
    P0Overflow,
    #[error("protocol error: {0}")]
    Proto(#[from] ProtoError),
}

#[derive(Debug, Clone)]
pub enum BookUpdate {
    Top(TopRecord),
    Touch(TouchRecord),
}

impl BookUpdate {
    pub fn idx(&self) -> u32 {
        match self {
            BookUpdate::Top(r) => r.idx,
            BookUpdate::Touch(r) => r.idx,
        }
    }

    pub fn slot_epoch(&self) -> u32 {
        match self {
            BookUpdate::Top(r) => r.slot_epoch,
            BookUpdate::Touch(r) => r.slot_epoch,
        }
    }

    pub fn rust_shard_epoch(&self) -> u32 {
        match self {
            BookUpdate::Top(r) => r.rust_shard_epoch,
            BookUpdate::Touch(r) => r.rust_shard_epoch,
        }
    }

    pub fn exch_ms(&self) -> u64 {
        match self {
            BookUpdate::Top(r) => r.exch_ms,
            BookUpdate::Touch(r) => r.exch_ms,
        }
    }

    fn record_flags(&self) -> u16 {
        match self {
            BookUpdate::Top(r) => r.record_flags,
            BookUpdate::Touch(r) => r.record_flags,
        }
    }

    fn encode_into(&self, dst: &mut BytesMut) -> Result<(), ProtoError> {
        match self {
            BookUpdate::Top(r) => r.encode(dst),
            BookUpdate::Touch(r) => {
                r.encode(dst);
                Ok(())
            }
        }
    }
}

/// 合并队列：P0 环上限 256（溢出即 fail-closed 断连），watch 键独立 64 帧 FIFO 不合并，
/// 普通槽按 idx 做 latest-wins 覆写并按位 OR 保留变更标志。
pub struct CoalescingOutbox {
    p0: VecDeque<Frame>,
    watch_set: HashSet<u32>,
    watch_fifos: HashMap<u32, VecDeque<BookUpdate>>,
    p1_slots: Vec<Option<BookUpdate>>,
    p1_dirty: Vec<u32>,
    p1_dirty_mark: Vec<bool>,
    p1_feed_states: HashMap<u32, FeedState>,
    next_data_seq: u64,
}

impl Default for CoalescingOutbox {
    fn default() -> Self {
        Self::new()
    }
}

impl CoalescingOutbox {
    pub fn new() -> Self {
        Self {
            p0: VecDeque::with_capacity(P0_RING_CAP),
            watch_set: HashSet::new(),
            watch_fifos: HashMap::new(),
            p1_slots: Vec::new(),
            p1_dirty: Vec::new(),
            p1_dirty_mark: Vec::new(),
            p1_feed_states: HashMap::new(),
            next_data_seq: 1,
        }
    }

    pub fn set_watch(&mut self, indices: impl IntoIterator<Item = u32>) {
        let new_watch: HashSet<u32> = indices.into_iter().collect();

        // 退出 watch 的键：将尚未刷出的 FIFO 残留按顺序合并回 P1 槽，避免丢帧或新旧乱序。
        let leaving: Vec<u32> = self
            .watch_set
            .iter()
            .copied()
            .filter(|k| !new_watch.contains(k))
            .collect();
        for idx in leaving {
            if let Some(mut q) = self.watch_fifos.remove(&idx) {
                let mut merged: Option<BookUpdate> = None;
                while let Some(rec) = q.pop_front() {
                    merged = Some(match merged {
                        None => rec,
                        Some(prev) => merge_latest_wins(prev, rec),
                    });
                }
                if let Some(upd) = merged {
                    let slot_i = idx as usize;
                    if slot_i >= self.p1_slots.len() {
                        let new_len = slot_i + 1;
                        self.p1_slots.resize(new_len, None);
                        self.p1_dirty_mark.resize(new_len, false);
                    }
                    let combined = match self.p1_slots[slot_i].take() {
                        None => upd,
                        Some(prev) => merge_latest_wins(prev, upd),
                    };
                    self.p1_slots[slot_i] = Some(combined);
                    if !self.p1_dirty_mark[slot_i] {
                        self.p1_dirty_mark[slot_i] = true;
                        self.p1_dirty.push(idx);
                    }
                }
            }
        }

        // 新进入 watch 的键：若 P1 槽已有早先待发更新，立即移至其 watch FIFO 队首，
        // 严防 drain_frames 先刷 watch 新帧再刷 P1 旧帧导致对冲腿触发 recv_mono 倒退失明。
        for &idx in &new_watch {
            let slot_i = idx as usize;
            if slot_i < self.p1_slots.len() {
                if let Some(prev) = self.p1_slots[slot_i].take() {
                    self.p1_dirty_mark[slot_i] = false;
                    let q = self
                        .watch_fifos
                        .entry(idx)
                        .or_insert_with(|| VecDeque::with_capacity(WATCH_FIFO_CAP));
                    if q.len() < WATCH_FIFO_CAP {
                        q.push_front(prev);
                    }
                }
            }
        }

        self.watch_set = new_watch;
        self.watch_fifos.retain(|k, _| self.watch_set.contains(k));
    }

    pub fn p0_len(&self) -> usize {
        self.p0.len()
    }

    pub fn p1_dirty_len(&self) -> usize {
        self.p1_dirty.len()
    }

    pub fn has_watch_pending(&self) -> bool {
        self.watch_fifos.values().any(|q| !q.is_empty())
    }

    pub fn should_flush_immediately(&self) -> bool {
        !self.p0.is_empty()
            || self.has_watch_pending()
            || self.p1_dirty.len() >= P1_FLUSH_DIRTY_THRESHOLD
    }

    pub fn has_any_pending(&self) -> bool {
        !self.p0.is_empty()
            || self.has_watch_pending()
            || !self.p1_dirty.is_empty()
            || !self.p1_feed_states.is_empty()
    }

    fn alloc_data_seq(&mut self) -> u64 {
        let seq = self.next_data_seq;
        self.next_data_seq = self.next_data_seq.wrapping_add(1);
        seq
    }

    /// 入队 P0 紧急控制帧或响应帧（满 256 直接返回 `P0Overflow` 触发 fail-closed 断连）。
    pub fn push_p0_frame(&mut self, mut frame: Frame) -> Result<(), OutboxError> {
        if self.p0.len() >= P0_RING_CAP {
            return Err(OutboxError::P0Overflow);
        }
        frame.header.flags |= FLAG_URGENT;
        if md_proto::is_data_msg(frame.header.msg_type) && frame.header.seq_or_req_id == 0 {
            frame.header.seq_or_req_id = self.alloc_data_seq();
        }
        self.p0.push_back(frame);
        Ok(())
    }

    /// 入队 P0 槽异常事件（如 gap/ts_anomaly/shard_down），同时清除该槽残留的旧盘口避免无效转发。
    pub fn push_slot_event(&mut self, ev: SlotEvent) -> Result<(), OutboxError> {
        let mut buf = BytesMut::with_capacity(md_proto::SLOT_EVENT_SIZE);
        ev.encode(&mut buf);
        let seq = self.alloc_data_seq();
        let frame = Frame::from_binary(MSG_SLOT_EVENT, FLAG_URGENT, seq, buf.freeze())?;
        if self.p0.len() >= P0_RING_CAP {
            return Err(OutboxError::P0Overflow);
        }
        if matches!(
            ev.kind,
            SLOT_EVENT_GAP | SLOT_EVENT_RESUB | SLOT_EVENT_SHARD_DOWN | SLOT_EVENT_DISABLED
        ) {
            self.watch_fifos.remove(&ev.idx);
            let slot_i = ev.idx as usize;
            if slot_i < self.p1_slots.len() {
                self.p1_slots[slot_i] = None;
                self.p1_dirty_mark[slot_i] = false;
            }
        }
        self.p0.push_back(frame);
        Ok(())
    }

    /// 入队分片状态（P1 按 shard_index latest-wins 覆写）。
    pub fn push_feed_state(&mut self, fs: FeedState) {
        self.p1_feed_states.insert(fs.shard_index, fs);
    }

    /// 入队盘口更新：watch 键进独立 64 帧 FIFO 不合并（溢出直接发 SLOT_EVENT(gap)）；
    /// 非 watch 键进 P1 latest-wins 槽并按位 OR 保留变更标志。
    pub fn push_book_update(
        &mut self,
        update: BookUpdate,
        now_mono_ns: u64,
    ) -> Result<(), OutboxError> {
        let idx = update.idx();
        if self.watch_set.contains(&idx) {
            let q = self
                .watch_fifos
                .entry(idx)
                .or_insert_with(|| VecDeque::with_capacity(WATCH_FIFO_CAP));
            if q.len() >= WATCH_FIFO_CAP {
                // watch FIFO 溢出严禁静默合并，必须立即清除积压并下发 P0 gap 触发 maker_urgent。
                q.clear();
                let ev = SlotEvent {
                    idx,
                    slot_epoch: update.slot_epoch(),
                    rust_shard_epoch: update.rust_shard_epoch(),
                    kind: SLOT_EVENT_GAP,
                    flags: 0,
                    exch_stamp_ms: update.exch_ms(),
                    event_mono_ns: now_mono_ns,
                };
                return self.push_slot_event(ev);
            }
            q.push_back(update);
            return Ok(());
        }

        let slot_i = idx as usize;
        if slot_i >= self.p1_slots.len() {
            let new_len = slot_i + 1;
            self.p1_slots.resize(new_len, None);
            self.p1_dirty_mark.resize(new_len, false);
        }
        let merged = match self.p1_slots[slot_i].take() {
            None => update,
            Some(prev) => merge_latest_wins(prev, update),
        };
        self.p1_slots[slot_i] = Some(merged);
        if !self.p1_dirty_mark[slot_i] {
            self.p1_dirty_mark[slot_i] = true;
            self.p1_dirty.push(idx);
        }
        Ok(())
    }

    /// 刷出全部待发送帧：严格保证 P0 → watch FIFO（P0 不合并）→ P1 合并盘口批 → P1 分片状态。
    pub fn drain_frames(&mut self, batch_mono_ns: u64) -> Result<Vec<Frame>, OutboxError> {
        let mut out = Vec::new();
        while let Some(frame) = self.p0.pop_front() {
            out.push(frame);
        }

        // Watch 键逐帧按 FIFO 刷出（带 FLAG_URGENT，不合并，按 64KiB 分批封装）。
        if !self.watch_fifos.is_empty() {
            let mut watch_records = Vec::new();
            let mut watch_keys: Vec<u32> = self.watch_fifos.keys().copied().collect();
            watch_keys.sort_unstable();
            for key in watch_keys {
                if let Some(q) = self.watch_fifos.get_mut(&key) {
                    while let Some(rec) = q.pop_front() {
                        watch_records.push(rec);
                    }
                }
            }
            if !watch_records.is_empty() {
                self.pack_book_batches(&watch_records, batch_mono_ns, FLAG_URGENT, &mut out)?;
            }
        }

        // P1 合并盘口按脏列表刷出（复用 p1_dirty 容量避免逐批重分配）。
        if !self.p1_dirty.is_empty() {
            let mut p1_records = Vec::with_capacity(self.p1_dirty.len());
            let mut dirty = std::mem::take(&mut self.p1_dirty);
            for &idx in &dirty {
                let slot_i = idx as usize;
                self.p1_dirty_mark[slot_i] = false;
                if let Some(rec) = self.p1_slots[slot_i].take() {
                    p1_records.push(rec);
                }
            }
            dirty.clear();
            self.p1_dirty = dirty;
            if !p1_records.is_empty() {
                self.pack_book_batches(&p1_records, batch_mono_ns, 0, &mut out)?;
            }
        }

        // P1 分片状态。
        if !self.p1_feed_states.is_empty() {
            let mut shards: Vec<u32> = self.p1_feed_states.keys().copied().collect();
            shards.sort_unstable();
            for shard_idx in shards {
                if let Some(fs) = self.p1_feed_states.remove(&shard_idx) {
                    let mut buf = BytesMut::with_capacity(md_proto::FEED_STATE_SIZE);
                    fs.encode(&mut buf);
                    let seq = self.alloc_data_seq();
                    out.push(Frame::from_binary(MSG_FEED_STATE, 0, seq, buf.freeze())?);
                }
            }
        }

        Ok(out)
    }

    fn pack_book_batches(
        &mut self,
        records: &[BookUpdate],
        batch_mono_ns: u64,
        base_flags: u8,
        out: &mut Vec<Frame>,
    ) -> Result<(), OutboxError> {
        self.pack_book_batches_with_limit(
            records,
            batch_mono_ns,
            base_flags,
            MAX_DATA_PAYLOAD_LEN as usize,
            out,
        )
    }

    /// WP-5D 单遍直写批封装：消除 `Vec<BytesMut>` 二次拷贝，同时严格保留
    /// `count_in_chunk == 0` 单记录超限 `ProtoError::PayloadTooLarge` 契约（P1-3）。
    fn pack_book_batches_with_limit(
        &mut self,
        records: &[BookUpdate],
        batch_mono_ns: u64,
        base_flags: u8,
        max_body_limit: usize,
        out: &mut Vec<Frame>,
    ) -> Result<(), OutboxError> {
        if records.is_empty() {
            return Ok(());
        }
        let max_body = max_body_limit.min(MAX_DATA_PAYLOAD_LEN as usize);
        let init_cap = (md_proto::BATCH_HEADER_SIZE + records.len().saturating_mul(160))
            .min(max_body.max(md_proto::BATCH_HEADER_SIZE));
        let mut payload = new_batch_buf(batch_mono_ns, init_cap);
        let mut count_in_chunk: u16 = 0;

        for (i, rec) in records.iter().enumerate() {
            if count_in_chunk == u16::MAX {
                let frame = self.finish_batch_frame(payload, count_in_chunk, base_flags, true)?;
                out.push(frame);
                let rem_cap = (md_proto::BATCH_HEADER_SIZE
                    + (records.len() - i).saturating_mul(160))
                .min(max_body.max(md_proto::BATCH_HEADER_SIZE));
                payload = new_batch_buf(batch_mono_ns, rem_cap);
                count_in_chunk = 0;
            }

            let mark = payload.len();
            rec.encode_into(&mut payload)?;
            let rec_len = payload.len() - mark;

            if payload.len() > max_body {
                if count_in_chunk == 0 || md_proto::BATCH_HEADER_SIZE + rec_len > max_body {
                    return Err(OutboxError::Proto(ProtoError::PayloadTooLarge {
                        msg_type: MSG_BOOK_BATCH,
                        len: (md_proto::BATCH_HEADER_SIZE + rec_len).min(u32::MAX as usize) as u32,
                        limit: max_body.min(u32::MAX as usize) as u32,
                    }));
                }
                let next_cap = (md_proto::BATCH_HEADER_SIZE
                    + rec_len.max((records.len() - i).saturating_mul(160)))
                .min(max_body);
                let mut next_payload = new_batch_buf(batch_mono_ns, next_cap);
                next_payload.extend_from_slice(&payload[mark..]);
                payload.truncate(mark);

                let frame = self.finish_batch_frame(payload, count_in_chunk, base_flags, true)?;
                out.push(frame);

                payload = next_payload;
                count_in_chunk = 1;
            } else {
                count_in_chunk += 1;
            }
        }

        if count_in_chunk > 0 {
            let frame = self.finish_batch_frame(payload, count_in_chunk, base_flags, false)?;
            out.push(frame);
        }
        Ok(())
    }

    fn finish_batch_frame(
        &mut self,
        mut payload: BytesMut,
        count_in_chunk: u16,
        base_flags: u8,
        has_more: bool,
    ) -> Result<Frame, OutboxError> {
        debug_assert!(payload.len() >= md_proto::BATCH_HEADER_SIZE);
        // 回填 BatchHeader.record_count（偏移 8..10，little-endian u16）
        payload[8..10].copy_from_slice(&count_in_chunk.to_le_bytes());
        debug_assert_eq!(
            BatchHeader::decode(&payload).map(|h| h.record_count).ok(),
            Some(count_in_chunk)
        );
        let flags = base_flags | if has_more { FLAG_BATCH_CONT } else { 0 };
        let seq = self.alloc_data_seq();
        Ok(Frame::from_binary(
            MSG_BOOK_BATCH,
            flags,
            seq,
            payload.freeze(),
        )?)
    }
}

fn new_batch_buf(batch_mono_ns: u64, cap_hint: usize) -> BytesMut {
    let mut buf = BytesMut::with_capacity(cap_hint.max(md_proto::BATCH_HEADER_SIZE));
    BatchHeader {
        batch_mono_ns,
        record_count: 0,
        batch_flags: 0,
    }
    .encode(&mut buf);
    buf
}

fn merge_latest_wins(prev: BookUpdate, next: BookUpdate) -> BookUpdate {
    let prev_flags = prev.record_flags();
    let merged_flags = prev_flags | next.record_flags() | BOOK_FLAG_COALESCED;
    match (prev, next) {
        (_, BookUpdate::Top(mut n)) => {
            n.record_flags = merged_flags;
            BookUpdate::Top(n)
        }
        (BookUpdate::Top(mut p), BookUpdate::Touch(n)) => {
            // 若新帧与旧帧跨 epoch，丢弃旧顶档直接退回 Touch；同 epoch 则保留顶档字面量并刷新时间戳与标志。
            if p.slot_epoch == n.slot_epoch && p.rust_shard_epoch == n.rust_shard_epoch {
                p.record_flags = merged_flags;
                p.revision = n.revision;
                p.recv_mono_ns = n.recv_mono_ns;
                p.recv_wall_ns = n.recv_wall_ns;
                p.exch_ms = n.exch_ms;
                p.exch_seq = n.exch_seq;
                BookUpdate::Top(p)
            } else {
                let mut t = n;
                t.record_flags = merged_flags;
                BookUpdate::Touch(t)
            }
        }
        (BookUpdate::Touch(_), BookUpdate::Touch(mut n)) => {
            n.record_flags = merged_flags;
            BookUpdate::Touch(n)
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use bytes::Bytes;
    use md_proto::{
        RawLevel, BOOK_FLAG_CHANGED, BOOK_FLAG_DEPTH_CHANGED, BOOK_FLAG_TOP_PX_CHANGED,
    };

    fn sample_top(idx: u32, rev: u64, flags: u16) -> BookUpdate {
        BookUpdate::Top(TopRecord {
            idx,
            slot_epoch: 1,
            rust_shard_epoch: 1,
            record_flags: flags,
            revision: rev,
            recv_mono_ns: rev * 1000,
            recv_wall_ns: 1_800_000_000_000_000_000,
            exch_ms: 1_800_000_000_000 + rev,
            exch_seq: rev,
            bids: vec![RawLevel {
                px: Bytes::from_static(b"100.0"),
                qty: Bytes::from_static(b"5"),
            }],
            asks: vec![RawLevel {
                px: Bytes::from_static(b"101.0"),
                qty: Bytes::from_static(b"6"),
            }],
        })
    }

    #[test]
    fn p1_coalescing_preserves_flags_and_latest_revision() {
        let mut ob = CoalescingOutbox::new();
        ob.push_book_update(sample_top(3, 1, BOOK_FLAG_TOP_PX_CHANGED), 10)
            .unwrap();
        ob.push_book_update(sample_top(3, 2, BOOK_FLAG_DEPTH_CHANGED), 20)
            .unwrap();
        assert_eq!(ob.p1_dirty_len(), 1);
        let frames = ob.drain_frames(30).unwrap();
        assert_eq!(frames.len(), 1);
        assert_eq!(frames[0].header.msg_type, MSG_BOOK_BATCH);
        assert_eq!(frames[0].header.seq_or_req_id, 1);
        let bh = BatchHeader::decode(&frames[0].payload).unwrap();
        assert_eq!(bh.record_count, 1);
        let (rec, _) = TopRecord::decode(&frames[0].payload[md_proto::BATCH_HEADER_SIZE..]).unwrap();
        assert_eq!(rec.revision, 2);
        assert_eq!(
            rec.record_flags,
            BOOK_FLAG_TOP_PX_CHANGED | BOOK_FLAG_DEPTH_CHANGED | BOOK_FLAG_COALESCED
        );
    }

    #[test]
    fn watch_key_fifo_never_coalesces_and_emits_gap_on_overflow() {
        let mut ob = CoalescingOutbox::new();
        ob.set_watch([7]);
        for i in 1..=WATCH_FIFO_CAP as u64 {
            ob.push_book_update(sample_top(7, i, BOOK_FLAG_CHANGED), i * 100)
                .unwrap();
        }
        // 第 65 帧触发独立 FIFO 溢出，转成 P0 SLOT_EVENT(gap)
        ob.push_book_update(sample_top(7, 65, BOOK_FLAG_CHANGED), 6500)
            .unwrap();
        let frames = ob.drain_frames(7000).unwrap();
        assert_eq!(frames.len(), 1);
        assert_eq!(frames[0].header.msg_type, MSG_SLOT_EVENT);
        let ev = SlotEvent::decode(&frames[0].payload).unwrap();
        assert_eq!(ev.idx, 7);
        assert_eq!(ev.kind, SLOT_EVENT_GAP);
    }

    #[test]
    fn p0_ring_overflow_returns_error() {
        let mut ob = CoalescingOutbox::new();
        for i in 0..P0_RING_CAP {
            let f = Frame::from_binary(MSG_FEED_STATE, 0, i as u64, Bytes::from(vec![0u8; 32]))
                .unwrap();
            ob.push_p0_frame(f).unwrap();
        }
        let extra = Frame::from_binary(MSG_FEED_STATE, 0, 999, Bytes::from(vec![0u8; 32])).unwrap();
        assert!(matches!(ob.push_p0_frame(extra), Err(OutboxError::P0Overflow)));
    }

    #[test]
    fn set_watch_promotes_pending_p1_preserving_monotonic_order() {
        let mut ob = CoalescingOutbox::new();
        // 先作为普通 P1 槽入队 rev=1 (mono=1000)
        ob.push_book_update(sample_top(9, 1, BOOK_FLAG_CHANGED), 1000)
            .unwrap();
        // 随后该合约进入 watch 集合，再收到 rev=2 (mono=2000)
        ob.set_watch([9]);
        ob.push_book_update(sample_top(9, 2, BOOK_FLAG_TOP_PX_CHANGED), 2000)
            .unwrap();
        let frames = ob.drain_frames(3000).unwrap();
        assert_eq!(frames.len(), 1);
        assert_eq!(frames[0].header.msg_type, MSG_BOOK_BATCH);
        let bh = BatchHeader::decode(&frames[0].payload).unwrap();
        assert_eq!(bh.record_count, 2);
        let (r1, used1) = TopRecord::decode(&frames[0].payload[md_proto::BATCH_HEADER_SIZE..]).unwrap();
        let (r2, _) = TopRecord::decode(&frames[0].payload[md_proto::BATCH_HEADER_SIZE + used1..]).unwrap();
        assert_eq!(r1.revision, 1);
        assert_eq!(r2.revision, 2);
        assert!(r1.recv_mono_ns < r2.recv_mono_ns);
    }

    #[test]
    fn shard_down_clears_stale_pending_p1_and_watch_updates() {
        let mut ob = CoalescingOutbox::new();
        ob.push_book_update(sample_top(4, 1, BOOK_FLAG_CHANGED), 1000)
            .unwrap();
        ob.push_slot_event(SlotEvent {
            idx: 4,
            slot_epoch: 1,
            rust_shard_epoch: 1,
            kind: SLOT_EVENT_SHARD_DOWN,
            flags: 0,
            exch_stamp_ms: 0,
            event_mono_ns: 2000,
        })
        .unwrap();
        let frames = ob.drain_frames(3000).unwrap();
        assert_eq!(frames.len(), 1);
        assert_eq!(frames[0].header.msg_type, MSG_SLOT_EVENT);
    }

    #[test]
    fn single_record_exceeding_limit_returns_payload_too_large() {
        let mut ob = CoalescingOutbox::new();
        let big_rec = sample_top(1, 1, BOOK_FLAG_CHANGED);
        let mut measure = BytesMut::new();
        big_rec.encode_into(&mut measure).unwrap();
        let single_total = md_proto::BATCH_HEADER_SIZE + measure.len();

        // count_in_chunk == 0：单条记录即超限 -> 必须严格返回 ProtoError::PayloadTooLarge（P1-3）
        let mut out = Vec::new();
        let err = ob
            .pack_book_batches_with_limit(
                std::slice::from_ref(&big_rec),
                100,
                0,
                single_total - 1,
                &mut out,
            )
            .unwrap_err();
        assert!(matches!(
            err,
            OutboxError::Proto(ProtoError::PayloadTooLarge {
                msg_type: MSG_BOOK_BATCH,
                ..
            })
        ));
        assert!(out.is_empty());

        // count_in_chunk > 0 后紧跟单条自身超限记录 -> 同样返回 PayloadTooLarge（不死循环、不伪造残包）
        let touch = BookUpdate::Touch(TouchRecord {
            idx: 2,
            slot_epoch: 1,
            rust_shard_epoch: 1,
            record_flags: 0,
            revision: 1,
            recv_mono_ns: 100,
            recv_wall_ns: 1_800_000_000_000_000_000,
            exch_ms: 1_800_000_000_001,
            exch_seq: 1,
        });
        let mut touch_buf = BytesMut::new();
        touch.encode_into(&mut touch_buf).unwrap();
        let limit_fits_touch_only = md_proto::BATCH_HEADER_SIZE + touch_buf.len();
        assert!(limit_fits_touch_only < single_total);
        let mut out2 = Vec::new();
        let err2 = ob
            .pack_book_batches_with_limit(
                &[touch, big_rec],
                200,
                0,
                limit_fits_touch_only,
                &mut out2,
            )
            .unwrap_err();
        assert!(matches!(
            err2,
            OutboxError::Proto(ProtoError::PayloadTooLarge {
                msg_type: MSG_BOOK_BATCH,
                ..
            })
        ));
    }

    #[test]
    fn single_pass_pack_multi_chunk_exact_boundary_and_cont_flag() {
        let mut ob = CoalescingOutbox::new();
        let r1 = sample_top(1, 1, BOOK_FLAG_CHANGED);
        let r2 = sample_top(2, 2, BOOK_FLAG_TOP_PX_CHANGED);
        let r3 = sample_top(3, 3, BOOK_FLAG_DEPTH_CHANGED);
        let mut m = BytesMut::new();
        r1.encode_into(&mut m).unwrap();
        let rec_len = m.len();

        // 恰好容纳 2 条的边界：2 条进 1 批无 FLAG_BATCH_CONT；第 3 条切出第 2 批，第 1 批带 FLAG_BATCH_CONT
        let exact_two = md_proto::BATCH_HEADER_SIZE + rec_len * 2;
        let mut two_out = Vec::new();
        ob.pack_book_batches_with_limit(&[r1.clone(), r2.clone()], 500, 0, exact_two, &mut two_out)
            .unwrap();
        assert_eq!(two_out.len(), 1);
        assert_eq!(two_out[0].header.flags & FLAG_BATCH_CONT, 0);
        assert_eq!(BatchHeader::decode(&two_out[0].payload).unwrap().record_count, 2);

        let mut three_out = Vec::new();
        ob.pack_book_batches_with_limit(
            &[r1.clone(), r2.clone(), r3.clone()],
            600,
            FLAG_URGENT,
            exact_two,
            &mut three_out,
        )
        .unwrap();
        assert_eq!(three_out.len(), 2);
        assert_eq!(three_out[0].header.flags, FLAG_URGENT | FLAG_BATCH_CONT);
        assert_eq!(three_out[1].header.flags, FLAG_URGENT);
        assert_eq!(BatchHeader::decode(&three_out[0].payload).unwrap().record_count, 2);
        assert_eq!(BatchHeader::decode(&three_out[1].payload).unwrap().record_count, 1);
        assert_eq!(three_out[0].header.seq_or_req_id + 1, three_out[1].header.seq_or_req_id);

        // 真实 64KiB 跨批拆分（1000 条 TopRecord ≈ 80KiB > 64KiB）完整往返解码核验
        let mut ob_big = CoalescingOutbox::new();
        for i in 0..1000u32 {
            ob_big
                .push_book_update(sample_top(i, (i as u64) + 1, BOOK_FLAG_CHANGED), 1000)
                .unwrap();
        }
        let frames = ob_big.drain_frames(2000).unwrap();
        assert!(frames.len() >= 2);
        let mut decoded_count = 0usize;
        for (fi, f) in frames.iter().enumerate() {
            assert_eq!(f.header.msg_type, MSG_BOOK_BATCH);
            assert!(f.payload.len() <= MAX_DATA_PAYLOAD_LEN as usize);
            let is_last = fi + 1 == frames.len();
            assert_eq!(f.header.flags & FLAG_BATCH_CONT != 0, !is_last);
            let bh = BatchHeader::decode(&f.payload).unwrap();
            let mut off = md_proto::BATCH_HEADER_SIZE;
            for _ in 0..bh.record_count {
                let (rec, used) = TopRecord::decode(&f.payload[off..]).unwrap();
                assert_eq!(rec.idx, decoded_count as u32);
                assert_eq!(rec.revision, (decoded_count as u64) + 1);
                off += used;
                decoded_count += 1;
            }
            assert_eq!(off, f.payload.len());
        }
        assert_eq!(decoded_count, 1000);
    }

    #[test]
    fn p1_flush_interval_env_parsing_bounds_and_2ms_rollback() {
        assert_eq!(P1_FLUSH_INTERVAL_MS, 6);
        assert_eq!(parse_p1_flush_interval_ms(None), (6, false));
        assert_eq!(parse_p1_flush_interval_ms(Some("")), (6, false));
        assert_eq!(parse_p1_flush_interval_ms(Some("  ")), (6, false));
        assert_eq!(parse_p1_flush_interval_ms(Some("6")), (6, false));
        assert_eq!(parse_p1_flush_interval_ms(Some("2")), (2, false));
        assert_eq!(parse_p1_flush_interval_ms(Some("1")), (1, false));
        assert_eq!(parse_p1_flush_interval_ms(Some("10")), (10, false));
        assert_eq!(parse_p1_flush_interval_ms(Some("0")), (6, true));
        assert_eq!(parse_p1_flush_interval_ms(Some("11")), (6, true));
        assert_eq!(parse_p1_flush_interval_ms(Some("-2")), (6, true));
        assert_eq!(parse_p1_flush_interval_ms(Some("abc")), (6, true));
    }

    #[test]
    fn watch_set_and_sentinel_round_always_urgent_immediate() {
        let mut ob = CoalescingOutbox::new();
        ob.set_watch([42]);
        ob.push_book_update(sample_top(42, 1, BOOK_FLAG_TOP_PX_CHANGED), 100)
            .unwrap();
        assert!(ob.should_flush_immediately());
        let watch_frames = ob.drain_frames(200).unwrap();
        assert_eq!(watch_frames.len(), 1);
        assert_eq!(watch_frames[0].header.msg_type, MSG_BOOK_BATCH);
        assert_ne!(watch_frames[0].header.flags & FLAG_URGENT, 0);

        // 普通 P1 单槽未达 64 脏阈值 -> 不立即刷新，等待 p1_tick (6ms)
        ob.push_book_update(sample_top(7, 1, BOOK_FLAG_CHANGED), 300)
            .unwrap();
        assert!(!ob.should_flush_immediately());

        // MSG_SENTINEL_ROUND 走 P0 -> 恒为 0ms 立即唤醒且带 FLAG_URGENT
        let sentinel_frame = Frame::from_binary(
            md_proto::MSG_SENTINEL_ROUND,
            FLAG_URGENT,
            0,
            Bytes::from_static(b"{}"),
        )
        .unwrap();
        ob.push_p0_frame(sentinel_frame).unwrap();
        assert!(ob.should_flush_immediately());
        let drained = ob.drain_frames(400).unwrap();
        assert_eq!(drained[0].header.msg_type, md_proto::MSG_SENTINEL_ROUND);
        assert_ne!(drained[0].header.flags & FLAG_URGENT, 0);
    }
}
