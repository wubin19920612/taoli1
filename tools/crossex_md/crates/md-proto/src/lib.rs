//! `crossex-md` 与 Python `crossex-exec` 共享 UDS 协议帧与编解码定义。

pub mod clock;

use bytes::{BufMut, Bytes, BytesMut};
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;
use thiserror::Error;

include!(concat!(env!("OUT_DIR"), "/layout.rs"));

#[derive(Debug, Error)]
pub enum ProtoError {
    #[error("invalid frame magic: 0x{0:02x}")]
    InvalidMagic(u8),
    #[error("unsupported protocol version: {0}")]
    UnsupportedVersion(u8),
    #[error("unknown msg_type: 0x{0:02x}")]
    UnknownMsgType(u8),
    #[error("payload too large ({len} > {limit}) for msg_type 0x{msg_type:02x}")]
    PayloadTooLarge { msg_type: u8, len: u32, limit: u32 },
    #[error("truncated buffer: need {need}, have {have}")]
    Truncated { need: usize, have: usize },
    #[error("invalid binary record: {0}")]
    InvalidRecord(&'static str),
    #[error("json codec error: {0}")]
    Json(#[from] serde_json::Error),
}

pub type Result<T> = std::result::Result<T, ProtoError>;

/// 按消息类别返回协议允许的最大载荷字节数。
pub fn max_payload_len_for(msg_type: u8) -> Result<u32> {
    match msg_type {
        MSG_BOOK_BATCH | MSG_SLOT_EVENT | MSG_FEED_STATE => Ok(MAX_DATA_PAYLOAD_LEN),
        MSG_SHADOW_TICKER_TEE => Ok(MAX_TEE_PAYLOAD_LEN),
        MSG_HELLO
        | MSG_WELCOME
        | MSG_CATALOG_UPSERT
        | MSG_SUBSCRIBE
        | MSG_UNSUBSCRIBE
        | MSG_SET_LIGHTER_ROUTING
        | MSG_SET_WATCH
        | MSG_SENTINEL_CATALOG
        | MSG_SENTINEL_BASELINE
        | MSG_SENTINEL_HOTPARAMS
        | MSG_SENTINEL_RECORD_REJECT
        | MSG_VENUE_RATE_LIMIT
        | MSG_SUB_ACK
        | MSG_UNSUB_ACK
        | MSG_SUB_FAIL
        | MSG_SENTINEL_ROUND
        | MSG_SENTINEL_TEE_RESULT
        | MSG_PING
        | MSG_PONG
        | MSG_GOODBYE => Ok(MAX_CTRL_PAYLOAD_LEN),
        other => Err(ProtoError::UnknownMsgType(other)),
    }
}

pub fn is_data_msg(msg_type: u8) -> bool {
    matches!(msg_type, MSG_BOOK_BATCH | MSG_SLOT_EVENT | MSG_FEED_STATE)
}

pub fn venue_name_to_id(name: &str) -> Option<u8> {
    match name {
        "binance" => Some(VENUE_BINANCE),
        "bybit" => Some(VENUE_BYBIT),
        "okx" => Some(VENUE_OKX),
        "gate" => Some(VENUE_GATE),
        "bitget" => Some(VENUE_BITGET),
        "aster" => Some(VENUE_ASTER),
        "hyperliquid" => Some(VENUE_HYPERLIQUID),
        "lighter" => Some(VENUE_LIGHTER),
        _ => None,
    }
}

pub fn venue_id_to_name(id: u8) -> Option<&'static str> {
    match id {
        VENUE_BINANCE => Some("binance"),
        VENUE_BYBIT => Some("bybit"),
        VENUE_OKX => Some("okx"),
        VENUE_GATE => Some("gate"),
        VENUE_BITGET => Some("bitget"),
        VENUE_ASTER => Some("aster"),
        VENUE_HYPERLIQUID => Some("hyperliquid"),
        VENUE_LIGHTER => Some("lighter"),
        _ => None,
    }
}

/// 16B 通用帧头（`<IBBBBQ`）。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct FrameHeader {
    pub payload_len: u32,
    pub magic: u8,
    pub version: u8,
    pub msg_type: u8,
    pub flags: u8,
    pub seq_or_req_id: u64,
}

