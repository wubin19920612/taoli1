//! 8 所公有永续 WS 协议差异矩阵、分片上限、命令编排与有界解压（零 OpenSSL）。

use flate2::read::{GzDecoder, ZlibDecoder};
use md_proto::{
    VENUE_ASTER, VENUE_BINANCE, VENUE_BITGET, VENUE_BYBIT, VENUE_GATE, VENUE_HYPERLIQUID,
    VENUE_LIGHTER, VENUE_OKX,
};
use serde_json::{json, Value};
use std::collections::BTreeMap;
use std::io::Read;
use thiserror::Error;
use url::Url;

pub const WS_BUFFER_LIMIT: usize = 512 * 1024;
pub const WS_MESSAGE_LIMIT: usize = 2 * 1024 * 1024;
pub const BITGET_CMD_MAX_BYTES: usize = 4096;
pub const PING_INTERVAL_SECS: u64 = 20;
pub const IDLE_TIMEOUT_SECS: u64 = 25;
pub const PONG_TIMEOUT_SECS: u64 = 5;
pub const ACK_TIMEOUT_SECS: u64 = 25;

#[derive(Debug, Error)]
pub enum VenueError {
    #[error("unsupported_venue:{0}")]
    UnsupportedVenue(String),
    #[error("invalid_ws_url:{0}")]
    InvalidUrl(String),
    #[error("lighter_market_id_missing")]
    LighterMarketIdMissing,
    #[error("bitget_topic_too_large")]
    BitgetTopicTooLarge,
    #[error("invalid_compression")]
    InvalidCompression,
    #[error("invalid_compressed_message")]
    InvalidCompressedMessage,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, PartialOrd, Ord)]
pub enum Venue {
    Binance,
    Bybit,
    Okx,
    Gate,
    Bitget,
    Aster,
    Hyperliquid,
    Lighter,
}

impl Venue {
    pub const ALL: [Venue; 8] = [
        Venue::Binance,
        Venue::Bybit,
        Venue::Okx,
        Venue::Gate,
        Venue::Bitget,
        Venue::Aster,
        Venue::Hyperliquid,
        Venue::Lighter,
    ];

    pub fn from_name(name: &str) -> Option<Self> {
        match name {
            "binance" => Some(Self::Binance),
            "bybit" => Some(Self::Bybit),
            "okx" => Some(Self::Okx),
            "gate" => Some(Self::Gate),
            "bitget" => Some(Self::Bitget),
            "aster" => Some(Self::Aster),
            "hyperliquid" => Some(Self::Hyperliquid),
            "lighter" => Some(Self::Lighter),
            _ => None,
        }
    }

