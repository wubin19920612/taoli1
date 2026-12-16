//! 精确十进制 tick 上限比较（对应 `ws_residency.py:_exact_decimal_tick_le`）与 Sentinel 9 步粗筛引擎。

use crate::parser::{parse_sentinel_tickers, valid_bbo, TickerQuote};
use md_proto::{
    SentinelBaselineEntryWire, SentinelBaselineMsg, SentinelCatalogMsg, SentinelHintWire,
    SentinelHotParamsMsg, SentinelInstrumentWire, SentinelTeeResultMsg, TeeHeader,
    TEE_FLAG_RESET_ROUND, TEE_FLAG_ROUND_END, TEE_FLAG_UNAVAILABLE, VENUE_ROUND_COMMIT,
};
use std::collections::{BTreeMap, HashMap, HashSet};

pub const HINT_TTL_S: f64 = 0.750;
pub const ROUND_CAP: usize = 2;
pub const DIRECTION_COOLDOWN_S: f64 = 5.0;
pub const REJECT_DELAYS_S: [f64; 4] = [10.0, 20.0, 40.0, 60.0];
pub const REJECT_RECOVERY_S: f64 = 60.0;
pub const STORM_DIRECTIONS: usize = 20;
pub const STORM_DURATION_S: f64 = 60.0;
pub const STORM_MULTIPLIER: f64 = 1.5;
pub const DEFAULT_LEG_FEE_BPS: f64 = 6.0;

const SUPPORTED_FIELDS_EXCHANGES: [&str; 5] = ["binance", "bybit", "okx", "gate", "bitget"];
const DEX_VENUES: [&str; 3] = ["aster", "hyperliquid", "lighter"];
const V2_EXCHANGES: [&str; 8] = [
    "binance",
    "bybit",
    "okx",
    "gate",
    "bitget",
    "aster",
    "hyperliquid",
    "lighter",
];

#[inline]
fn supported_base(base: &str) -> bool {
    !base.is_empty()
        && base
            .bytes()
            .all(|b| b.is_ascii_uppercase() || b.is_ascii_digit())
}

#[inline]
fn valid_v2_raw(raw: &str) -> bool {
    let len = raw.len();
    (1..=40).contains(&len)
        && raw
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'-'))
}

#[inline]
fn valid_v2_quote(quote: &str) -> bool {
    matches!(quote, "USDT" | "USDC")
}

fn pair_key(base: &str, a: &str, b: &str) -> Option<String> {
    if !supported_base(base)
        || a == b
        || !matches!(a, "binance" | "bybit" | "okx" | "gate" | "bitget" | "aster")
        || !matches!(b, "binance" | "bybit" | "okx" | "gate" | "bitget" | "aster")
    {
        return None;
    }
    let (first, second) = if a <= b { (a, b) } else { (b, a) };
    Some(format!("{base}|{first}|{second}"))
}

fn pair_key_v2(
    base: &str,
    buy: &str,
    sell: &str,
    buy_raw: &str,
    sell_raw: &str,
    buy_quote: &str,
    sell_quote: &str,
) -> Option<String> {
    if !supported_base(base)
        || buy == sell
        || !V2_EXCHANGES.contains(&buy)
        || !V2_EXCHANGES.contains(&sell)
        || !valid_v2_raw(buy_raw)
        || !valid_v2_raw(sell_raw)
        || !valid_v2_quote(buy_quote)
        || !valid_v2_quote(sell_quote)
    {
        return None;
    }
    Some(format!(
        "v2|{base}|{buy}:{buy_raw}:{buy_quote}>{sell}:{sell_raw}:{sell_quote}"
    ))
}

// ============================================================================
// 精确无舍入正十进制比较：t * 10^4 <= c * m（与 Python Decimal _exact_decimal_tick_le 对齐）
// ============================================================================

#[derive(Debug, Clone)]
struct PosDecimal {
    /// 十进制有效数字（小端，低位在前，已去除前后导零）。
    digits: Vec<u8>,
    /// 10 的指数：数值 = sum(digits[i] * 10^i) * 10^exp。
    exp: i64,
}

impl PosDecimal {
    fn parse(raw: &str) -> Option<Self> {
        let s = raw.trim();
        if s.is_empty() {
            return None;
        }
        let s = match s.as_bytes()[0] {
            b'-' => return None,
            b'+' => &s[1..],
            _ => s,
        };
        let (mantissa, exp_part) = match s.find(['e', 'E']) {
            Some(pos) => (&s[..pos], Some(&s[pos + 1..])),
            None => (s, None),
        };
        let mut exp: i64 = match exp_part {
            Some(ep) => ep.parse::<i64>().ok()?,
            None => 0,
        };
        let mut seen_dot = false;
        let mut frac_digits: i64 = 0;
        let mut msb_digits = Vec::with_capacity(mantissa.len());
        for b in mantissa.bytes() {
            if b == b'.' {
                if seen_dot {
                    return None;
                }
                seen_dot = true;
            } else if b.is_ascii_digit() {
                msb_digits.push(b - b'0');
                if seen_dot {
                    frac_digits += 1;
                }
            } else {
                return None;
            }
        }
        if msb_digits.is_empty() {
            return None;
        }
        exp = exp.checked_sub(frac_digits)?;
        // 去前导零
        let first_nz = msb_digits.iter().position(|&d| d != 0)?;
        let mut trimmed = &msb_digits[first_nz..];
        // 去尾随零并提升指数
        while trimmed.last() == Some(&0) {
            trimmed = &trimmed[..trimmed.len() - 1];
            exp = exp.checked_add(1)?;
        }
        let mut digits = trimmed.to_vec();
        digits.reverse(); // 转为小端
        Some(Self { digits, exp })
    }

    fn from_f64(v: f64) -> Option<Self> {
        if !v.is_finite() || v <= 0.0 {
            return None;
        }
        Self::parse(&format!("{v}"))
    }

    fn adjusted(&self) -> i64 {
        self.exp + (self.digits.len() as i64) - 1
    }

    fn mul(&self, other: &Self) -> Self {
        let mut acc = vec![0u16; self.digits.len() + other.digits.len()];
        for (i, &a) in self.digits.iter().enumerate() {
            let mut carry = 0u16;
            for (j, &b) in other.digits.iter().enumerate() {
                let prod = acc[i + j] + (a as u16) * (b as u16) + carry;
                acc[i + j] = prod % 10;
                carry = prod / 10;
            }
            let mut k = i + other.digits.len();
            while carry > 0 {
                let sum = acc[k] + carry;
                acc[k] = sum % 10;
                carry = sum / 10;
                k += 1;
            }
        }
        while acc.len() > 1 && acc.last() == Some(&0) {
            acc.pop();
        }
        let mut exp = self.exp + other.exp;
        let mut digits: Vec<u8> = acc.into_iter().map(|d| d as u8).collect();
        let trailing = digits.iter().take_while(|&&d| d == 0).count();
        if trailing > 0 && trailing < digits.len() {
            digits.drain(..trailing);
            exp += trailing as i64;
        }
        Self { digits, exp }
    }