impl FrameHeader {
    pub fn new(msg_type: u8, flags: u8, seq_or_req_id: u64, payload_len: u32) -> Self {
        Self {
            payload_len,
            magic: FRAME_MAGIC,
            version: PROTOCOL_VERSION,
            msg_type,
            flags,
            seq_or_req_id,
        }
    }

    pub fn encode(&self, dst: &mut BytesMut) {
        dst.put_u32_le(self.payload_len);
        dst.put_u8(self.magic);
        dst.put_u8(self.version);
        dst.put_u8(self.msg_type);
        dst.put_u8(self.flags);
        dst.put_u64_le(self.seq_or_req_id);
    }

    pub fn to_bytes(&self) -> [u8; FRAME_HEADER_SIZE] {
        let mut buf = [0u8; FRAME_HEADER_SIZE];
        buf[0..4].copy_from_slice(&self.payload_len.to_le_bytes());
        buf[4] = self.magic;
        buf[5] = self.version;
        buf[6] = self.msg_type;
        buf[7] = self.flags;
        buf[8..16].copy_from_slice(&self.seq_or_req_id.to_le_bytes());
        buf
    }

    pub fn decode(src: &[u8]) -> Result<Self> {
        if src.len() < FRAME_HEADER_SIZE {
            return Err(ProtoError::Truncated {
                need: FRAME_HEADER_SIZE,
                have: src.len(),
            });
        }
        let payload_len = u32::from_le_bytes([src[0], src[1], src[2], src[3]]);
        let magic = src[4];
        let version = src[5];
        let msg_type = src[6];
        let flags = src[7];
        let seq_or_req_id = u64::from_le_bytes([
            src[8], src[9], src[10], src[11], src[12], src[13], src[14], src[15],
        ]);
        if magic != FRAME_MAGIC {
            return Err(ProtoError::InvalidMagic(magic));
        }
        if version != PROTOCOL_VERSION {
            return Err(ProtoError::UnsupportedVersion(version));
        }
        let limit = max_payload_len_for(msg_type)?;
        if payload_len > limit {
            return Err(ProtoError::PayloadTooLarge {
                msg_type,
                len: payload_len,
                limit,
            });
        }
        Ok(Self {
            payload_len,
            magic,
            version,
            msg_type,
            flags,
            seq_or_req_id,
        })
    }
}

#[derive(Debug, Clone)]
pub struct Frame {
    pub header: FrameHeader,
    pub payload: Bytes,
}

impl Frame {
    pub fn from_json<T: Serialize>(
        msg_type: u8,
        flags: u8,
        seq_or_req_id: u64,
        body: &T,
    ) -> Result<Self> {
        let raw = serde_json::to_vec(body)?;
        let limit = max_payload_len_for(msg_type)?;
        if raw.len() > limit as usize {
            return Err(ProtoError::PayloadTooLarge {
                msg_type,
                len: raw.len().min(u32::MAX as usize) as u32,
                limit,
            });
        }
        let header = FrameHeader::new(msg_type, flags, seq_or_req_id, raw.len() as u32);
        Ok(Self {
            header,
            payload: Bytes::from(raw),
        })
    }

    pub fn from_binary(
        msg_type: u8,
        flags: u8,
        seq_or_req_id: u64,
        payload: Bytes,
    ) -> Result<Self> {
        let limit = max_payload_len_for(msg_type)?;
        if payload.len() > limit as usize {
            return Err(ProtoError::PayloadTooLarge {
                msg_type,
                len: payload.len().min(u32::MAX as usize) as u32,
                limit,
            });
        }
        let header = FrameHeader::new(msg_type, flags, seq_or_req_id, payload.len() as u32);
        Ok(Self { header, payload })
    }

    pub fn encode_to_bytes(&self) -> Bytes {
        let mut buf = BytesMut::with_capacity(FRAME_HEADER_SIZE + self.payload.len());
        self.header.encode(&mut buf);
        buf.extend_from_slice(&self.payload);
        buf.freeze()
    }
}

/// 16B `BOOK_BATCH` 批头（`<QHH4x`）。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct BatchHeader {
    pub batch_mono_ns: u64,
    pub record_count: u16,
    pub batch_flags: u16,
}

