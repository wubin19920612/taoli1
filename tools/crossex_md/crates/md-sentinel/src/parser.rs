//! 5 所全市场 Ticker 解析器：与 `tools/crossex_exec/sentinel.py:parse_sentinel_tickers` 严格 1:1 对齐。

use serde_json::Value;
use std::borrow::Cow;
use std::collections::{HashMap, HashSet};
use thiserror::Error;

pub const MAX_PAYLOAD_BYTES: usize = 1_000_000;

pub const CEX_VENUES: [&str; 5] = ["binance", "bybit", "okx", "gate", "bitget"];

pub fn batch_url(ex: &str) -> Option<&'static str> {
    match ex {
        "binance" => Some("https://fapi.binance.com/fapi/v1/ticker/bookTicker"),
        "bybit" => Some("https://api.bybit.com/v5/market/tickers?category=linear"),
        "okx" => Some("https://www.okx.com/api/v5/market/tickers?instType=SWAP"),
        "gate" => Some("https://api.gateio.ws/api/v4/futures/usdt/tickers"),
        "bitget" => Some("https://api.bitget.com/api/v3/market/tickers?category=USDT-FUTURES"),
        _ => None,
    }
}

#[derive(Debug, Clone, Copy, PartialEq)]
pub struct TickerQuote {
    pub bid: f64,
    pub ask: f64,
    pub exch_ts: f64,
    pub recv_mono: f64,
    pub has_exch_ts: bool,
}

#[derive(Debug, Error, PartialEq, Eq)]
pub enum ParseError {
    #[error("sentinel_ticker_payload_too_large")]
    PayloadTooLarge,
    #[error("unsupported_exchange")]
    UnsupportedExchange,
    #[error("invalid_json")]
    InvalidJson,
    #[error("rate_limited")]
    RateLimited,
    #[error("exchange_error")]
    ExchangeError,
    #[error("sentinel_ticker_category_invalid")]
    CategoryInvalid,
    #[error("sentinel_ticker_batch_required")]
    BatchRequired,
}

#[inline]
pub fn valid_bbo(bid: f64, ask: f64) -> bool {
    bid > 0.0 && bid < ask && ask.is_finite()
}

pub fn json_number(val: &Value) -> Option<f64> {
    match val {
        Value::Bool(_) | Value::Null | Value::Array(_) | Value::Object(_) => None,
        Value::Number(n) => {
            let f = n.as_f64()?;
            if f.is_finite() {
                Some(f)
            } else {
                None
            }
        }
        Value::String(s) => {
            let t = s.trim();
            if t.is_empty() {
                return None;
            }
            let f: f64 = t.parse().ok()?;
            if f.is_finite() {
                Some(f)
            } else {
                None
            }
        }
    }
}

/// 将 Python `json.dumps` 偶发产生的非 RFC 裸 `NaN`/`Infinity`/`-Infinity` 替换为 `null`，
/// 常规干净 JSON 零拷贝直接借用原字节片。
fn sanitize_nonstandard_json(raw: &[u8]) -> Cow<'_, [u8]> {
    // 快速路径：不含 'N' 或 'I' 绝不可能出现裸 NaN / Infinity。
    if !raw.contains(&b'N') && !raw.contains(&b'I') {
        return Cow::Borrowed(raw);
    }
    let mut out: Option<Vec<u8>> = None;
    let mut i = 0usize;
    let mut in_string = false;
    let mut escaped = false;
    let len = raw.len();

    while i < len {
        let b = raw[i];
        if in_string {
            if let Some(ref mut buf) = out {
                buf.push(b);
            }
            if escaped {
                escaped = false;
            } else if b == b'\\' {
                escaped = true;
            } else if b == b'"' {
                in_string = false;
            }
            i += 1;
            continue;
        }
        if b == b'"' {
            in_string = true;
            if let Some(ref mut buf) = out {
                buf.push(b);
            }
            i += 1;
            continue;
        }
        let matched = if raw[i..].starts_with(b"NaN") {
            Some(3usize)
        } else if raw[i..].starts_with(b"Infinity") {
            Some(8usize)
        } else if raw[i..].starts_with(b"-Infinity") {
            Some(9usize)
        } else {
            None
        };
        if let Some(mlen) = matched {
            let prev_ok = i == 0 || matches!(raw[i - 1], b':' | b',' | b'[' | b' ' | b'\t' | b'\n' | b'\r');
            let next_ok = i + mlen == len
                || matches!(raw[i + mlen], b',' | b']' | b'}' | b' ' | b'\t' | b'\n' | b'\r');
            if prev_ok && next_ok {
                let buf = out.get_or_insert_with(|| {
                    let mut v = Vec::with_capacity(len);
                    v.extend_from_slice(&raw[..i]);
                    v
                });
                buf.extend_from_slice(b"null");
                i += mlen;
                continue;
            }
        }
        if let Some(ref mut buf) = out {
            buf.push(b);
        }
        i += 1;
    }

    match out {
        Some(v) => Cow::Owned(v),
        None => Cow::Borrowed(raw),
    }
}

