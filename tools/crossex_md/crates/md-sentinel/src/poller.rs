//! 5 所 REST tickers 轮询器（纯 rustls-webpki-roots、gzip、静态令牌桶切分 + 429/418 双向联锁）。

use crate::parser::{batch_url, parse_sentinel_tickers, ParseError, TickerQuote, CEX_VENUES, MAX_PAYLOAD_BYTES};
use md_proto::{clock, VenueRateLimitMsg};
use std::collections::{HashMap, HashSet};
use std::time::Duration;
use tracing::warn;

pub const STAGGER_S: f64 = 0.020;
pub const POLL_BUDGET_S: f64 = 0.700;
pub const VENUE_BUDGET_S: f64 = 0.250;
pub const MAX_RETRY_AFTER_S: f64 = 60.0;
pub const DEFAULT_429_RETRY_S: f64 = 5.0;
pub const DEFAULT_418_RETRY_S: f64 = 60.0;

/// 静态令牌桶切分（Rust + Python 总和严格等于 `fast_io._RATES`）：
/// - binance: Rust 6.0/s (bookTicker weight=5, 预留 1.2x 抖动余量) + Python 24.0/s = 30.0/s
/// - okx/bybit/gate/bitget: Rust 1.5/s (weight=1) + Python 4.5/s = 6.0/s
pub fn rust_venue_rate(ex: &str) -> Option<(f64, f64)> {
    match ex {
        "binance" => Some((6.0, 5.0)),
        "bybit" | "okx" | "gate" | "bitget" => Some((1.5, 1.0)),
        _ => None,
    }
}

#[derive(Debug, Clone)]
pub struct VenueBucket {
    pub rate: f64,
    pub weight: f64,
    pub tokens: f64,
    pub updated_mono: f64,
    pub rate_limited_until_mono: f64,
    pub failures: u32,
    pub blocked_until_mono: f64,
}

impl VenueBucket {
    pub fn new(rate: f64, weight: f64) -> Self {
        Self {
            rate,
            weight,
            tokens: rate,
            updated_mono: 0.0,
            rate_limited_until_mono: 0.0,
            failures: 0,
            blocked_until_mono: 0.0,
        }
    }

    pub fn admit(&mut self, now_mono: f64) -> bool {
        if now_mono < self.rate_limited_until_mono.max(self.blocked_until_mono) {
            return false;
        }
        if self.updated_mono > 0.0 && now_mono > self.updated_mono {
            self.tokens = (self.tokens + (now_mono - self.updated_mono) * self.rate).min(self.rate);
        }
        self.updated_mono = now_mono;
        if self.tokens < self.weight {
            return false;
        }
        self.tokens -= self.weight;
        true
    }

    pub fn record_rate_limit(&mut self, now_mono: f64, retry_s: f64) -> f64 {
        let clamped = if retry_s.is_finite() && retry_s > 0.0 {
            retry_s.min(MAX_RETRY_AFTER_S)
        } else {
            DEFAULT_429_RETRY_S
        };
        let until = now_mono + clamped;
        if until > self.rate_limited_until_mono {
            self.rate_limited_until_mono = until;
        }
        clamped
    }

    pub fn record_success(&mut self) {
        self.failures = 0;
        self.blocked_until_mono = 0.0;
    }

    pub fn record_transient_error(&mut self, now_mono: f64) {
        self.failures = (self.failures + 1).min(8);
        let backoff = (0.25 * 2f64.powi((self.failures - 1) as i32)).min(30.0);
        self.blocked_until_mono = now_mono + backoff;
    }
}

/// 跨进程共享 5 所限频与 429/418 联锁状态。
pub struct VenueRateLimiter {
    buckets: HashMap<String, VenueBucket>,
}

impl Default for VenueRateLimiter {
    fn default() -> Self {
        Self::new()
    }
}

impl VenueRateLimiter {
    pub fn new() -> Self {
        let mut buckets = HashMap::new();
        for ex in CEX_VENUES {
            if let Some((rate, weight)) = rust_venue_rate(ex) {
                buckets.insert(ex.to_string(), VenueBucket::new(rate, weight));
            }
        }
        Self { buckets }
    }

    pub fn admit(&mut self, ex: &str, now_mono: f64) -> bool {
        self.buckets
            .get_mut(ex)
            .map(|b| b.admit(now_mono))
            .unwrap_or(false)
    }

    pub fn record_local_rate_limit(
        &mut self,
        ex: &str,
        now_mono_ns: u64,
        retry_after_s: f64,
        http_status: u16,
    ) -> VenueRateLimitMsg {
        let now_mono = clock::ns_to_secs(now_mono_ns);
        let clamped = if let Some(b) = self.buckets.get_mut(ex) {
            b.record_rate_limit(now_mono, retry_after_s)
        } else {
            retry_after_s.clamp(1.0, MAX_RETRY_AFTER_S)
        };
        let until_mono_ns = now_mono_ns.saturating_add(clock::secs_to_ns(clamped));
        VenueRateLimitMsg {
            venue: ex.to_string(),
            retry_after_s: clamped,
            until_mono_ns,
            http_status,
            origin: "rust".to_string(),
        }
    }