impl BatchHeader {
    pub fn encode(&self, dst: &mut BytesMut) {
        dst.put_u64_le(self.batch_mono_ns);
        dst.put_u16_le(self.record_count);
        dst.put_u16_le(self.batch_flags);
        dst.put_bytes(0, 4);
    }

    pub fn decode(src: &[u8]) -> Result<Self> {
        if src.len() < BATCH_HEADER_SIZE {
            return Err(ProtoError::Truncated {
                need: BATCH_HEADER_SIZE,
                have: src.len(),
            });
        }
        Ok(Self {
            batch_mono_ns: u64::from_le_bytes(src[0..8].try_into().unwrap()),
            record_count: u16::from_le_bytes(src[8..10].try_into().unwrap()),
            batch_flags: u16::from_le_bytes(src[10..12].try_into().unwrap()),
        })
    }
}

/// 顶档原始十进制字节对（逐字转发，不经浮点转换）。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RawLevel {
    pub px: Bytes,
    pub qty: Bytes,
}

/// 64B 固定头（`<IIIHHQQqQQBB6x`）+ 顶 5 档原始十进制字节（8B 对齐）。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TopRecord {
    pub idx: u32,
    pub slot_epoch: u32,
    pub rust_shard_epoch: u32,
    pub record_flags: u16,
    pub revision: u64,
    pub recv_mono_ns: u64,
    pub recv_wall_ns: i64,
    pub exch_ms: u64,
    pub exch_seq: u64,
    pub bids: Vec<RawLevel>,
    pub asks: Vec<RawLevel>,
}

impl TopRecord {
    pub fn encode(&self, dst: &mut BytesMut) -> Result<()> {
        if self.bids.len() > TOP_LEVELS_N || self.asks.len() > TOP_LEVELS_N {
            return Err(ProtoError::InvalidRecord("levels_exceed_top_levels_n"));
        }
        let start = dst.len();
        dst.put_u32_le(self.idx);
        dst.put_u32_le(self.slot_epoch);
        dst.put_u32_le(self.rust_shard_epoch);
        dst.put_u16_le(RECORD_KIND_TOP);
        dst.put_u16_le(self.record_flags);
        dst.put_u64_le(self.revision);
        dst.put_u64_le(self.recv_mono_ns);
        dst.put_i64_le(self.recv_wall_ns);
        dst.put_u64_le(self.exch_ms);
        dst.put_u64_le(self.exch_seq);
        dst.put_u8(self.bids.len() as u8);
        dst.put_u8(self.asks.len() as u8);
        dst.put_bytes(0, 6);
        debug_assert_eq!(dst.len() - start, TOP_RECORD_HEADER_SIZE);

        for level in self.bids.iter().chain(self.asks.iter()) {
            if level.px.len() > u8::MAX as usize || level.qty.len() > u8::MAX as usize {
                return Err(ProtoError::InvalidRecord("level_literal_too_long"));
            }
            dst.put_u8(level.px.len() as u8);
            dst.extend_from_slice(&level.px);
            dst.put_u8(level.qty.len() as u8);
            dst.extend_from_slice(&level.qty);
        }
        let rem = (dst.len() - start) % 8;
        if rem != 0 {
            dst.put_bytes(0, 8 - rem);
        }
        Ok(())
    }