fn value_as_python_str(val: &Value) -> String {
    match val {
        Value::Null => "None".to_string(),
        Value::Bool(true) => "True".to_string(),
        Value::Bool(false) => "False".to_string(),
        Value::Number(n) => n.to_string(),
        Value::String(s) => s.clone(),
        other => other.to_string(),
    }
}

fn value_is_python_truthy(val: &Value) -> bool {
    match val {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::Number(n) => n.as_f64().map(|f| f != 0.0).unwrap_or(true),
        Value::String(s) => !s.is_empty(),
        Value::Array(a) => !a.is_empty(),
        Value::Object(o) => !o.is_empty(),
    }
}

/// 严格对齐 `tools/fill_sim/exchanges.py:check_response`。
pub fn check_response_object(ex: &str, obj: &serde_json::Map<String, Value>) -> Result<(), ParseError> {
    let code_key = if ex == "bybit" { "retCode" } else { "code" };
    let code = obj
        .get(code_key)
        .map(value_as_python_str)
        .unwrap_or_else(|| "0".to_string());
    if matches!(
        code.as_str(),
        "429"
            | "418"
            | "10006"
            | "10429"
            | "50011"
            | "50040"
            | "50061"
            | "-1003"
            | "-1015"
            | "429000"
    ) {
        return Err(ParseError::RateLimited);
    }
    let label_val = obj.get("label");
    let label_truthy = label_val.map(value_is_python_truthy).unwrap_or(false);
    if !matches!(code.as_str(), "0" | "00000" | "200") || label_truthy {
        if let Some(lv) = label_val {
            let label_str = value_as_python_str(lv);
            if label_str.contains("LIMIT") || label_str == "TOO_MANY_REQUESTS" {
                return Err(ParseError::RateLimited);
            }
        }
        return Err(ParseError::ExchangeError);
    }
    Ok(())
}