    pub fn as_str(self) -> &'static str {
        match self {
            Self::Binance => "binance",
            Self::Bybit => "bybit",
            Self::Okx => "okx",
            Self::Gate => "gate",
            Self::Bitget => "bitget",
            Self::Aster => "aster",
            Self::Hyperliquid => "hyperliquid",
            Self::Lighter => "lighter",
        }
    }

    pub fn venue_id(self) -> u8 {
        match self {
            Self::Binance => VENUE_BINANCE,
            Self::Bybit => VENUE_BYBIT,
            Self::Okx => VENUE_OKX,
            Self::Gate => VENUE_GATE,
            Self::Bitget => VENUE_BITGET,
            Self::Aster => VENUE_ASTER,
            Self::Hyperliquid => VENUE_HYPERLIQUID,
            Self::Lighter => VENUE_LIGHTER,
        }
    }

    pub fn default_url(self) -> &'static str {
        match self {
            Self::Binance => "wss://fstream.binance.com/public/stream",
            Self::Aster => "wss://fstream.asterdex.com/stream",
            Self::Okx => "wss://ws.okx.com/ws/v5/public",
            Self::Bitget => "wss://ws.bitget.com/v2/ws/public",
            Self::Gate => "wss://fx-ws.gateio.ws/v4/ws/usdt",
            Self::Bybit => "wss://stream.bybit.com/v5/public/linear",
            Self::Hyperliquid => "wss://api.hyperliquid.xyz/ws",
            Self::Lighter => "wss://mainnet.zklighter.elliot.ai/stream",
        }
    }

    /// 每分片最大槽位数（Bitget 48，其余 80，严格对齐 `ws_books.py:1223`）。
    pub fn shard_limit(self) -> usize {
        match self {
            Self::Bitget => 48,
            _ => 80,
        }
    }

    pub fn is_binance_like(self) -> bool {
        matches!(self, Self::Binance | Self::Aster)
    }

    pub fn is_id_barrier(self) -> bool {
        matches!(self, Self::Binance | Self::Aster | Self::Bybit | Self::Gate)
    }

    pub fn is_per_topic_ack(self) -> bool {
        matches!(
            self,
            Self::Okx | Self::Bitget | Self::Hyperliquid | Self::Lighter
        )
    }

    pub fn requires_unsub_barrier(self) -> bool {
        self.is_id_barrier() || matches!(self, Self::Hyperliquid | Self::Lighter)
    }

    pub fn is_depth(self) -> bool {
        matches!(self, Self::Gate | Self::Bybit | Self::Lighter)
    }

    pub fn max_rows(self) -> usize {
        match self {
            Self::Lighter => 2000,
            _ => 100,
        }
    }

    pub fn level_slice(self) -> Option<usize> {
        if self.is_depth() {
            None
        } else if self == Self::Hyperliquid {
            Some(20)
        } else {
            Some(5)
        }
    }

    /// 握手附带的额外 HTTP 头（仅 Gate 需要 `X-Gate-Size-Decimal: 1`）。
    pub fn extra_headers(self) -> &'static [(&'static str, &'static str)] {
        match self {
            Self::Gate => &[("X-Gate-Size-Decimal", "1")],
            _ => &[],
        }
    }

    /// Ping 节拍基准：`okx/binance/aster` 以 `last_rx` 为基准，其余以 `last_ping` 为基准。
    pub fn ping_uses_last_rx(self) -> bool {
        matches!(self, Self::Okx | Self::Binance | Self::Aster)
    }

    /// Binance/Aster 22h 轮换触发时间（秒）与 `23h - 1s` 硬退时间（秒）。
    pub fn rotation_schedule_secs(self, shard_index: u32) -> Option<(u64, u64)> {
        if self.is_binance_like() {
            let rotate_at = 22 * 3600 + ((shard_index as u64) * 137) % 2400;
            let hard_drop_at = 23 * 3600 - 1;
            Some((rotate_at, hard_drop_at))
        } else {
            None
        }
    }
}

/// 严格校验 WS URL：生产强制 `wss://`；明文 `ws://` 仅允许本地回环地址（对齐 `ws_wire.py:55-56`）。
pub fn validate_ws_url(raw_url: &str) -> Result<Url, VenueError> {
    let parsed = Url::parse(raw_url).map_err(|_| VenueError::InvalidUrl(raw_url.to_string()))?;
    let scheme = parsed.scheme();
    let Some(host) = parsed.host_str() else {
        return Err(VenueError::InvalidUrl(raw_url.to_string()));
    };
    if !parsed.username().is_empty() || parsed.password().is_some() || parsed.fragment().is_some() {
        return Err(VenueError::InvalidUrl(raw_url.to_string()));
    }
    match scheme {
        "wss" => Ok(parsed),
        "ws" if matches!(host, "127.0.0.1" | "::1" | "[::1]" | "localhost") => Ok(parsed),
        _ => Err(VenueError::InvalidUrl(raw_url.to_string())),
    }
}

pub fn topic_string(
    venue: Venue,
    raw: &str,
    lighter_ids: &BTreeMap<String, u64>,
) -> Result<String, VenueError> {
    match venue {
        Venue::Binance | Venue::Aster => Ok(format!("{}@depth5@100ms", raw.to_ascii_lowercase())),
        Venue::Gate => Ok(format!("ob.{raw}.50")),
        Venue::Bybit => Ok(format!("orderbook.50.{raw}")),
        Venue::Lighter => {
            let mid = lighter_ids
                .get(raw)
                .copied()
                .ok_or(VenueError::LighterMarketIdMissing)?;
            Ok(format!("order_book/{mid}"))
        }
        _ => Ok(raw.to_string()),
    }
}

pub fn topic_value(
    venue: Venue,
    raw: &str,
    lighter_ids: &BTreeMap<String, u64>,
) -> Result<Value, VenueError> {
    match venue {
        Venue::Binance | Venue::Aster | Venue::Gate | Venue::Bybit | Venue::Lighter => {
            Ok(Value::String(topic_string(venue, raw, lighter_ids)?))
        }
        Venue::Hyperliquid => Ok(json!({
            "type": "l2Book",
            "coin": raw,
            "fast": true,
        })),
        Venue::Okx => Ok(json!({
            "channel": "books5",
            "instId": raw,
        })),
        Venue::Bitget => Ok(json!({
            "channel": "books5",
            "instId": raw,
            "instType": "USDT-FUTURES",
        })),
    }
}