    pub fn decode(src: &[u8]) -> Result<(Self, usize)> {
        if src.len() < TOP_RECORD_HEADER_SIZE {
            return Err(ProtoError::Truncated {
                need: TOP_RECORD_HEADER_SIZE,
                have: src.len(),
            });
        }
        let kind = u16::from_le_bytes(src[12..14].try_into().unwrap());
        if kind != RECORD_KIND_TOP {
            return Err(ProtoError::InvalidRecord("expected_top_record_kind"));
        }
        let bid_levels = src[56] as usize;
        let ask_levels = src[57] as usize;
        if bid_levels > TOP_LEVELS_N || ask_levels > TOP_LEVELS_N {
            return Err(ProtoError::InvalidRecord("levels_exceed_top_levels_n"));
        }
        let mut offset = TOP_RECORD_HEADER_SIZE;
        let mut read_levels = |count: usize| -> Result<Vec<RawLevel>> {
            let mut out = Vec::with_capacity(count);
            for _ in 0..count {
                if offset >= src.len() {
                    return Err(ProtoError::Truncated {
                        need: offset + 1,
                        have: src.len(),
                    });
                }
                let px_len = src[offset] as usize;
                offset += 1;
                if offset + px_len >= src.len() {
                    return Err(ProtoError::Truncated {
                        need: offset + px_len + 1,
                        have: src.len(),
                    });
                }
                let px = Bytes::copy_from_slice(&src[offset..offset + px_len]);
                offset += px_len;
                let qty_len = src[offset] as usize;
                offset += 1;
                if offset + qty_len > src.len() {
                    return Err(ProtoError::Truncated {
                        need: offset + qty_len,
                        have: src.len(),
                    });
                }
                let qty = Bytes::copy_from_slice(&src[offset..offset + qty_len]);
                offset += qty_len;
                out.push(RawLevel { px, qty });
            }
            Ok(out)
        };
        let bids = read_levels(bid_levels)?;
        let asks = read_levels(ask_levels)?;
        let rem = offset % 8;
        if rem != 0 {
            let pad = 8 - rem;
            if offset + pad > src.len() {
                return Err(ProtoError::Truncated {
                    need: offset + pad,
                    have: src.len(),
                });
            }
            offset += pad;
        }
        let rec = Self {
            idx: u32::from_le_bytes(src[0..4].try_into().unwrap()),
            slot_epoch: u32::from_le_bytes(src[4..8].try_into().unwrap()),
            rust_shard_epoch: u32::from_le_bytes(src[8..12].try_into().unwrap()),
            record_flags: u16::from_le_bytes(src[14..16].try_into().unwrap()),
            revision: u64::from_le_bytes(src[16..24].try_into().unwrap()),
            recv_mono_ns: u64::from_le_bytes(src[24..32].try_into().unwrap()),
            recv_wall_ns: i64::from_le_bytes(src[32..40].try_into().unwrap()),
            exch_ms: u64::from_le_bytes(src[40..48].try_into().unwrap()),
            exch_seq: u64::from_le_bytes(src[48..56].try_into().unwrap()),
            bids,
            asks,
        };
        Ok((rec, offset))
    }
}

/// 56B 轻量时间戳刷新记录（`<IIIHHQQqQQ`），顶 5 档无变时免传字面量字节。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct TouchRecord {
    pub idx: u32,
    pub slot_epoch: u32,
    pub rust_shard_epoch: u32,
    pub record_flags: u16,
    pub revision: u64,
    pub recv_mono_ns: u64,
    pub recv_wall_ns: i64,
    pub exch_ms: u64,
    pub exch_seq: u64,
}

impl TouchRecord {
    pub fn encode(&self, dst: &mut BytesMut) {
        let start = dst.len();
        dst.put_u32_le(self.idx);
        dst.put_u32_le(self.slot_epoch);
        dst.put_u32_le(self.rust_shard_epoch);
        dst.put_u16_le(RECORD_KIND_TOUCH);
        dst.put_u16_le(self.record_flags);
        dst.put_u64_le(self.revision);
        dst.put_u64_le(self.recv_mono_ns);
        dst.put_i64_le(self.recv_wall_ns);
        dst.put_u64_le(self.exch_ms);
        dst.put_u64_le(self.exch_seq);
        debug_assert_eq!(dst.len() - start, TOUCH_RECORD_SIZE);
    }

    pub fn decode(src: &[u8]) -> Result<Self> {
        if src.len() < TOUCH_RECORD_SIZE {
            return Err(ProtoError::Truncated {
                need: TOUCH_RECORD_SIZE,
                have: src.len(),
            });
        }
        let kind = u16::from_le_bytes(src[12..14].try_into().unwrap());
        if kind != RECORD_KIND_TOUCH {
            return Err(ProtoError::InvalidRecord("expected_touch_record_kind"));
        }
        Ok(Self {
            idx: u32::from_le_bytes(src[0..4].try_into().unwrap()),
            slot_epoch: u32::from_le_bytes(src[4..8].try_into().unwrap()),
            rust_shard_epoch: u32::from_le_bytes(src[8..12].try_into().unwrap()),
            record_flags: u16::from_le_bytes(src[14..16].try_into().unwrap()),
            revision: u64::from_le_bytes(src[16..24].try_into().unwrap()),
            recv_mono_ns: u64::from_le_bytes(src[24..32].try_into().unwrap()),
            recv_wall_ns: i64::from_le_bytes(src[32..40].try_into().unwrap()),
            exch_ms: u64::from_le_bytes(src[40..48].try_into().unwrap()),
            exch_seq: u64::from_le_bytes(src[48..56].try_into().unwrap()),
        })
    }
}

