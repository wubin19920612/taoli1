//! Sentinel 1s 全市场粗筛与 5 所 REST 轮询 crate。

pub mod parser;
pub mod poller;
pub mod screen;

pub use parser::{batch_url, parse_sentinel_tickers, ParseError, TickerQuote, CEX_VENUES, MAX_PAYLOAD_BYTES};
pub use poller::{
    rust_venue_rate, PollRoundResult, TickerPoller, VenueRateLimiter, POLL_BUDGET_S, STAGGER_S,
    VENUE_BUDGET_S,
};
pub use screen::{
    BaselineEntry, HotParams, InstrumentEntry, ScanOutcome, SentinelEngine, TeeRoundBuffer,
    DIRECTION_COOLDOWN_S, HINT_TTL_S, ROUND_CAP, STORM_DIRECTIONS, STORM_DURATION_S,
    STORM_MULTIPLIER,
};