/// 解析单个交易所全市场 ticker 响应，保留行序并剔除重复合约（与 Python 完全一致）。
pub fn parse_sentinel_tickers(
    ex: &str,
    raw_bytes: &[u8],
    recv_wall: f64,
    recv_mono: f64,
    allowed_raw_symbols: &HashSet<String>,
) -> Result<Vec<(String, TickerQuote)>, ParseError> {
    if raw_bytes.len() > MAX_PAYLOAD_BYTES {
        return Err(ParseError::PayloadTooLarge);
    }
    let (symbol_field, bid_field, ask_field, ts_field): (&str, &str, &str, Option<&str>) = match ex {
        "binance" => ("symbol", "bidPrice", "askPrice", Some("time")),
        "bybit" => ("symbol", "bid1Price", "ask1Price", None),
        "okx" => ("instId", "bidPx", "askPx", Some("ts")),
        "gate" => ("contract", "highest_bid", "lowest_ask", None),
        "bitget" => ("symbol", "bid1Price", "ask1Price", Some("ts")),
        _ => return Err(ParseError::UnsupportedExchange),
    };

    let clean = sanitize_nonstandard_json(raw_bytes);
    let root: Value = serde_json::from_slice(&clean).map_err(|_| ParseError::InvalidJson)?;

    let mut batch_ts: Option<f64> = None;
    let rows_val: Option<&Vec<Value>> = match &root {
        Value::Object(obj) => {
            check_response_object(ex, obj)?;
            if ex == "bybit" {
                batch_ts = obj.get("time").and_then(json_number);
                let result = obj
                    .get("result")
                    .and_then(|v| v.as_object())
                    .ok_or(ParseError::CategoryInvalid)?;
                let cat = result
                    .get("category")
                    .and_then(|v| v.as_str())
                    .unwrap_or("linear");
                // 对齐 Python: result.get('category', 'linear') != 'linear'（若存在但非字符串亦判非法）
                if let Some(cat_v) = result.get("category") {
                    if cat_v.as_str() != Some("linear") {
                        return Err(ParseError::CategoryInvalid);
                    }
                } else if cat != "linear" {
                    return Err(ParseError::CategoryInvalid);
                }
                result.get("list").and_then(|v| v.as_array())
            } else if ex == "okx" || ex == "bitget" {
                obj.get("data").and_then(|v| v.as_array())
            } else {
                None
            }
        }
        Value::Array(arr) => Some(arr),
        _ => None,
    };

    let rows = rows_val.ok_or(ParseError::BatchRequired)?;
    let has_exch_ts = ex != "gate";

    let mut seen: HashSet<String> = HashSet::new();
    let mut order: Vec<String> = Vec::new();
    let mut quotes: HashMap<String, TickerQuote> = HashMap::new();

    for item in rows {
        let Some(row) = item.as_object() else {
            continue;
        };
        let Some(sym_val) = row.get(symbol_field) else {
            continue;
        };
        let Some(symbol) = sym_val.as_str() else {
            continue;
        };
        if !allowed_raw_symbols.contains(symbol) {
            continue;
        }
        if ex == "okx" {
            if let Some(it) = row.get("instType") {
                if it.as_str() != Some("SWAP") {
                    continue;
                }
            }
        }
        if ex == "bitget" {
            if let Some(cat) = row.get("category") {
                if cat.as_str() != Some("USDT-FUTURES") {
                    continue;
                }
            }
        }
        if seen.contains(symbol) {
            quotes.remove(symbol);
            continue;
        }
        seen.insert(symbol.to_string());

        let bid_val = row
            .get(bid_field)
            .or_else(|| if ex == "bitget" { row.get("bidPr") } else { None });
        let ask_val = row
            .get(ask_field)
            .or_else(|| if ex == "bitget" { row.get("askPr") } else { None });
        let bid = bid_val.and_then(json_number);
        let ask = ask_val.and_then(json_number);
        let (Some(bid), Some(ask)) = (bid, ask) else {
            continue;
        };
        if !valid_bbo(bid, ask) {
            continue;
        }

        let exch_ts = if has_exch_ts {
            let ts = if ex == "bybit" {
                batch_ts
            } else {
                ts_field.and_then(|f| row.get(f)).and_then(json_number)
            };
            match ts {
                Some(t) if t > 0.0 && t.is_finite() => t / 1000.0,
                _ => continue,
            }
        } else {
            recv_wall
        };

        order.push(symbol.to_string());
        quotes.insert(
            symbol.to_string(),
            TickerQuote {
                bid,
                ask,
                exch_ts,
                recv_mono,
                has_exch_ts,
            },
        );
    }

    let mut out = Vec::with_capacity(quotes.len());
    for sym in order {
        if let Some(q) = quotes.remove(&sym) {
            out.push((sym, q));
        }
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_all_five_exchanges_and_rejects_bad_rows() {
        let wall = 1_800_000_000.0;
        let mono = 100.0;
        let allowed: HashSet<String> = ["GOOD", "ZERO", "NEG", "LOCKED", "CROSSED", "NAN", "INF"]
            .into_iter()
            .map(String::from)
            .collect();

        let bn = br#"[
            {"symbol":"GOOD","bidPrice":"100","askPrice":"101","time":1800000000000},
            {"symbol":"ZERO","bidPrice":"0","askPrice":"101","time":1800000000000},
            {"symbol":"NEG","bidPrice":"-1","askPrice":"101","time":1800000000000},
            {"symbol":"LOCKED","bidPrice":"101","askPrice":"101","time":1800000000000},
            {"symbol":"CROSSED","bidPrice":"102","askPrice":"101","time":1800000000000},
            {"symbol":"NAN","bidPrice":NaN,"askPrice":"101","time":1800000000000},
            {"symbol":"INF","bidPrice":"100","askPrice":"Infinity","time":1800000000000},
            {"symbol":"IGNORED","bidPrice":"100","askPrice":"101","time":1800000000000},
            null, 7
        ]"#;
        let got = parse_sentinel_tickers("binance", bn, wall + 0.2, mono, &allowed).unwrap();
        assert_eq!(got.len(), 1);
        assert_eq!(got[0].0, "GOOD");
        assert_eq!(got[0].1.exch_ts, wall);
        assert!(got[0].1.has_exch_ts);

        let bg = br#"{"code":"00000","data":[{"symbol":"GOOD","category":"USDT-FUTURES","bidPr":"100","askPr":"101","ts":"1800000000000"}]}"#;
        let got_bg = parse_sentinel_tickers("bitget", bg, wall, mono, &allowed).unwrap();
        assert_eq!(got_bg.len(), 1);
        assert_eq!(got_bg[0].1.bid, 100.0);

        let rl = br#"{"retCode":10006}"#;
        assert_eq!(
            parse_sentinel_tickers("bybit", rl, wall, mono, &allowed),
            Err(ParseError::RateLimited)
        );
    }

    #[test]
    fn duplicate_symbol_is_removed_even_when_second_invalid() {
        let allowed: HashSet<String> = ["DUP", "NO_TS"].into_iter().map(String::from).collect();
        let raw = br#"[
            {"symbol":"DUP","bidPrice":"100","askPrice":"101","time":1800000000000},
            {"symbol":"DUP","bidPrice":"0","askPrice":"101","time":1800000000000},
            {"symbol":"NO_TS","bidPrice":"100","askPrice":"101"}
        ]"#;
        let got = parse_sentinel_tickers("binance", raw, 1_800_000_000.0, 100.0, &allowed).unwrap();
        assert!(got.is_empty());
    }
}