/// 32B P0 槽异常事件（`<IIIHHQQ`）。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct SlotEvent {
    pub idx: u32,
    pub slot_epoch: u32,
    pub rust_shard_epoch: u32,
    pub kind: u16,
    pub flags: u16,
    pub exch_stamp_ms: u64,
    pub event_mono_ns: u64,
}

impl SlotEvent {
    pub fn encode(&self, dst: &mut BytesMut) {
        let start = dst.len();
        dst.put_u32_le(self.idx);
        dst.put_u32_le(self.slot_epoch);
        dst.put_u32_le(self.rust_shard_epoch);
        dst.put_u16_le(self.kind);
        dst.put_u16_le(self.flags);
        dst.put_u64_le(self.exch_stamp_ms);
        dst.put_u64_le(self.event_mono_ns);
        debug_assert_eq!(dst.len() - start, SLOT_EVENT_SIZE);
    }

    pub fn decode(src: &[u8]) -> Result<Self> {
        if src.len() < SLOT_EVENT_SIZE {
            return Err(ProtoError::Truncated {
                need: SLOT_EVENT_SIZE,
                have: src.len(),
            });
        }
        Ok(Self {
            idx: u32::from_le_bytes(src[0..4].try_into().unwrap()),
            slot_epoch: u32::from_le_bytes(src[4..8].try_into().unwrap()),
            rust_shard_epoch: u32::from_le_bytes(src[8..12].try_into().unwrap()),
            kind: u16::from_le_bytes(src[12..14].try_into().unwrap()),
            flags: u16::from_le_bytes(src[14..16].try_into().unwrap()),
            exch_stamp_ms: u64::from_le_bytes(src[16..24].try_into().unwrap()),
            event_mono_ns: u64::from_le_bytes(src[24..32].try_into().unwrap()),
        })
    }
}

/// 32B 分片连接健康心跳（`<IIBB6xQQ`）。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct FeedState {
    pub shard_index: u32,
    pub rust_shard_epoch: u32,
    pub venue_id: u8,
    pub state: u8,
    pub last_rx_mono_ns: u64,
    pub last_rx_wall_ns: u64,
}

impl FeedState {
    pub fn encode(&self, dst: &mut BytesMut) {
        let start = dst.len();
        dst.put_u32_le(self.shard_index);
        dst.put_u32_le(self.rust_shard_epoch);
        dst.put_u8(self.venue_id);
        dst.put_u8(self.state);
        dst.put_bytes(0, 6);
        dst.put_u64_le(self.last_rx_mono_ns);
        dst.put_u64_le(self.last_rx_wall_ns);
        debug_assert_eq!(dst.len() - start, FEED_STATE_SIZE);
    }

    pub fn decode(src: &[u8]) -> Result<Self> {
        if src.len() < FEED_STATE_SIZE {
            return Err(ProtoError::Truncated {
                need: FEED_STATE_SIZE,
                have: src.len(),
            });
        }
        Ok(Self {
            shard_index: u32::from_le_bytes(src[0..4].try_into().unwrap()),
            rust_shard_epoch: u32::from_le_bytes(src[4..8].try_into().unwrap()),
            venue_id: src[8],
            state: src[9],
            last_rx_mono_ns: u64::from_le_bytes(src[16..24].try_into().unwrap()),
            last_rx_wall_ns: u64::from_le_bytes(src[24..32].try_into().unwrap()),
        })
    }
}

/// 32B 同源字节 Tee 帧头（`<QQIBBHI4x`），紧跟 `raw_len` 字节原始 HTTP 响应。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct TeeHeader {
    pub recv_wall_ns: u64,
    pub recv_mono_ns: u64,
    pub round_id: u32,
    pub venue_id: u8,
    pub tee_flags: u8,
    pub reserved: u16,
    pub raw_len: u32,
}