    /// 接收 Python 侧传来的 `VENUE_RATE_LIMIT`，仅收紧退避窗口且绝不回传，杜绝乒乓回路。
    pub fn apply_external_rate_limit(&mut self, msg: &VenueRateLimitMsg, now_mono_ns: u64) {
        let Some(b) = self.buckets.get_mut(&msg.venue) else {
            return;
        };
        let now_mono = clock::ns_to_secs(now_mono_ns);
        // 同时以 retry_after_s 与 until_mono_ns 的保守夹紧值为准，防止时钟偏差制造无限锁定。
        let from_until = if msg.until_mono_ns > now_mono_ns {
            clock::ns_to_secs(msg.until_mono_ns - now_mono_ns).min(MAX_RETRY_AFTER_S)
        } else {
            0.0
        };
        let from_retry = if msg.retry_after_s.is_finite() && msg.retry_after_s > 0.0 {
            msg.retry_after_s.min(MAX_RETRY_AFTER_S)
        } else {
            0.0
        };
        let eff = from_until.max(from_retry);
        if eff > 0.0 {
            b.record_rate_limit(now_mono, eff);
        }
    }

    pub fn record_success(&mut self, ex: &str) {
        if let Some(b) = self.buckets.get_mut(ex) {
            b.record_success();
        }
    }

    pub fn record_transient_error(&mut self, ex: &str, now_mono: f64) {
        if let Some(b) = self.buckets.get_mut(ex) {
            b.record_transient_error(now_mono);
        }
    }

    pub fn is_rate_limited(&self, ex: &str, now_mono: f64) -> bool {
        self.buckets
            .get(ex)
            .map(|b| now_mono < b.rate_limited_until_mono)
            .unwrap_or(false)
    }
}

pub fn parse_retry_after_header(val: Option<&str>) -> Option<f64> {
    let text = val?.trim();
    if text.is_empty() {
        return None;
    }
    let secs = text.parse::<f64>().ok()?;
    if secs.is_finite() && secs > 0.0 {
        Some(secs.min(MAX_RETRY_AFTER_S))
    } else {
        None
    }
}

#[derive(Debug, Default)]
pub struct PollRoundResult {
    pub quotes: Vec<(String, TickerQuote)>,
    pub rate_limits: Vec<VenueRateLimitMsg>,
    pub ticker_errors: u64,
    pub ticker_unavailable: u64,
}

pub struct TickerPoller {
    client: reqwest::Client,
}

impl TickerPoller {
    pub fn new() -> Result<Self, reqwest::Error> {
        // 按蓝图 2.2 统一纯 rustls + ring + webpki-roots（免 CMake/aws-lc-rs C++ 构建链）。
        #[allow(deprecated)]
        let _ = rustls::crypto::ring::default_provider().install_default();
        let client = reqwest::Client::builder()
            .use_rustls_tls()
            .gzip(true)
            .tcp_nodelay(true)
            .pool_max_idle_per_host(2)
            .user_agent("crossex-md/0.1")
            .build()?;
        Ok(Self { client })
    }

