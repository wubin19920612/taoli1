//! P0 紧急插队 + watch 独立 FIFO + P1 2ms latest-wins 合并出站队列。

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
pub const P1_FLUSH_INTERVAL_MS: u64 = 2;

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

        // P1 合并盘口按脏列表刷出。
        if !self.p1_dirty.is_empty() {
            let mut p1_records = Vec::with_capacity(self.p1_dirty.len());
            let dirty = std::mem::take(&mut self.p1_dirty);
            for idx in dirty {
                let slot_i = idx as usize;
                self.p1_dirty_mark[slot_i] = false;
                if let Some(rec) = self.p1_slots[slot_i].take() {
                    p1_records.push(rec);
                }
            }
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
        let mut rec_bufs: Vec<BytesMut> = Vec::with_capacity(records.len());
        for rec in records {
            let mut b = BytesMut::with_capacity(128);
            rec.encode_into(&mut b)?;
            rec_bufs.push(b);
        }

        let max_body = MAX_DATA_PAYLOAD_LEN as usize;
        let mut cursor = 0usize;
        while cursor < rec_bufs.len() {
            let mut chunk_end = cursor;
            let mut chunk_bytes = md_proto::BATCH_HEADER_SIZE;
            while chunk_end < rec_bufs.len() {
                let next_len = rec_bufs[chunk_end].len();
                if chunk_end > cursor && chunk_bytes + next_len > max_body {
                    break;
                }
                chunk_bytes += next_len;
                chunk_end += 1;
                if chunk_end - cursor >= u16::MAX as usize {
                    break;
                }
            }
            let has_more = chunk_end < rec_bufs.len();
            let mut payload = BytesMut::with_capacity(chunk_bytes);
            let hdr = BatchHeader {
                batch_mono_ns,
                record_count: (chunk_end - cursor) as u16,
                batch_flags: 0,
            };
            hdr.encode(&mut payload);
            for rec in &rec_bufs[cursor..chunk_end] {
                payload.extend_from_slice(rec);
            }
            let flags = base_flags | if has_more { FLAG_BATCH_CONT } else { 0 };
            let seq = self.alloc_data_seq();
            out.push(Frame::from_binary(
                MSG_BOOK_BATCH,
                flags,
                seq,
                payload.freeze(),
            )?);
            cursor = chunk_end;
        }
        Ok(())
    }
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
}
