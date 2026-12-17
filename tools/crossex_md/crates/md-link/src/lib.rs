//! UDS 链路层：协议帧读写、单会话握手/保活、`SO_PEERCRED` 验权与 P0/P1 合并队列。

pub mod outbox;
pub mod server;

pub use outbox::{
    parse_p1_flush_interval_ms, resolve_p1_flush_interval_ms, BookUpdate, CoalescingOutbox,
    OutboxError, P0_RING_CAP, P1_FLUSH_DIRTY_THRESHOLD, P1_FLUSH_INTERVAL_ENV,
    P1_FLUSH_INTERVAL_MAX_MS, P1_FLUSH_INTERVAL_MIN_MS, P1_FLUSH_INTERVAL_MS, WATCH_FIFO_CAP,
};
pub use server::{
    handle_ping, parse_goodbye, read_frame, server_handshake, write_frame, LinkError,
    HANDSHAKE_TIMEOUT, UDS_SNDBUF_BYTES,
};