impl TeeHeader {
    pub fn encode(&self, dst: &mut BytesMut) {
        let start = dst.len();
        dst.put_u64_le(self.recv_wall_ns);
        dst.put_u64_le(self.recv_mono_ns);
        dst.put_u32_le(self.round_id);
        dst.put_u8(self.venue_id);
        dst.put_u8(self.tee_flags);
        dst.put_u16_le(self.reserved);
        dst.put_u32_le(self.raw_len);
        dst.put_bytes(0, 4);
        debug_assert_eq!(dst.len() - start, TEE_HEADER_SIZE);
    }

    pub fn decode(src: &[u8]) -> Result<Self> {
        if src.len() < TEE_HEADER_SIZE {
            return Err(ProtoError::Truncated {
                need: TEE_HEADER_SIZE,
                have: src.len(),
            });
        }
        let hdr = Self {
            recv_wall_ns: u64::from_le_bytes(src[0..8].try_into().unwrap()),
            recv_mono_ns: u64::from_le_bytes(src[8..16].try_into().unwrap()),
            round_id: u32::from_le_bytes(src[16..20].try_into().unwrap()),
            venue_id: src[20],
            tee_flags: src[21],
            reserved: u16::from_le_bytes(src[22..24].try_into().unwrap()),
            raw_len: u32::from_le_bytes(src[24..28].try_into().unwrap()),
        };
        if TEE_HEADER_SIZE + (hdr.raw_len as usize) != src.len() {
            return Err(ProtoError::InvalidRecord("tee_raw_len_mismatch"));
        }
        Ok(hdr)
    }
}

