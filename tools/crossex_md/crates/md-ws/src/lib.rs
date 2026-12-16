//! 多所公有永续 WS 盘口引擎（纯 `tokio-tungstenite + rustls-tls-webpki-roots`，零 OpenSSL）。

pub mod book;
pub mod dec;
pub mod replay;
pub mod supervisor;
pub mod venues;

pub use book::{DesiredSlot, FeedAction, FeedMachine, SlotBookState, TopSnapshot};
pub use dec::{DecError, PriceKey, QtyVal};
pub use replay::{replay_venue_frames, RecordedFrame, ReplayEmission, ReplaySummary};
pub use supervisor::{SessionOutbox, WsOutEvent, WsSupervisorConfig, WsSupervisorHandle};
pub use venues::{validate_ws_url, Venue, VenueError};