/// 构造单个交易所的 subscribe/unsubscribe 命令 JSON（严格对齐 `ws_books.py:_command`）。
pub fn build_command_json(
    venue: Venue,
    op: &str,
    raws: &[String],
    rid: u64,
    now_wall_secs: i64,
    lighter_ids: &BTreeMap<String, u64>,
) -> Result<String, VenueError> {
    let mut args = Vec::with_capacity(raws.len());
    for raw in raws {
        args.push(topic_value(venue, raw, lighter_ids)?);
    }
    let val = match venue {
        Venue::Binance | Venue::Aster => json!({
            "method": op.to_ascii_uppercase(),
            "params": args,
            "id": rid,
        }),
        Venue::Gate => json!({
            "time": now_wall_secs,
            "id": rid,
            "channel": "futures.obu",
            "event": op,
            "payload": args,
        }),
        Venue::Hyperliquid => json!({
            "method": op,
            "subscription": args.into_iter().next().unwrap_or(Value::Null),
        }),
        Venue::Lighter => json!({
            "type": op,
            "channel": args.into_iter().next().unwrap_or(Value::Null),
        }),
        Venue::Bybit => json!({
            "op": op,
            "args": args,
            "req_id": rid.to_string(),
        }),
        Venue::Okx => json!({
            "op": op,
            "args": args,
            "id": rid.to_string(),
        }),
        Venue::Bitget => json!({
            "op": op,
            "args": args,
        }),
    };
    Ok(serde_json::to_string(&val).expect("serialize ws command"))
}