    fn cmp_exact(&self, other: &Self) -> std::cmp::Ordering {
        let a_adj = self.adjusted();
        let b_adj = other.adjusted();
        if a_adj != b_adj {
            return a_adj.cmp(&b_adj);
        }
        let min_exp = self.exp.min(other.exp);
        let a_shift = (self.exp - min_exp) as usize;
        let b_shift = (other.exp - min_exp) as usize;
        let max_pos = (self.digits.len() + a_shift).max(other.digits.len() + b_shift);
        for pos in (0..max_pos).rev() {
            let ad = if pos >= a_shift && pos - a_shift < self.digits.len() {
                self.digits[pos - a_shift]
            } else {
                0
            };
            let bd = if pos >= b_shift && pos - b_shift < other.digits.len() {
                other.digits[pos - b_shift]
            } else {
                0
            };
            if ad != bd {
                return ad.cmp(&bd);
            }
        }
        std::cmp::Ordering::Equal
    }
}

/// 严格对齐 `ws_residency.py:_leg_passes_tick_cap(..., is_resident=False)`。
fn leg_passes_tick_cap(
    tick_str: &str,
    tick_f: Option<f64>,
    price_grid_kind: Option<&str>,
    mid: f64,
    max_open_tick_bps: Option<f64>,
) -> bool {
    let Some(cap) = max_open_tick_bps else {
        return true;
    };
    if !cap.is_finite() || cap < 0.0 {
        return false;
    }
    if cap == 0.0 {
        return true;
    }
    if price_grid_kind.map(|s| !s.is_empty()).unwrap_or(false) {
        return true;
    }
    if !mid.is_finite() || mid <= 0.0 {
        return true;
    }
    let raw_tick = match tick_f {
        Some(t) if t.is_finite() && t > 0.0 => t,
        _ => {
            if PosDecimal::parse(tick_str).is_none() {
                return false;
            }
            0.0
        }
    };
    if (1e-250..1e250).contains(&cap)
        && (1e-250..1e250).contains(&raw_tick)
        && (1e-250..1e250).contains(&mid)
    {
        let tick_bps = raw_tick * 10_000.0 / mid;
        if !tick_bps.is_finite() {
            return false;
        }
        if tick_bps <= cap * (1.0 - 1e-9) {
            return true;
        }
        if tick_bps >= cap * (1.0 + 1e-9) {
            return false;
        }
    }
    let Some(mut t_d) = PosDecimal::parse(tick_str) else {
        return false;
    };
    let Some(m_d) = PosDecimal::from_f64(mid) else {
        return false;
    };
    let Some(c_d) = PosDecimal::from_f64(cap) else {
        return false;
    };
    t_d.exp += 4; // t * 10_000
    let rhs = c_d.mul(&m_d);
    t_d.cmp_exact(&rhs).is_le()
}

// ============================================================================
// Sentinel 计划快照与 9 步粗筛状态机
// ============================================================================

#[derive(Debug, Clone)]
pub struct InstrumentEntry {
    pub key: String,
    pub exchange: String,
    pub market_type: String,
    pub raw_symbol: String,
    pub base: String,
    pub quote: String,
    pub tick_str: String,
    pub tick_f: Option<f64>,
    pub multiplier_f: Option<f64>,
    pub price_grid_kind: Option<String>,
    pub volume_usd: Option<f64>,
}

impl From<SentinelInstrumentWire> for InstrumentEntry {
    fn from(w: SentinelInstrumentWire) -> Self {
        let tick_f = w.tick.trim().parse::<f64>().ok().filter(|v| v.is_finite());
        let multiplier_f = w
            .multiplier
            .trim()
            .parse::<f64>()
            .ok()
            .filter(|v| v.is_finite() && *v > 0.0);
        Self {
            key: w.key,
            exchange: w.exchange,
            market_type: w.market_type,
            raw_symbol: w.raw_symbol,
            base: w.base,
            quote: w.quote,
            tick_str: w.tick,
            tick_f,
            multiplier_f,
            price_grid_kind: w.price_grid_kind,
            volume_usd: w.volume_usd.filter(|v| v.is_finite()),
        }
    }
}

#[derive(Debug, Clone)]
pub struct BaselineEntry {
    pub ready: bool,
    pub blocked: bool,
    pub baseline_bps: Option<f64>,
    pub mad_bps: Option<f64>,
}

impl From<SentinelBaselineEntryWire> for BaselineEntry {
    fn from(w: SentinelBaselineEntryWire) -> Self {
        Self {
            ready: w.ready,
            blocked: w.blocked,
            baseline_bps: w.baseline_bps.filter(|v| v.is_finite()),
            mad_bps: w.mad_bps.filter(|v| v.is_finite()),
        }
    }
}

#[derive(Debug, Clone)]
pub struct HotParams {
    pub plan_gen: u64,
    pub control_revision: u64,
    pub fee_bps_by_exchange: BTreeMap<String, Option<f64>>,
    pub maker_fee_bps_by_exchange: BTreeMap<String, Option<f64>>,
    pub maker_enabled: bool,
    pub min_excess_bps: f64,
    pub min_target_net_bps: f64,
    pub min_quote_volume_usd: f64,
    pub max_baseline_bps: f64,
    pub max_baseline_mad_bps: f64,
    pub max_open_tick_bps: Option<f64>,
    pub convergence_fraction: f64,
    pub fx_drift_buffer_bps: f64,
    pub cooldown_keys: HashSet<String>,
    pub ws_covered_edges: HashSet<(String, String)>,
    pub excluded_exchanges: HashSet<String>,
    pub open_gate_allowed: bool,
    pub open_gate_gen: i64,
    pub open_gate_ts: f64,
    pub paused: bool,
    pub interval_s: f64,
    pub prewarm_enabled: bool,
    pub trigger_rpm: f64,
    pub tee_mode: bool,
}

impl Default for HotParams {
    fn default() -> Self {
        Self {
            plan_gen: 0,
            control_revision: 0,
            fee_bps_by_exchange: BTreeMap::new(),
            maker_fee_bps_by_exchange: BTreeMap::new(),
            maker_enabled: false,
            min_excess_bps: 15.0,
            min_target_net_bps: 5.0,
            min_quote_volume_usd: 1_000_000.0,
            max_baseline_bps: f64::NAN,
            max_baseline_mad_bps: f64::NAN,
            max_open_tick_bps: None,
            convergence_fraction: 0.5,
            fx_drift_buffer_bps: 2.5,
            cooldown_keys: HashSet::new(),
            ws_covered_edges: HashSet::new(),
            excluded_exchanges: HashSet::new(),
            open_gate_allowed: false,
            open_gate_gen: -1,
            open_gate_ts: 0.0,
            paused: true,
            interval_s: 1.0,
            prewarm_enabled: true,
            trigger_rpm: 60.0,
            tee_mode: false,
        }
    }
}

#[derive(Debug, Clone)]
struct Candidate {
    buy_key: String,
    sell_key: String,
    base: String,
    side_mode: &'static str,
    buy: TickerQuote,
    sell: TickerQuote,
    net: f64,
    target_net: f64,
}