// ============================================================================
// JSON 控制面消息结构（严格禁用 NaN/Inf）
// ============================================================================

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct HelloMsg {
    pub client_id: String,
    pub session_gen: u64,
    pub layout_fingerprint: String,
    pub t0_mono_ns: u64,
    pub t0_wall_ns: i64,
    #[serde(default)]
    pub mode: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct WelcomeMsg {
    pub server_version: String,
    pub layout_fingerprint: String,
    pub top_levels_n: usize,
    pub session_gen: u64,
    pub t0_mono_ns: u64,
    pub t1_mono_ns: u64,
    pub t1_wall_ns: i64,
    pub linger_secs: u64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PingMsg {
    pub t0_mono_ns: u64,
    pub t0_wall_ns: i64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PongMsg {
    pub t0_mono_ns: u64,
    pub t1_mono_ns: u64,
    pub t1_wall_ns: i64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct GoodbyeMsg {
    pub release: bool,
    #[serde(default)]
    pub reason: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct VenueRateLimitMsg {
    pub venue: String,
    pub retry_after_s: f64,
    pub until_mono_ns: u64,
    pub http_status: u16,
    pub origin: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SentinelInstrumentWire {
    pub key: String,
    pub exchange: String,
    pub market_type: String,
    pub raw_symbol: String,
    pub base: String,
    pub quote: String,
    pub tick: String,
    pub multiplier: String,
    #[serde(default)]
    pub price_grid_kind: Option<String>,
    #[serde(default)]
    pub volume_usd: Option<f64>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SentinelCatalogMsg {
    pub sync_id: u64,
    pub plan_gen: u64,
    pub chunk_index: u32,
    pub is_final: bool,
    pub reset: bool,
    pub instruments: Vec<SentinelInstrumentWire>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SentinelBaselineEntryWire {
    pub ready: bool,
    pub blocked: bool,
    pub baseline_bps: Option<f64>,
    pub mad_bps: Option<f64>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SentinelBaselineMsg {
    pub sync_id: u64,
    pub plan_gen: u64,
    pub chunk_index: u32,
    pub is_final: bool,
    pub reset: bool,
    /// `None` 值用于显式保留 V2 key 阻断 V1 回退（与 Python `baseline_states[k] = None` 严格对齐）。
    pub states: BTreeMap<String, Option<SentinelBaselineEntryWire>>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SentinelHotParamsMsg {
    pub plan_gen: u64,
    #[serde(default)]
    pub control_revision: u64,
    /// `Some(None)` 显式保留上游 None/NaN 费率以 fail-closed 剔除该所；仅键缺失时回退默认 6.0bp。
    pub fee_bps_by_exchange: BTreeMap<String, Option<f64>>,
    pub maker_fee_bps_by_exchange: BTreeMap<String, Option<f64>>,
    pub maker_enabled: bool,
    pub min_excess_bps: f64,
    pub min_target_net_bps: f64,
    pub min_quote_volume_usd: f64,
    /// `None` 表示上游 fail-closed（对应 Python NaN），一律拒单。
    pub max_baseline_bps: Option<f64>,
    /// `None` 表示上游 fail-closed（对应 Python NaN），一律拒单。
    pub max_baseline_mad_bps: Option<f64>,
    pub max_open_tick_bps: Option<f64>,
    pub convergence_fraction: f64,
    pub fx_drift_buffer_bps: f64,
    pub cooldown_keys: Vec<String>,
    pub ws_covered_edges: Vec<[String; 2]>,
    pub excluded_exchanges: Vec<String>,
    pub open_gate_allowed: bool,
    pub open_gate_gen: i64,
    pub open_gate_ts: f64,
    pub paused: bool,
    pub interval_s: f64,
    pub prewarm_enabled: bool,
    pub trigger_rpm: f64,
    pub tee_mode: bool,
    #[serde(default)]
    pub clear_plan: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SentinelRecordRejectMsg {
    pub buy_key: String,
    pub sell_key: String,
    pub now_mono_ns: u64,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct SentinelHintWire {
    pub buy_key: String,
    pub sell_key: String,
    pub base: String,
    pub side_mode: String,
    pub buy_bid: f64,
    pub buy_ask: f64,
    pub sell_bid: f64,
    pub sell_ask: f64,
    pub score_bps: f64,
    pub est_net_bps: f64,
    pub exch_ts: f64,
    pub recv_mono: f64,
    pub plan_gen: u64,
    pub hint_id: u64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SentinelRoundMsg {
    pub plan_gen: u64,
    pub open_gate_gen: i64,
    #[serde(default)]
    pub control_revision: u64,
    pub scan_wall_ns: i64,
    pub scan_mono_ns: u64,
    pub matched_directions: u64,
    pub storm_active: bool,
    pub storm_until: Option<f64>,
    pub ticker_errors: u64,
    pub ticker_unavailable: u64,
    pub hints: Vec<SentinelHintWire>,
    pub prewarm_keys: Vec<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SentinelTeeResultMsg {
    pub round_id: u32,
    pub plan_gen: u64,
    #[serde(default)]
    pub control_revision: u64,
    pub scan_wall_ns: i64,
    pub scan_mono_ns: u64,
    pub matched_directions: u64,
    pub storm_active: bool,
    pub parse_errors: u64,
    pub hints: Vec<SentinelHintWire>,
    pub prewarm_keys: Vec<String>,
}

// ============================================================================
// MVP-2 WS 骨架预留控制面结构（统一协议骨架）
// ============================================================================

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CatalogUpsertMsg {
    #[serde(default)]
    pub reset: bool,
    pub entries: Vec<CatalogEntryWire>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CatalogEntryWire {
    pub idx: u32,
    pub key: String,
    pub exchange: String,
    pub raw_symbol: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SubscribeMsg {
    pub idx: u32,
    pub slot_epoch: u32,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct UnsubscribeMsg {
    pub idx: u32,
    pub slot_epoch: u32,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SetLighterRoutingMsg {
    pub market_ids: BTreeMap<String, u64>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SetWatchMsg {
    pub indices: Vec<u32>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SubAckMsg {
    pub idx: u32,
    pub slot_epoch: u32,
    pub rust_shard_epoch: u32,
    #[serde(default)]
    pub shard_index: u32,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct UnsubAckMsg {
    pub idx: u32,
    pub slot_epoch: u32,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SubFailMsg {
    pub idx: u32,
    pub slot_epoch: u32,
    pub reason: String,
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn binary_layouts_roundtrip_and_sizes() {
        let mut buf = BytesMut::new();
        let hdr = FrameHeader::new(MSG_BOOK_BATCH, FLAG_URGENT, 42, 128);
        hdr.encode(&mut buf);
        assert_eq!(buf.len(), FRAME_HEADER_SIZE);
        assert_eq!(FrameHeader::decode(&buf).unwrap(), hdr);

        buf.clear();
        let bh = BatchHeader {
            batch_mono_ns: 123_456_789,
            record_count: 2,
            batch_flags: 1,
        };
        bh.encode(&mut buf);
        assert_eq!(buf.len(), BATCH_HEADER_SIZE);
        assert_eq!(BatchHeader::decode(&buf).unwrap(), bh);

        buf.clear();
        let tr = TopRecord {
            idx: 7,
            slot_epoch: 3,
            rust_shard_epoch: 9,
            record_flags: BOOK_FLAG_CHANGED | BOOK_FLAG_TOP_PX_CHANGED,
            revision: 11,
            recv_mono_ns: 999_000,
            recv_wall_ns: 1_800_000_000_000_000_000,
            exch_ms: 1_800_000_000_123,
            exch_seq: 555,
            bids: vec![RawLevel {
                px: Bytes::from_static(b"100.25"),
                qty: Bytes::from_static(b"12.500"),
            }],
            asks: vec![RawLevel {
                px: Bytes::from_static(b"100.30"),
                qty: Bytes::from_static(b"8.1"),
            }],
        };
        tr.encode(&mut buf).unwrap();
        assert_eq!(buf.len() % 8, 0);
        let (decoded, consumed) = TopRecord::decode(&buf).unwrap();
        assert_eq!(consumed, buf.len());
        assert_eq!(decoded, tr);

        buf.clear();
        let touch = TouchRecord {
            idx: 7,
            slot_epoch: 3,
            rust_shard_epoch: 9,
            record_flags: BOOK_FLAG_SKIP_CLEAN,
            revision: 12,
            recv_mono_ns: 1_000_000,
            recv_wall_ns: 1_800_000_000_001_000_000,
            exch_ms: 1_800_000_000_200,
            exch_seq: 556,
        };
        touch.encode(&mut buf);
        assert_eq!(buf.len(), TOUCH_RECORD_SIZE);
        assert_eq!(TouchRecord::decode(&buf).unwrap(), touch);

        buf.clear();
        let se = SlotEvent {
            idx: 4,
            slot_epoch: 2,
            rust_shard_epoch: 1,
            kind: SLOT_EVENT_GAP,
            flags: 0,
            exch_stamp_ms: 1_800_000_000_000,
            event_mono_ns: 555_555,
        };
        se.encode(&mut buf);
        assert_eq!(buf.len(), SLOT_EVENT_SIZE);
        assert_eq!(SlotEvent::decode(&buf).unwrap(), se);

        buf.clear();
        let fs = FeedState {
            shard_index: 1,
            rust_shard_epoch: 2,
            venue_id: VENUE_BINANCE,
            state: FEED_STATE_ACTIVE,
            last_rx_mono_ns: 100,
            last_rx_wall_ns: 200,
        };
        fs.encode(&mut buf);
        assert_eq!(buf.len(), FEED_STATE_SIZE);
        assert_eq!(FeedState::decode(&buf).unwrap(), fs);

        buf.clear();
        let th = TeeHeader {
            recv_wall_ns: 1_800_000_000_000_000_000,
            recv_mono_ns: 500_000_000,
            round_id: 99,
            venue_id: VENUE_OKX,
            tee_flags: TEE_FLAG_ROUND_END,
            reserved: 0,
            raw_len: 2,
        };
        th.encode(&mut buf);
        buf.extend_from_slice(b"[]");
        assert_eq!(TeeHeader::decode(&buf).unwrap(), th);
    }

    #[test]
    fn frame_header_rejects_bad_magic_version_and_oversize() {
        let mut raw = FrameHeader::new(MSG_BOOK_BATCH, 0, 1, 16).to_bytes();
        raw[4] = 0x00;
        assert!(matches!(
            FrameHeader::decode(&raw),
            Err(ProtoError::InvalidMagic(0x00))
        ));

        let mut raw = FrameHeader::new(MSG_BOOK_BATCH, 0, 1, 16).to_bytes();
        raw[5] = 99;
        assert!(matches!(
            FrameHeader::decode(&raw),
            Err(ProtoError::UnsupportedVersion(99))
        ));

        let raw = FrameHeader::new(MSG_BOOK_BATCH, 0, 1, MAX_DATA_PAYLOAD_LEN + 1).to_bytes();
        assert!(matches!(
            FrameHeader::decode(&raw),
            Err(ProtoError::PayloadTooLarge { .. })
        ));
    }
}