/// 按交易所拆批规则分组：`gate/hyperliquid/lighter` 单条 1 合约，`bitget` 单帧字节 `<= 4096B`（对齐 `ws_books.py:_groups`）。
pub fn group_raws(
    venue: Venue,
    raws: &[String],
    op: &str,
    lighter_ids: &BTreeMap<String, u64>,
) -> Result<Vec<Vec<String>>, VenueError> {
    let mut groups = Vec::new();
    let mut batch: Vec<String> = Vec::new();
    for raw in raws {
        if matches!(venue, Venue::Gate | Venue::Hyperliquid | Venue::Lighter) && !batch.is_empty() {
            groups.push(std::mem::take(&mut batch));
        }
        if venue == Venue::Bitget {
            let mut probe = batch.clone();
            probe.push(raw.clone());
            let probe_json = build_command_json(venue, op, &probe, 0, 0, lighter_ids)?;
            if probe_json.len() > BITGET_CMD_MAX_BYTES {
                if !batch.is_empty() {
                    groups.push(std::mem::take(&mut batch));
                }
                let single = build_command_json(venue, op, std::slice::from_ref(raw), 0, 0, lighter_ids)?;
                if single.len() > BITGET_CMD_MAX_BYTES {
                    return Err(VenueError::BitgetTopicTooLarge);
                }
            }
        }
        batch.push(raw.clone());
    }
    if !batch.is_empty() {
        groups.push(batch);
    }
    Ok(groups)
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum PingPayload {
    WsPing(Vec<u8>),
    Text(String),
}

pub fn build_ping(venue: Venue, now_wall_secs: i64) -> PingPayload {
    match venue {
        Venue::Binance | Venue::Aster => PingPayload::WsPing(b"books".to_vec()),
        Venue::Gate => PingPayload::Text(
            serde_json::to_string(&json!({
                "time": now_wall_secs,
                "channel": "futures.ping",
            }))
            .expect("serialize gate ping"),
        ),
        Venue::Bybit => PingPayload::Text("{\"op\":\"ping\"}".to_string()),
        Venue::Hyperliquid => PingPayload::Text("{\"method\":\"ping\"}".to_string()),
        Venue::Lighter => PingPayload::Text("{\"type\":\"ping\"}".to_string()),
        Venue::Okx | Venue::Bitget => PingPayload::Text("ping".to_string()),
    }
}

/// 有界解压 WS 二进制帧（支持 gzip / zlib，上限 `WS_BUFFER_LIMIT = 512 KiB`，防解压炸弹，对齐 `ws_wire.py:_inflate`）。
pub fn inflate_ws_binary(payload: &[u8]) -> Result<String, VenueError> {
    let is_gzip = payload.len() >= 2 && payload[0] == 0x1f && payload[1] == 0x8b;
    if !is_gzip {
        if payload.len() < 2
            || (payload[0] & 0x0f) != 8
            || (payload[0] >> 4) > 7
            || ((u16::from_be_bytes([payload[0], payload[1]])) % 31 != 0)
        {
            return Err(VenueError::InvalidCompression);
        }
    }
    let mut out = Vec::with_capacity(payload.len().min(WS_BUFFER_LIMIT));
    let mut buf = [0u8; 8192];
    if is_gzip {
        let mut dec = GzDecoder::new(payload);
        loop {
            let n = dec
                .read(&mut buf)
                .map_err(|_| VenueError::InvalidCompression)?;
            if n == 0 {
                break;
            }
            if out.len() + n > WS_BUFFER_LIMIT {
                return Err(VenueError::InvalidCompressedMessage);
            }
            out.extend_from_slice(&buf[..n]);
        }
        // 检查无未消费尾字节（单成员完整流）
        let mut rem = Vec::new();
        let inner = dec.into_inner();
        let _ = (&*inner).read_to_end(&mut rem);
        if !rem.is_empty() {
            return Err(VenueError::InvalidCompressedMessage);
        }
    } else {
        let mut dec = ZlibDecoder::new(payload);
        loop {
            let n = dec
                .read(&mut buf)
                .map_err(|_| VenueError::InvalidCompression)?;
            if n == 0 {
                break;
            }
            if out.len() + n > WS_BUFFER_LIMIT {
                return Err(VenueError::InvalidCompressedMessage);
            }
            out.extend_from_slice(&buf[..n]);
        }
        let mut rem = Vec::new();
        let inner = dec.into_inner();
        let _ = (&*inner).read_to_end(&mut rem);
        if !rem.is_empty() {
            return Err(VenueError::InvalidCompressedMessage);
        }
    }
    String::from_utf8(out).map_err(|_| VenueError::InvalidCompression)
}

#[cfg(test)]
mod tests {
    use super::*;
    use flate2::write::{GzEncoder, ZlibEncoder};
    use flate2::Compression;
    use std::io::Write;

    #[test]
    fn bitget_groups_enforce_4096_byte_limit() {
        let raws: Vec<String> = (0..120).map(|i| format!("TOKEN{i:04}USDT")).collect();
        let groups = group_raws(Venue::Bitget, &raws, "subscribe", &BTreeMap::new()).unwrap();
        assert!(groups.len() >= 2);
        for g in &groups {
            let cmd = build_command_json(Venue::Bitget, "subscribe", g, 1, 0, &BTreeMap::new()).unwrap();
            assert!(cmd.len() <= BITGET_CMD_MAX_BYTES, "len={}", cmd.len());
        }
    }

    #[test]
    fn url_validation_restricts_plain_ws_to_loopback() {
        assert!(validate_ws_url("wss://fstream.binance.com/public/stream").is_ok());
        assert!(validate_ws_url("ws://127.0.0.1:9001/stream").is_ok());
        assert!(validate_ws_url("ws://localhost:9001/stream").is_ok());
        assert!(validate_ws_url("ws://example.com/stream").is_err());
        assert!(validate_ws_url("http://127.0.0.1:9001/stream").is_err());
    }

    #[test]
    fn inflate_caps_decompression_bombs_and_supports_gzip_zlib() {
        let mut gz = GzEncoder::new(Vec::new(), Compression::default());
        gz.write_all(b"{\"ok\":true}").unwrap();
        let gz_bytes = gz.finish().unwrap();
        assert_eq!(inflate_ws_binary(&gz_bytes).unwrap(), "{\"ok\":true}");

        let mut zl = ZlibEncoder::new(Vec::new(), Compression::default());
        zl.write_all(b"{\"ok\":2}").unwrap();
        let zl_bytes = zl.finish().unwrap();
        assert_eq!(inflate_ws_binary(&zl_bytes).unwrap(), "{\"ok\":2}");

        // 解压炸弹（> 512KiB）必拒
        let mut bomb = GzEncoder::new(Vec::new(), Compression::best());
        bomb.write_all(&vec![b'x'; WS_BUFFER_LIMIT + 1024]).unwrap();
        let bomb_bytes = bomb.finish().unwrap();
        assert!(matches!(
            inflate_ws_binary(&bomb_bytes),
            Err(VenueError::InvalidCompressedMessage)
        ));
    }
}