impl Candidate {
    #[inline]
    fn passes(&self, min_excess: f64, min_target: f64, mult: f64) -> bool {
        self.net >= min_excess * mult && self.target_net >= min_target * mult
    }
}

#[derive(Debug, Default, Clone)]
pub struct ScanOutcome {
    pub plan_gen: u64,
    pub open_gate_gen: i64,
    pub control_revision: u64,
    pub matched_directions: u64,
    pub storm_active: bool,
    pub storm_until: Option<f64>,
    pub hints: Vec<SentinelHintWire>,
    pub prewarm_keys: Vec<String>,
}

/// 分块同步缓冲：严格要求 `reset=true, chunk_index=0` 开启新 sync_id，按序递增拼接，
/// 拒绝未知 sync_id 或乱序 `!reset` 孤儿分片，仅最后一片到达后原子切换。
#[derive(Default)]
struct StagingCatalog {
    sync_id: u64,
    next_chunk_index: u32,
    instruments: HashMap<String, InstrumentEntry>,
}

#[derive(Default)]
struct StagingBaseline {
    sync_id: u64,
    next_chunk_index: u32,
    states: HashMap<String, Option<BaselineEntry>>,
}

/// Sentinel 粗筛核心引擎（无锁纯内存，由单任务拥有或由调用方加锁保护）。
pub struct SentinelEngine {
    pub has_plan: bool,
    pub instruments_by_key: HashMap<String, InstrumentEntry>,
    pub baseline_states: HashMap<String, Option<BaselineEntry>>,
    pub hot: HotParams,
    pub local_gate_epoch: u64,
    staging_catalog: Option<StagingCatalog>,
    staging_baseline: Option<StagingBaseline>,
    next_hint_id: u64,
    tokens: f64,
    token_at: Option<f64>,
    cooldown_until: HashMap<(String, String), f64>,
    reject_streaks: HashMap<(String, String), (usize, f64)>,
    storm_until: f64,
    pub scan_rounds: u64,
    pub matched_directions_total: u64,
    pub storm_activations: u64,
    pub hints_emitted_total: u64,
    pub rejections_total: u64,
}

impl Default for SentinelEngine {
    fn default() -> Self {
        Self::new()
    }
}

impl SentinelEngine {
    pub fn new() -> Self {
        Self {
            has_plan: false,
            instruments_by_key: HashMap::new(),
            baseline_states: HashMap::new(),
            hot: HotParams::default(),
            local_gate_epoch: 0,
            staging_catalog: None,
            staging_baseline: None,
            next_hint_id: 1,
            tokens: ROUND_CAP as f64,
            token_at: None,
            cooldown_until: HashMap::new(),
            reject_streaks: HashMap::new(),
            storm_until: f64::NEG_INFINITY,
            scan_rounds: 0,
            matched_directions_total: 0,
            storm_activations: 0,
            hints_emitted_total: 0,
            rejections_total: 0,
        }
    }

    pub fn apply_catalog_chunk(&mut self, msg: SentinelCatalogMsg) {
        if msg.reset {
            if msg.chunk_index != 0 {
                self.staging_catalog = None;
                return;
            }
            self.staging_catalog = Some(StagingCatalog {
                sync_id: msg.sync_id,
                next_chunk_index: 0,
                instruments: HashMap::new(),
            });
        }
        let Some(staging) = self.staging_catalog.as_mut() else {
            return;
        };
        if staging.sync_id != msg.sync_id || staging.next_chunk_index != msg.chunk_index {
            self.staging_catalog = None;
            return;
        }
        for inst in msg.instruments {
            let entry: InstrumentEntry = inst.into();
            staging.instruments.insert(entry.key.clone(), entry);
        }
        staging.next_chunk_index = staging.next_chunk_index.saturating_add(1);
        if msg.is_final {
            if let Some(done) = self.staging_catalog.take() {
                self.instruments_by_key = done.instruments;
            }
        }
    }

    pub fn apply_baseline_chunk(&mut self, msg: SentinelBaselineMsg) {
        if msg.reset {
            if msg.chunk_index != 0 {
                self.staging_baseline = None;
                return;
            }
            self.staging_baseline = Some(StagingBaseline {
                sync_id: msg.sync_id,
                next_chunk_index: 0,
                states: HashMap::new(),
            });
        }
        let Some(staging) = self.staging_baseline.as_mut() else {
            return;
        };
        if staging.sync_id != msg.sync_id || staging.next_chunk_index != msg.chunk_index {
            self.staging_baseline = None;
            return;
        }
        for (k, v) in msg.states {
            staging.states.insert(k, v.map(Into::into));
        }
        staging.next_chunk_index = staging.next_chunk_index.saturating_add(1);
        if msg.is_final {
            if let Some(done) = self.staging_baseline.take() {
                self.baseline_states = done.states;
            }
        }
    }

    pub fn reset_sync_epoch(&mut self) {
        self.staging_catalog = None;
        self.staging_baseline = None;
        self.hot.plan_gen = 0;
        self.hot.control_revision = 0;
        self.local_gate_epoch = self.local_gate_epoch.saturating_add(1);
    }

    pub fn apply_hotparams(&mut self, msg: SentinelHotParamsMsg) {
        // 拒绝旧代际乱序 HOTPARAMS（仅在 clear_plan 或 plan_gen/control_revision 不倒退时受理）。
        if !msg.clear_plan
            && self.has_plan
            && (msg.plan_gen < self.hot.plan_gen
                || (msg.plan_gen == self.hot.plan_gen && msg.control_revision < self.hot.control_revision))
        {
            return;
        }
        if msg.clear_plan {
            self.has_plan = false;
        }
        // 若 trigger_rpm 发生变更，按 Python 重建 Sentinel 语义重置令牌水位（但保留单调 hint_id）。
        let new_rpm = if msg.trigger_rpm.is_finite() && msg.trigger_rpm > 0.0 {
            msg.trigger_rpm
        } else {
            60.0
        };
        if (new_rpm - self.hot.trigger_rpm).abs() > 1e-12 {
            self.tokens = ROUND_CAP as f64;
            self.token_at = None;
        }
        let interval_s = if msg.interval_s.is_finite() && msg.interval_s > 0.0 {
            msg.interval_s
        } else {
            1.0
        };
        // 内部 local_gate_epoch 用于阻断飞行中轮询跨越门禁关闭/暂停窗口；
        // 线协议 control_revision 严格透传 Python 权威值，严禁 Rust 私自加一导致两端修订号漂移。
        if !msg.open_gate_allowed
            || msg.paused
            || msg.open_gate_allowed != self.hot.open_gate_allowed
            || msg.paused != self.hot.paused
            || msg.open_gate_gen != self.hot.open_gate_gen
            || msg.plan_gen != self.hot.plan_gen
            || msg.control_revision != self.hot.control_revision
        {
            self.local_gate_epoch = self.local_gate_epoch.saturating_add(1);
        }
        self.hot = HotParams {
            plan_gen: msg.plan_gen,
            control_revision: msg.control_revision,
            fee_bps_by_exchange: msg.fee_bps_by_exchange,
            maker_fee_bps_by_exchange: msg.maker_fee_bps_by_exchange,
            maker_enabled: msg.maker_enabled,
            min_excess_bps: msg.min_excess_bps,
            min_target_net_bps: msg.min_target_net_bps,
            min_quote_volume_usd: msg.min_quote_volume_usd,
            max_baseline_bps: msg.max_baseline_bps.unwrap_or(f64::NAN),
            max_baseline_mad_bps: msg.max_baseline_mad_bps.unwrap_or(f64::NAN),
            max_open_tick_bps: msg.max_open_tick_bps,
            convergence_fraction: msg.convergence_fraction,
            fx_drift_buffer_bps: msg.fx_drift_buffer_bps,
            cooldown_keys: msg.cooldown_keys.into_iter().collect(),
            ws_covered_edges: msg
                .ws_covered_edges
                .into_iter()
                .map(|[a, b]| (a, b))
                .collect(),
            excluded_exchanges: msg.excluded_exchanges.into_iter().collect(),
            open_gate_allowed: msg.open_gate_allowed,
            open_gate_gen: msg.open_gate_gen,
            open_gate_ts: msg.open_gate_ts,
            paused: msg.paused,
            interval_s,
            prewarm_enabled: msg.prewarm_enabled,
            trigger_rpm: new_rpm,
            tee_mode: msg.tee_mode,
        };
        if !msg.clear_plan && msg.plan_gen > 0 {
            self.has_plan = true;
        }
    }

