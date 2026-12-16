//! 同源单调钟与墙钟工具：Linux 下强制使用 CLOCK_MONOTONIC / CLOCK_REALTIME（禁 Instant）。

/// 返回单调时钟纳秒数（Linux 下与 Python `time.monotonic()` 严格同源 `CLOCK_MONOTONIC`）。
#[cfg(unix)]
pub fn mono_ns() -> u64 {
    let ts = rustix::time::clock_gettime(rustix::time::ClockId::Monotonic);
    let secs = ts.tv_sec.max(0) as u64;
    let nanos = ts.tv_nsec.max(0) as u64;
    secs.saturating_mul(1_000_000_000).saturating_add(nanos)
}

/// 返回墙钟纳秒数（Unix epoch 起，与 Python `time.time()` 同源 `CLOCK_REALTIME`）。
#[cfg(unix)]
pub fn wall_ns() -> i64 {
    let ts = rustix::time::clock_gettime(rustix::time::ClockId::Realtime);
    let secs = ts.tv_sec as i64;
    let nanos = ts.tv_nsec as i64;
    secs.saturating_mul(1_000_000_000).saturating_add(nanos)
}

#[cfg(not(unix))]
pub fn mono_ns() -> u64 {
    use std::sync::OnceLock;
    use std::time::Instant;
    static START: OnceLock<Instant> = OnceLock::new();
    let elapsed = START.get_or_init(Instant::now).elapsed();
    elapsed.as_nanos().min(u64::MAX as u128) as u64
}

#[cfg(not(unix))]
pub fn wall_ns() -> i64 {
    use std::time::{SystemTime, UNIX_EPOCH};
    match SystemTime::now().duration_since(UNIX_EPOCH) {
        Ok(d) => d.as_nanos().min(i64::MAX as u128) as i64,
        Err(_) => 0,
    }
}

#[inline]
pub fn ns_to_secs(ns: u64) -> f64 {
    let secs = (ns / 1_000_000_000) as f64;
    let rem = (ns % 1_000_000_000) as f64;
    secs + rem * 1e-9
}

#[inline]
pub fn wall_ns_to_secs(ns: i64) -> f64 {
    let secs = (ns / 1_000_000_000) as f64;
    let rem = (ns % 1_000_000_000) as f64;
    secs + rem * 1e-9
}

#[inline]
pub fn secs_to_ns(s: f64) -> u64 {
    if !s.is_finite() || s <= 0.0 {
        return 0;
    }
    let whole = s.trunc();
    if whole >= (u64::MAX / 1_000_000_000) as f64 {
        return u64::MAX;
    }
    let whole_ns = (whole as u64).saturating_mul(1_000_000_000);
    let frac_ns = ((s - whole) * 1e9).round().max(0.0) as u64;
    whole_ns.saturating_add(frac_ns)
}