    /// 严格按 `sentinel.py:_poll_once` 错峰 20ms、单所预算 250ms、整轮预算 700ms 抓取 5 所全市场 tickers。
    /// 绝不跨网络 `.await` 持有限频锁，确保 Python 下发的 `VENUE_RATE_LIMIT` 毫秒级即时生效。
    pub async fn poll_round(
        &self,
        limiter: &std::sync::Mutex<VenueRateLimiter>,
        sym_maps: &HashMap<&'static str, HashMap<String, String>>,
        excluded_exchanges: &HashSet<String>,
    ) -> PollRoundResult {
        let mut res = PollRoundResult::default();
        let venues: Vec<&'static str> = CEX_VENUES
            .iter()
            .copied()
            .filter(|ex| !excluded_exchanges.contains(*ex))
            .collect();
        let started = clock::ns_to_secs(clock::mono_ns());
        let deadline = started + POLL_BUDGET_S;
        let mut next_start = started;

        for (i, ex) in venues.iter().copied().enumerate() {
            let now = clock::ns_to_secs(clock::mono_ns());
            if next_start > now {
                tokio::time::sleep(Duration::from_secs_f64(next_start - now)).await;
            }
            let req_at = clock::ns_to_secs(clock::mono_ns());
            if req_at >= deadline {
                break;
            }
            next_start = req_at + STAGGER_S;
            let venue_deadline = (deadline - STAGGER_S * ((venues.len() - i - 1) as f64))
                .min(req_at + VENUE_BUDGET_S);
            if req_at >= venue_deadline {
                continue;
            }
            let Some(sym_to_key) = sym_maps.get(ex) else {
                continue;
            };
            if sym_to_key.is_empty() {
                continue;
            }
            let admitted = limiter
                .lock()
                .map(|mut l| l.admit(ex, req_at))
                .unwrap_or(false);
            if !admitted {
                res.ticker_unavailable += 1;
                continue;
            }
            let Some(url) = batch_url(ex) else {
                continue;
            };
            let timeout = Duration::from_secs_f64((venue_deadline - req_at).max(0.001));
            match self.fetch_bounded(url, timeout).await {
                Ok(FetchOutcome::Ok(raw)) => {
                    let recv_wall = clock::wall_ns_to_secs(clock::wall_ns());
                    let recv_mono = clock::ns_to_secs(clock::mono_ns());
                    let allowed: HashSet<String> = sym_to_key.keys().cloned().collect();
                    match parse_sentinel_tickers(ex, &raw, recv_wall, recv_mono, &allowed) {
                        Ok(parsed) => {
                            if let Ok(mut l) = limiter.lock() {
                                l.record_success(ex);
                            }
                            for (raw_sym, q) in parsed {
                                if let Some(key) = sym_to_key.get(&raw_sym) {
                                    res.quotes.push((key.clone(), q));
                                }
                            }
                        }
                        Err(ParseError::RateLimited) => {
                            let now_ns = clock::mono_ns();
                            if let Ok(mut l) = limiter.lock() {
                                let rl = l.record_local_rate_limit(
                                    ex,
                                    now_ns,
                                    DEFAULT_429_RETRY_S,
                                    429,
                                );
                                res.rate_limits.push(rl);
                            }
                            warn!(venue = ex, "sentinel ticker JSON body rate_limited");
                            res.ticker_errors += 1;
                        }
                        Err(_) => {
                            res.ticker_errors += 1;
                        }
                    }
                }
                Ok(FetchOutcome::RateLimited { status, retry_after }) => {
                    let now_ns = clock::mono_ns();
                    let default_s = if status == 418 {
                        DEFAULT_418_RETRY_S
                    } else {
                        DEFAULT_429_RETRY_S
                    };
                    if let Ok(mut l) = limiter.lock() {
                        let rl = l.record_local_rate_limit(
                            ex,
                            now_ns,
                            retry_after.unwrap_or(default_s),
                            status,
                        );
                        warn!(venue = ex, status = status, retry_s = rl.retry_after_s, "sentinel HTTP rate limited");
                        res.rate_limits.push(rl);
                    }
                    res.ticker_unavailable += 1;
                }
                Ok(FetchOutcome::HttpError) | Err(_) => {
                    if let Ok(mut l) = limiter.lock() {
                        l.record_transient_error(ex, clock::ns_to_secs(clock::mono_ns()));
                    }
                    res.ticker_errors += 1;
                }
            }
        }
        res
    }

    async fn fetch_bounded(
        &self,
        url: &str,
        timeout: Duration,
    ) -> Result<FetchOutcome, reqwest::Error> {
        let mut resp = self.client.get(url).timeout(timeout).send().await?;
        let status = resp.status().as_u16();
        if status == 429 || status == 418 {
            let retry_after = parse_retry_after_header(
                resp.headers()
                    .get(reqwest::header::RETRY_AFTER)
                    .and_then(|v| v.to_str().ok()),
            );
            return Ok(FetchOutcome::RateLimited {
                status,
                retry_after,
            });
        }
        if status != 200 {
            return Ok(FetchOutcome::HttpError);
        }
        let mut buf = Vec::with_capacity(64 * 1024);
        while let Some(chunk) = resp.chunk().await? {
            if buf.len().saturating_add(chunk.len()) > MAX_PAYLOAD_BYTES {
                return Ok(FetchOutcome::HttpError);
            }
            buf.extend_from_slice(&chunk);
        }
        Ok(FetchOutcome::Ok(buf))
    }
}

enum FetchOutcome {
    Ok(Vec<u8>),
    RateLimited { status: u16, retry_after: Option<f64> },
    HttpError,
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn static_split_matches_fast_io_rates_and_admits_1hz_binance() {
        let mut rl = VenueRateLimiter::new();
        // Binance weight=5, rate=6/s -> 初始即放行 1 次，1.0s 后补满再放行
        assert!(rl.admit("binance", 10.0));
        assert!(!rl.admit("binance", 10.1));
        assert!(rl.admit("binance", 11.0));
        // 其余 4 所 rate=1.5/s, weight=1
        for ex in ["bybit", "okx", "gate", "bitget"] {
            assert!(rl.admit(ex, 10.0), "{ex}");
            assert!(!rl.admit(ex, 10.1), "{ex}");
            assert!(rl.admit(ex, 11.0), "{ex}");
        }
    }

    #[test]
    fn external_429_interlock_blocks_and_clamps_to_60s() {
        let mut rl = VenueRateLimiter::new();
        let now_ns = 100_000_000_000u64;
        let msg = VenueRateLimitMsg {
            venue: "okx".into(),
            retry_after_s: 999.0, // 恶意/异常大值必须夹紧在 60s 内
            until_mono_ns: now_ns + 999_000_000_000,
            http_status: 429,
            origin: "python".into(),
        };
        rl.apply_external_rate_limit(&msg, now_ns);
        assert!(rl.is_rate_limited("okx", 159.0));
        assert!(!rl.is_rate_limited("okx", 160.1));
    }
}