    pub fn record_reject(&mut self, buy_key: String, sell_key: String, now_mono: f64) {
        let edge = (buy_key, sell_key);
        let (prev_streak, recovery_at) = self
            .reject_streaks
            .get(&edge)
            .copied()
            .unwrap_or((usize::MAX, f64::NEG_INFINITY));
        let index = if now_mono < recovery_at && prev_streak != usize::MAX {
            (prev_streak + 1).min(REJECT_DELAYS_S.len() - 1)
        } else {
            0
        };
        let until = now_mono + REJECT_DELAYS_S[index];
        self.reject_streaks
            .insert(edge.clone(), (index, until + REJECT_RECOVERY_S));
        let prev_cd = self
            .cooldown_until
            .get(&edge)
            .copied()
            .unwrap_or(f64::NEG_INFINITY);
        self.cooldown_until.insert(edge, until.max(prev_cd));
        self.rejections_total += 1;
    }

    pub fn can_scan(&self) -> bool {
        self.has_plan && !self.hot.paused && self.hot.open_gate_allowed
    }

    /// 按交易所提取允许的 `raw_symbol -> market_key` 映射（严格对齐 `sentinel.py:_poll_once`）。
    pub fn raw_symbol_map_by_venue(&self) -> HashMap<&'static str, HashMap<String, String>> {
        let mut out: HashMap<&'static str, HashMap<String, String>> = HashMap::new();
        for ex in SUPPORTED_FIELDS_EXCHANGES {
            if !self.hot.excluded_exchanges.contains(ex) {
                out.insert(ex, HashMap::new());
            }
        }
        for (key, inst) in &self.instruments_by_key {
            if inst.market_type != "future" {
                continue;
            }
            if let Some(m) = out.get_mut(inst.exchange.as_str()) {
                m.insert(inst.raw_symbol.clone(), key.clone());
            }
        }
        out
    }

    fn lookup_baseline(
        &self,
        base: &str,
        buy: &InstrumentEntry,
        sell: &InstrumentEntry,
    ) -> Option<(&BaselineEntry, f64)> {
        let v2_key = pair_key_v2(
            base,
            &buy.exchange,
            &sell.exchange,
            &buy.raw_symbol,
            &sell.raw_symbol,
            &buy.quote,
            &sell.quote,
        )?;
        let (state_opt, reverse) = if let Some(entry) = self.baseline_states.get(&v2_key) {
            (entry.as_ref(), false)
        } else if buy.quote == "USDT" && sell.quote == "USDT" {
            let v1_key = pair_key(base, &buy.exchange, &sell.exchange)?;
            let rev = buy.exchange > sell.exchange;
            (
                self.baseline_states.get(&v1_key).and_then(|o| o.as_ref()),
                rev,
            )
        } else {
            (None, false)
        };
        let state = state_opt?;
        let mut bps = state.baseline_bps?;
        if reverse {
            if bps > -10_000.0 {
                bps = -bps / (1.0 + bps / 10_000.0);
            } else {
                return None;
            }
        }
        if !bps.is_finite() {
            return None;
        }
        Some((state, bps))
    }

    fn collect_candidates(
        &self,
        quotes_in_order: &[(String, TickerQuote)],
        factor: f64,
    ) -> Vec<Candidate> {
        let mut excluded: HashSet<&str> = self
            .hot
            .excluded_exchanges
            .iter()
            .map(String::as_str)
            .collect();
        for d in DEX_VENUES {
            excluded.insert(d);
        }

        let mut taker_fees: HashMap<&str, f64> = HashMap::new();
        let mut maker_fees: HashMap<&str, Option<f64>> = HashMap::new();
        for ex in SUPPORTED_FIELDS_EXCHANGES {
            if excluded.contains(ex) {
                continue;
            }
            // 对齐 sentinel.py:344-346：显式 None/NaN 费率必须 fail-closed 剔除该所，仅键缺失时回退 6.0bp。
            let tf = match self.hot.fee_bps_by_exchange.get(ex) {
                None => DEFAULT_LEG_FEE_BPS,
                Some(Some(v)) if v.is_finite() && *v >= 0.0 => *v,
                Some(_) => continue,
            };
            taker_fees.insert(ex, tf);
            if let Some(raw_m_opt) = self.hot.maker_fee_bps_by_exchange.get(ex) {
                let clamped = raw_m_opt.filter(|v| v.is_finite()).map(|v| v.max(0.0));
                maker_fees.insert(ex, clamped);
            } else {
                maker_fees.insert(ex, Some(tf));
            }
        }

        // 按 base 分组并保持引号到达顺序（保证极端平手下与 Python 行为一致）
        let mut base_order: Vec<&str> = Vec::new();
        let mut by_base: HashMap<&str, Vec<(&str, &InstrumentEntry, TickerQuote)>> = HashMap::new();
        for (key, quote) in quotes_in_order {
            if self.hot.cooldown_keys.contains(key) {
                continue;
            }
            let Some(inst) = self.instruments_by_key.get(key) else {
                continue;
            };
            if inst.market_type != "future"
                || !taker_fees.contains_key(inst.exchange.as_str())
                || !valid_bbo(quote.bid, quote.ask)
                || !quote.recv_mono.is_finite()
            {
                continue;
            }
            let base = inst.base.as_str();
            if !by_base.contains_key(base) {
                base_order.push(base);
            }
            by_base
                .entry(base)
                .or_default()
                .push((key.as_str(), inst, *quote));
        }

        let half_mult = factor * 0.5;
        let half_min_excess = self.hot.min_excess_bps * half_mult;
        let half_min_target = self.hot.min_target_net_bps * half_mult;
        let full_min_excess = self.hot.min_excess_bps * factor;
        let full_min_target = self.hot.min_target_net_bps * factor;
        let maker_enabled = self.hot.maker_enabled;
        let conv_frac = self.hot.convergence_fraction;
        let fx_drift = self.hot.fx_drift_buffer_bps;
        let max_tick_bps = self.hot.max_open_tick_bps;
        let min_vol = self.hot.min_quote_volume_usd;
        let max_bl = self.hot.max_baseline_bps;
        let max_mad = self.hot.max_baseline_mad_bps;

        let mut common_cache: HashMap<&str, Option<(f64, f64)>> = HashMap::new();
        let mut tick_cache: HashMap<&str, bool> = HashMap::new();
        let mut out = Vec::new();

        for base in base_order {
            let legs = &by_base[base];
            if legs.len() < 2 {
                continue;
            }
            for i in 0..legs.len() {
                for j in (i + 1)..legs.len() {
                    let (a, ai, aq) = legs[i];
                    let (b, bi, bq) = legs[j];
                    if self
                        .hot
                        .ws_covered_edges
                        .contains(&(a.to_string(), b.to_string()))
                        || self
                            .hot
                            .ws_covered_edges
                            .contains(&(b.to_string(), a.to_string()))
                    {
                        continue;
                    }
                    let (ae, be) = (ai.exchange.as_str(), bi.exchange.as_str());
                    if ae == be {
                        continue;
                    }
                    let fx_buf = if ai.quote == bi.quote { 0.0 } else { fx_drift };
                    let skew_s = if ae == "gate" || be == "gate" {
                        0.30
                    } else {
                        1.5
                    };
                    let (ta, tb) = (aq.exch_ts, bq.exch_ts);
                    if !(ta.is_finite()
                        && tb.is_finite()
                        && ta.min(tb) > 0.0
                        && ta.max(tb) <= ta.min(tb) + skew_s)
                    {
                        continue;
                    }
                    let ca = *common_cache.entry(a).or_insert_with(|| {
                        let m = ai.multiplier_f?;
                        let (cb, ca) = (aq.bid / m, aq.ask / m);
                        valid_bbo(cb, ca).then_some((cb, ca))
                    });
                    let cb = *common_cache.entry(b).or_insert_with(|| {
                        let m = bi.multiplier_f?;
                        let (cb, ca) = (bq.bid / m, bq.ask / m);
                        valid_bbo(cb, ca).then_some((cb, ca))
                    });
                    let (Some(ca), Some(cb)) = (ca, cb) else {
                        continue;
                    };
                    let (fee_a, fee_b) = (taker_fees[ae], taker_fees[be]);
                    let (maker_a, maker_b) = (maker_fees[ae], maker_fees[be]);

                    let dirs = [
                        ((a, ai, aq, ca, fee_a, maker_a), (b, bi, bq, cb, fee_b, maker_b)),
                        ((b, bi, bq, cb, fee_b, maker_b), (a, ai, aq, ca, fee_a, maker_a)),
                    ];
                    for (
                        (buy_key, buy, buy_quote, (buy_bid, buy_ask), buy_taker, buy_maker),
                        (sell_key, sell, sell_quote, (sell_bid, sell_ask), sell_taker, sell_maker),
                    ) in dirs
                    {
                        let Some((state, baseline_bps)) = self.lookup_baseline(base, buy, sell) else {
                            continue;
                        };
                        let mut best: Option<Candidate> = None;
                        let mut best_key: Option<(bool, f64, f64)> = None;

                        let mut try_mode = |mode: &'static str, gross: f64, rt: f64| {
                            let excess = gross - baseline_bps;
                            let net = excess - rt - fx_buf;
                            let target_net = excess * conv_frac - rt - fx_buf;
                            if net.is_finite()
                                && target_net.is_finite()
                                && net >= half_min_excess
                                && target_net >= half_min_target
                            {
                                let passes_full =
                                    net >= full_min_excess && target_net >= full_min_target;
                                let ck = (passes_full, net, target_net);
                                let better = match best_key {
                                    None => true,
                                    Some(bk) => {
                                        (ck.0 > bk.0)
                                            || (ck.0 == bk.0 && ck.1 > bk.1)
                                            || (ck.0 == bk.0 && ck.1 == bk.1 && ck.2 > bk.2)
                                    }
                                };
                                if better {
                                    best = Some(Candidate {
                                        buy_key: buy_key.to_string(),
                                        sell_key: sell_key.to_string(),
                                        base: base.to_string(),
                                        side_mode: mode,
                                        buy: buy_quote,
                                        sell: sell_quote,
                                        net,
                                        target_net,
                                    });
                                    best_key = Some(ck);
                                }
                            }
                        };

                        // 1) taker_taker
                        try_mode(
                            "taker_taker",
                            (sell_bid / buy_ask - 1.0) * 10_000.0,
                            2.0 * (buy_taker + sell_taker),
                        );
                        if maker_enabled {
                            // 2) maker_buy
                            if let Some(bm) = buy_maker {
                                try_mode(
                                    "maker_buy",
                                    (sell_bid / buy_bid - 1.0) * 10_000.0,
                                    bm + buy_taker + 2.0 * sell_taker,
                                );
                            }
                            // 3) maker_sell
                            if let Some(sm) = sell_maker {
                                try_mode(
                                    "maker_sell",
                                    (sell_ask / buy_ask - 1.0) * 10_000.0,
                                    2.0 * buy_taker + sm + sell_taker,
                                );
                            }
                        }

                        let Some(cand) = best else {
                            continue;
                        };

                        let tick_a = *tick_cache.entry(a).or_insert_with(|| {
                            let mid = aq.bid + (aq.ask - aq.bid) / 2.0;
                            leg_passes_tick_cap(
                                &ai.tick_str,
                                ai.tick_f,
                                ai.price_grid_kind.as_deref(),
                                mid,
                                max_tick_bps,
                            )
                        });
                        let tick_b = *tick_cache.entry(b).or_insert_with(|| {
                            let mid = bq.bid + (bq.ask - bq.bid) / 2.0;
                            leg_passes_tick_cap(
                                &bi.tick_str,
                                bi.tick_f,
                                bi.price_grid_kind.as_deref(),
                                mid,
                                max_tick_bps,
                            )
                        });
                        if !(tick_a && tick_b) {
                            continue;
                        }

                        let (Some(va), Some(vb)) = (ai.volume_usd, bi.volume_usd) else {
                            continue;
                        };
                        if va.min(vb) < min_vol {
                            continue;
                        }

                        let Some(mad) = state.mad_bps else {
                            continue;
                        };
                        if !state.ready
                            || state.blocked
                            || !(baseline_bps.abs() <= max_bl)
                            || !(0.0 <= mad && mad <= max_mad)
                        {
                            continue;
                        }
                        out.push(cand);
                    }
                }
            }
        }
        out
    }

    pub fn scan(
        &mut self,
        quotes_in_order: &[(String, TickerQuote)],
        now_wall: f64,
        now_mono: f64,
    ) -> ScanOutcome {
        if !self.can_scan() {
            return ScanOutcome {
                plan_gen: self.hot.plan_gen,
                open_gate_gen: self.hot.open_gate_gen,
                control_revision: self.hot.control_revision,
                storm_active: now_mono < self.storm_until,
                storm_until: self.storm_until.is_finite().then_some(self.storm_until),
                ..Default::default()
            };
        }

        let mut factor = if now_mono < self.storm_until {
            STORM_MULTIPLIER
        } else {
            1.0
        };
        let candidates = self.collect_candidates(quotes_in_order, factor);
        let hits = candidates
            .iter()
            .filter(|c| c.passes(self.hot.min_excess_bps, self.hot.min_target_net_bps, factor))
            .count();

        self.scan_rounds += 1;
        self.matched_directions_total += hits as u64;
        if hits > STORM_DIRECTIONS && now_mono >= self.storm_until {
            self.storm_until = now_mono + STORM_DURATION_S;
            self.storm_activations += 1;
        }
        if now_mono < self.storm_until {
            factor = STORM_MULTIPLIER;
        }

        self.cooldown_until.retain(|_, until| *until > now_mono);
        self.reject_streaks
            .retain(|_, (_, recovery_at)| *recovery_at > now_mono);

        let mut best_by_base: HashMap<String, Candidate> = HashMap::new();
        let mut prewarm_seen: HashSet<String> = HashSet::new();
        let mut prewarm_keys: Vec<String> = Vec::new();

        for c in candidates {
            if self.hot.prewarm_enabled
                && c.passes(
                    self.hot.min_excess_bps,
                    self.hot.min_target_net_bps,
                    factor * 0.5,
                )
            {
                if prewarm_seen.insert(c.buy_key.clone()) {
                    prewarm_keys.push(c.buy_key.clone());
                }
                if prewarm_seen.insert(c.sell_key.clone()) {
                    prewarm_keys.push(c.sell_key.clone());
                }
            }
            let cd = self
                .cooldown_until
                .get(&(c.buy_key.clone(), c.sell_key.clone()))
                .copied()
                .unwrap_or(f64::NEG_INFINITY);
            if !c.passes(self.hot.min_excess_bps, self.hot.min_target_net_bps, factor)
                || cd > now_mono
                || now_mono - c.buy.recv_mono.min(c.sell.recv_mono) > HINT_TTL_S
            {
                continue;
            }
            let replace_best = match best_by_base.get(&c.base) {
                None => true,
                Some(prev) => c.net > prev.net,
            };
            if replace_best {
                best_by_base.insert(c.base.clone(), c);
            }
        }

        // 令牌桶补充（严格对齐 sentinel.py:_emit）
        let rate = self.hot.trigger_rpm / 60.0;
        if self.token_at.is_none() || now_mono > self.token_at.unwrap() {
            if let Some(prev_at) = self.token_at {
                self.tokens = (ROUND_CAP as f64).min(self.tokens + (now_mono - prev_at) * rate);
            }
            self.token_at = Some(now_mono);
        }

        let mut ranked: Vec<Candidate> = best_by_base.into_values().collect();
        ranked.sort_by(|a, b| {
            b.net
                .total_cmp(&a.net)
                .then_with(|| a.buy_key.cmp(&b.buy_key))
                .then_with(|| a.sell_key.cmp(&b.sell_key))
        });

        let mut emitted = Vec::new();
        for c in ranked {
            if self.tokens < 1.0 || emitted.len() == ROUND_CAP {
                break;
            }
            let hint_id = self.next_hint_id;
            self.next_hint_id += 1;
            let hint = SentinelHintWire {
                buy_key: c.buy_key.clone(),
                sell_key: c.sell_key.clone(),
                base: c.base,
                side_mode: c.side_mode.to_string(),
                buy_bid: c.buy.bid,
                buy_ask: c.buy.ask,
                sell_bid: c.sell.bid,
                sell_ask: c.sell.ask,
                score_bps: c.net,
                est_net_bps: c.net,
                exch_ts: now_wall.min(c.buy.exch_ts).min(c.sell.exch_ts),
                recv_mono: c.buy.recv_mono.min(c.sell.recv_mono),
                plan_gen: self.hot.plan_gen,
                hint_id,
            };
            self.tokens -= 1.0;
            self.cooldown_until
                .insert((c.buy_key, c.sell_key), now_mono + DIRECTION_COOLDOWN_S);
            self.hints_emitted_total += 1;
            emitted.push(hint);
        }

        ScanOutcome {
            plan_gen: self.hot.plan_gen,
            open_gate_gen: self.hot.open_gate_gen,
            control_revision: self.hot.control_revision,
            matched_directions: hits as u64,
            storm_active: now_mono < self.storm_until,
            storm_until: self.storm_until.is_finite().then_some(self.storm_until),
            hints: emitted,
            prewarm_keys,
        }
    }
}

/// 同源字节 Tee 轮次收集器：按 `round_id` 累积原始字节并在 `TEE_FLAG_ROUND_END` 触发扫描。
#[derive(Default)]
pub struct TeeRoundBuffer {
    active_round_id: Option<u32>,
    quotes: Vec<(String, TickerQuote)>,
    parse_errors: u64,
}

impl TeeRoundBuffer {
    pub fn reset(&mut self) {
        self.active_round_id = None;
        self.quotes.clear();
        self.parse_errors = 0;
    }

    /// 喂入一条 `SHADOW_TICKER_TEE(0x25)` 帧；遇到 `TEE_FLAG_ROUND_END` 时返回本轮对账结果。
    pub fn ingest_tee_frame(
        &mut self,
        engine: &mut SentinelEngine,
        hdr: TeeHeader,
        raw_bytes: &[u8],
    ) -> Option<SentinelTeeResultMsg> {
        if (hdr.tee_flags & TEE_FLAG_RESET_ROUND) != 0
            || self.active_round_id.map(|id| id != hdr.round_id).unwrap_or(true)
        {
            self.active_round_id = Some(hdr.round_id);
            self.quotes.clear();
            self.parse_errors = 0;
        }

        if hdr.venue_id != VENUE_ROUND_COMMIT && (hdr.tee_flags & TEE_FLAG_UNAVAILABLE) == 0 {
            if let Some(ex) = md_proto::venue_id_to_name(hdr.venue_id) {
                let by_venue = engine.raw_symbol_map_by_venue();
                if let Some(sym_to_key) = by_venue.get(ex) {
                    let allowed: HashSet<String> = sym_to_key.keys().cloned().collect();
                    let recv_wall = md_proto::clock::ns_to_secs(hdr.recv_wall_ns);
                    let recv_mono = md_proto::clock::ns_to_secs(hdr.recv_mono_ns);
                    match parse_sentinel_tickers(ex, raw_bytes, recv_wall, recv_mono, &allowed) {
                        Ok(parsed) => {
                            for (raw_sym, q) in parsed {
                                if let Some(key) = sym_to_key.get(&raw_sym) {
                                    self.quotes.push((key.clone(), q));
                                }
                            }
                        }
                        Err(_) => {
                            self.parse_errors += 1;
                        }
                    }
                }
            }
        }

        if (hdr.tee_flags & TEE_FLAG_ROUND_END) == 0 {
            return None;
        }

        let scan_wall = md_proto::clock::ns_to_secs(hdr.recv_wall_ns);
        let scan_mono = md_proto::clock::ns_to_secs(hdr.recv_mono_ns);
        let outcome = engine.scan(&self.quotes, scan_wall, scan_mono);
        let parse_errors = self.parse_errors;
        self.reset();

        Some(SentinelTeeResultMsg {
            round_id: hdr.round_id,
            plan_gen: outcome.plan_gen,
            control_revision: outcome.control_revision,
            scan_wall_ns: hdr.recv_wall_ns as i64,
            scan_mono_ns: hdr.recv_mono_ns,
            matched_directions: outcome.matched_directions,
            storm_active: outcome.storm_active,
            parse_errors,
            hints: outcome.hints,
            prewarm_keys: outcome.prewarm_keys,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn mk_inst(ex: &str, base: &str, tick: &str, mult: &str, quote: &str) -> SentinelInstrumentWire {
        let prefix = if mult == "1000" {
            format!("1000{base}")
        } else {
            base.to_string()
        };
        let raw = match ex {
            "gate" => format!("{prefix}_{quote}"),
            "okx" => format!("{prefix}-{quote}-SWAP"),
            _ => format!("{prefix}{quote}"),
        };
        SentinelInstrumentWire {
            key: format!("{ex}|future|{raw}"),
            exchange: ex.to_string(),
            market_type: "future".to_string(),
            raw_symbol: raw,
            base: base.to_string(),
            quote: quote.to_string(),
            tick: tick.to_string(),
            multiplier: mult.to_string(),
            price_grid_kind: None,
            volume_usd: Some(2_000_000.0),
        }
    }

    fn base_hot(plan_gen: u64) -> SentinelHotParamsMsg {
        let mut fees = BTreeMap::new();
        for ex in SUPPORTED_FIELDS_EXCHANGES {
            fees.insert(ex.to_string(), Some(0.0));
        }
        SentinelHotParamsMsg {
            plan_gen,
            control_revision: 1,
            fee_bps_by_exchange: fees,
            maker_fee_bps_by_exchange: BTreeMap::new(),
            maker_enabled: true,
            min_excess_bps: 10.0,
            min_target_net_bps: 5.0,
            min_quote_volume_usd: 1_000_000.0,
            max_baseline_bps: Some(50.0),
            max_baseline_mad_bps: Some(10.0),
            max_open_tick_bps: Some(15.0),
            convergence_fraction: 0.5,
            fx_drift_buffer_bps: 2.5,
            cooldown_keys: vec![],
            ws_covered_edges: vec![],
            excluded_exchanges: vec![],
            open_gate_allowed: true,
            open_gate_gen: 1,
            open_gate_ts: 1_800_000_000.0,
            paused: false,
            interval_s: 1.0,
            prewarm_enabled: true,
            trigger_rpm: 60.0,
            tee_mode: false,
            clear_plan: false,
        }
    }

    #[test]
    fn three_modes_and_negative_maker_rebate_clamp() {
        let mut eng = SentinelEngine::new();
        let buy = mk_inst("binance", "BTC", "0.01", "1", "USDT");
        let sell = mk_inst("bybit", "BTC", "0.01", "1", "USDT");
        let buy_key = buy.key.clone();
        let sell_key = sell.key.clone();
        eng.apply_catalog_chunk(SentinelCatalogMsg {
            sync_id: 1,
            plan_gen: 7,
            chunk_index: 0,
            is_final: true,
            reset: true,
            instruments: vec![buy, sell],
        });
        let mut bs = BTreeMap::new();
        bs.insert(
            "BTC|binance|bybit".to_string(),
            Some(SentinelBaselineEntryWire {
                ready: true,
                blocked: false,
                baseline_bps: Some(3.0),
                mad_bps: Some(1.0),
            }),
        );
        eng.apply_baseline_chunk(SentinelBaselineMsg {
            sync_id: 1,
            plan_gen: 7,
            chunk_index: 0,
            is_final: true,
            reset: true,
            states: bs,
        });
        let mut hot = base_hot(7);
        hot.fee_bps_by_exchange.insert("binance".into(), Some(2.0));
        hot.fee_bps_by_exchange.insert("bybit".into(), Some(2.0));
        // 负返佣 -1.5bp 必须夹紧至 0.0bp
        hot.maker_fee_bps_by_exchange.insert("binance".into(), Some(-1.5));
        hot.maker_fee_bps_by_exchange.insert("bybit".into(), Some(0.5));
        eng.apply_hotparams(hot);

        let quotes = vec![
            (
                buy_key.clone(),
                TickerQuote {
                    bid: 100.0,
                    ask: 100.1,
                    exch_ts: 1_800_000_000.0,
                    recv_mono: 100.0,
                    has_exch_ts: true,
                },
            ),
            (
                sell_key.clone(),
                TickerQuote {
                    bid: 100.3,
                    ask: 100.35,
                    exch_ts: 1_800_000_000.0,
                    recv_mono: 100.0,
                    has_exch_ts: true,
                },
            ),
        ];
        let out = eng.scan(&quotes, 1_800_000_000.0, 100.0);
        assert_eq!(out.hints.len(), 1);
        assert_eq!(out.hints[0].side_mode, "maker_buy");
        // gross = (100.3/100 - 1)*10000 = 30; baseline=3; rt = 0.0 + 2.0 + 4.0 = 6.0 -> net = 21.0
        assert!((out.hints[0].est_net_bps - 21.0).abs() < 1e-9);
    }

    #[test]
    fn storm_threshold_and_rejection_backoff_parity() {
        let mut eng = SentinelEngine::new();
        let mut insts = Vec::new();
        let mut bs = BTreeMap::new();
        let mut quotes = Vec::new();
        for i in 0..21 {
            let base = format!("COIN{i}");
            let b = mk_inst("binance", &base, "0.01", "1", "USDT");
            let s = mk_inst("bybit", &base, "0.01", "1", "USDT");
            bs.insert(
                format!("{base}|binance|bybit"),
                Some(SentinelBaselineEntryWire {
                    ready: true,
                    blocked: false,
                    baseline_bps: Some(0.0),
                    mad_bps: Some(1.0),
                }),
            );
            quotes.push((
                b.key.clone(),
                TickerQuote {
                    bid: 100.0,
                    ask: 100.1,
                    exch_ts: 1_800_000_000.0,
                    recv_mono: 100.0,
                    has_exch_ts: true,
                },
            ));
            quotes.push((
                s.key.clone(),
                TickerQuote {
                    bid: 100.2,
                    ask: 100.25,
                    exch_ts: 1_800_000_000.0,
                    recv_mono: 100.0,
                    has_exch_ts: true,
                },
            ));
            insts.push(b);
            insts.push(s);
        }
        eng.apply_catalog_chunk(SentinelCatalogMsg {
            sync_id: 1,
            plan_gen: 1,
            chunk_index: 0,
            is_final: true,
            reset: true,
            instruments: insts,
        });
        eng.apply_baseline_chunk(SentinelBaselineMsg {
            sync_id: 1,
            plan_gen: 1,
            chunk_index: 0,
            is_final: true,
            reset: true,
            states: bs,
        });
        let mut hot = base_hot(1);
        hot.min_excess_bps = 15.0;
        hot.min_target_net_bps = 7.5;
        eng.apply_hotparams(hot);

        // 21 方向命中触发风暴 -> 门槛即时抬升 1.5x (22.5bp) -> 20bp 全部被拦截
        let out = eng.scan(&quotes, 1_800_000_000.0, 100.0);
        assert!(out.storm_active);
        assert_eq!(out.hints.len(), 0);
        assert_eq!(eng.storm_activations, 1);
    }

    #[test]
    fn v2_none_entry_blocks_v1_fallback() {
        let mut eng = SentinelEngine::new();
        let buy = mk_inst("binance", "BTC", "0.01", "1", "USDT");
        let sell = mk_inst("bybit", "BTC", "0.01", "1", "USDT");
        let v2_k = pair_key_v2("BTC", "binance", "bybit", "BTCUSDT", "BTCUSDT", "USDT", "USDT").unwrap();
        let bk = buy.key.clone();
        let sk = sell.key.clone();
        eng.apply_catalog_chunk(SentinelCatalogMsg {
            sync_id: 1,
            plan_gen: 1,
            chunk_index: 0,
            is_final: true,
            reset: true,
            instruments: vec![buy, sell],
        });
        let mut bs = BTreeMap::new();
        bs.insert(v2_k, None);
        bs.insert(
            "BTC|binance|bybit".to_string(),
            Some(SentinelBaselineEntryWire {
                ready: true,
                blocked: false,
                baseline_bps: Some(0.0),
                mad_bps: Some(1.0),
            }),
        );
        eng.apply_baseline_chunk(SentinelBaselineMsg {
            sync_id: 1,
            plan_gen: 1,
            chunk_index: 0,
            is_final: true,
            reset: true,
            states: bs,
        });
        eng.apply_hotparams(base_hot(1));
        let quotes = vec![
            (
                bk,
                TickerQuote {
                    bid: 100.0,
                    ask: 100.1,
                    exch_ts: 1_800_000_000.0,
                    recv_mono: 100.0,
                    has_exch_ts: true,
                },
            ),
            (
                sk,
                TickerQuote {
                    bid: 100.5,
                    ask: 100.6,
                    exch_ts: 1_800_000_000.0,
                    recv_mono: 100.0,
                    has_exch_ts: true,
                },
            ),
        ];
        let out = eng.scan(&quotes, 1_800_000_000.0, 100.0);
        assert!(out.hints.is_empty());
    }

    #[test]
    fn exact_decimal_tick_boundary() {
        // tick=0.16, mid=100.05 -> tick_bps=15.992... <= 16.0, > 15.0
        assert!(!leg_passes_tick_cap("0.16", Some(0.16), None, 100.05, Some(15.0)));
        assert!(leg_passes_tick_cap("0.16", Some(0.16), None, 100.05, Some(16.0)));
        // 精确相等边界: 0.15 * 10000 / 100 == 15.0
        assert!(leg_passes_tick_cap("0.15", Some(0.15), None, 100.0, Some(15.0)));
        assert!(!leg_passes_tick_cap("0.1500000001", Some(0.1500000001), None, 100.0, Some(15.0)));
    }

    #[test]
    fn explicit_none_fee_rejects_venue_and_orphan_chunk_is_ignored() {
        let mut eng = SentinelEngine::new();
        let buy = mk_inst("binance", "BTC", "0.01", "1", "USDT");
        let sell = mk_inst("bybit", "BTC", "0.01", "1", "USDT");
        let bk = buy.key.clone();
        let sk = sell.key.clone();
        eng.apply_catalog_chunk(SentinelCatalogMsg {
            sync_id: 1,
            plan_gen: 1,
            chunk_index: 0,
            is_final: true,
            reset: true,
            instruments: vec![buy, sell],
        });
        let mut bs = BTreeMap::new();
        bs.insert(
            "BTC|binance|bybit".to_string(),
            Some(SentinelBaselineEntryWire {
                ready: true,
                blocked: false,
                baseline_bps: Some(0.0),
                mad_bps: Some(1.0),
            }),
        );
        eng.apply_baseline_chunk(SentinelBaselineMsg {
            sync_id: 1,
            plan_gen: 1,
            chunk_index: 0,
            is_final: true,
            reset: true,
            states: bs,
        });
        // 乱序/孤儿 !reset 分片绝不可覆盖已有基线表
        let mut orphan = BTreeMap::new();
        orphan.insert("BTC|binance|bybit".to_string(), None);
        eng.apply_baseline_chunk(SentinelBaselineMsg {
            sync_id: 99,
            plan_gen: 1,
            chunk_index: 1,
            is_final: true,
            reset: false,
            states: orphan,
        });
        assert!(eng.baseline_states.get("BTC|binance|bybit").and_then(|v| v.as_ref()).is_some());

        // 显式 None 费率必须 fail-closed 剔除 binance（绝不回退 6bp）
        let mut hot = base_hot(1);
        hot.fee_bps_by_exchange.insert("binance".into(), None);
        eng.apply_hotparams(hot);
        let quotes = vec![
            (
                bk,
                TickerQuote {
                    bid: 100.0,
                    ask: 100.1,
                    exch_ts: 1_800_000_000.0,
                    recv_mono: 100.0,
                    has_exch_ts: true,
                },
            ),
            (
                sk,
                TickerQuote {
                    bid: 105.0,
                    ask: 105.1,
                    exch_ts: 1_800_000_000.0,
                    recv_mono: 100.0,
                    has_exch_ts: true,
                },
            ),
        ];
        assert!(eng.scan(&quotes, 1_800_000_000.0, 100.0).hints.is_empty());
    }

    #[test]
    fn hotparams_preserves_python_control_revision_and_bumps_local_gate_epoch() {
        let mut eng = SentinelEngine::new();
        let mut h0 = base_hot(0);
        h0.control_revision = 0;
        h0.paused = true;
        h0.open_gate_allowed = false;
        eng.apply_hotparams(h0);
        assert_eq!(eng.hot.control_revision, 0);
        let ep0 = eng.local_gate_epoch;

        let mut h1 = base_hot(10);
        h1.control_revision = 1;
        h1.paused = true;
        h1.open_gate_allowed = false;
        eng.apply_hotparams(h1);
        assert_eq!(eng.hot.control_revision, 1);
        assert!(eng.local_gate_epoch > ep0);

        let mut h2 = base_hot(10);
        h2.control_revision = 2;
        h2.paused = false;
        h2.open_gate_allowed = true;
        eng.apply_hotparams(h2);
        assert_eq!(eng.hot.control_revision, 2);
        assert!(!eng.hot.paused);
        assert!(eng.can_scan());
    }
}
