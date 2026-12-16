//! 精确十进制排序键（`i128` 快路径 + 任意精度回退，杜绝 18 位溢出毒丸）与原始字面量提取。
//!
//! 跨进程推送顶 5 档严格逐字转发原始十进制字节，不做浮点或缩放转换；
//! `okx/gate` 的 `contract_size` 乘算留给 Python `MdBooks` 在 `Decimal` 上下文内完成。

use bytes::Bytes;
use serde_json::value::RawValue;
use std::borrow::Cow;
use std::cmp::Ordering;
use thiserror::Error;

/// 快路径定点缩放：数值 * 10^18（支持 1e-18 到 ~1.7e20 零堆分配 O(1) 比较）。
const FAST_SCALE_DECIMALS: i64 = 18;
const MAX_EXPONENT_ABS: i64 = 10_000;
const MAX_MANTISSA_DIGITS: usize = 256;

#[derive(Debug, Error, PartialEq, Eq)]
pub enum DecError {
    #[error("invalid_level_type")]
    InvalidType,
    #[error("invalid_number")]
    InvalidNumber,
    #[error("nonfinite_number")]
    NonFinite,
    #[error("invalid_level")]
    InvalidLevel,
}

/// 规范化的任意精度正十进制数（大端有效数字，无前后导零，数值 = digits * 10^exp）。
#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub struct ExactPosDec {
    /// 大端有效数字（0..=9），`digits[0] != 0` 且 `digits[last] != 0`。
    digits: Vec<u8>,
    /// 10 的指数（对应最低位数字）。
    exp: i64,
}

impl ExactPosDec {
    #[inline]
    fn adjusted(&self) -> i64 {
        self.exp + (self.digits.len() as i64) - 1
    }

    fn from_scaled_i128(mut scaled: i128) -> Self {
        debug_assert!(scaled > 0);
        let mut exp = -FAST_SCALE_DECIMALS;
        while scaled % 10 == 0 {
            scaled /= 10;
            exp += 1;
        }
        let mut rev = Vec::with_capacity(39);
        while scaled > 0 {
            rev.push((scaled % 10) as u8);
            scaled /= 10;
        }
        rev.reverse();
        Self { digits: rev, exp }
    }

    fn cmp_exact(&self, other: &Self) -> Ordering {
        let a_adj = self.adjusted();
        let b_adj = other.adjusted();
        if a_adj != b_adj {
            return a_adj.cmp(&b_adj);
        }
        let n = self.digits.len().max(other.digits.len());
        for i in 0..n {
            let ad = self.digits.get(i).copied().unwrap_or(0);
            let bd = other.digits.get(i).copied().unwrap_or(0);
            if ad != bd {
                return ad.cmp(&bd);
            }
        }
        Ordering::Equal
    }
}

impl Ord for ExactPosDec {
    fn cmp(&self, other: &Self) -> Ordering {
        self.cmp_exact(other)
    }
}

impl PartialOrd for ExactPosDec {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

/// 规范化正十进制键：所有可放入 `i128 * 10^-18` 的值一律归入 `Fast`，其余归入 `Exact`，
/// 二者严格互斥，从而保证 `Eq`/`Hash`/`Ord` 在全定义域完全一致且无溢出毒丸。
#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub enum PriceKey {
    Fast(i128),
    Exact(ExactPosDec),
}

impl PriceKey {
    pub fn parse(raw: &[u8]) -> Result<Self, DecError> {
        match parse_nonneg_decimal(raw)? {
            NonNegDec::Zero => Err(DecError::InvalidLevel),
            NonNegDec::Pos(pk) => Ok(pk),
        }
    }

    fn from_canonical_pos(digits: &[u8], exp: i64) -> Self {
        if let Some(scaled) = try_to_scaled_i128(digits, exp) {
            Self::Fast(scaled)
        } else {
            Self::Exact(ExactPosDec {
                digits: digits.to_vec(),
                exp,
            })
        }
    }
}

impl Ord for PriceKey {
    #[inline]
    fn cmp(&self, other: &Self) -> Ordering {
        match (self, other) {
            (PriceKey::Fast(a), PriceKey::Fast(b)) => a.cmp(b),
            (PriceKey::Exact(a), PriceKey::Exact(b)) => a.cmp(b),
            (PriceKey::Fast(a), PriceKey::Exact(b)) => ExactPosDec::from_scaled_i128(*a).cmp(b),
            (PriceKey::Exact(a), PriceKey::Fast(b)) => a.cmp(&ExactPosDec::from_scaled_i128(*b)),
        }
    }
}

impl PartialOrd for PriceKey {
    #[inline]
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

/// 规范化非负数量（用于判定删档 `is_zero()` 及精确相等性对比）。
#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub enum QtyVal {
    Zero,
    Pos(PriceKey),
}

impl QtyVal {
    pub fn parse(raw: &[u8]) -> Result<Self, DecError> {
        match parse_nonneg_decimal(raw)? {
            NonNegDec::Zero => Ok(QtyVal::Zero),
            NonNegDec::Pos(pk) => Ok(QtyVal::Pos(pk)),
        }
    }

    #[inline]
    pub fn is_zero(&self) -> bool {
        matches!(self, QtyVal::Zero)
    }
}

enum NonNegDec {
    Zero,
    Pos(PriceKey),
}

fn try_to_scaled_i128(digits: &[u8], exp: i64) -> Option<i128> {
    let shift = exp.checked_add(FAST_SCALE_DECIMALS)?;
    if shift < 0 {
        return None;
    }
    let shift_u = usize::try_from(shift).ok()?;
    if digits.len() + shift_u > 39 {
        return None;
    }
    let mut acc: i128 = 0;
    for &d in digits {
        acc = acc.checked_mul(10)?.checked_add(d as i128)?;
    }
    for _ in 0..shift_u {
        acc = acc.checked_mul(10)?;
    }
    if acc > 0 {
        Some(acc)
    } else {
        None
    }
}

fn parse_nonneg_decimal(raw: &[u8]) -> Result<NonNegDec, DecError> {
    let s = trim_ascii(raw);
    if s.is_empty() {
        return Err(DecError::InvalidNumber);
    }
    // 识别显式 NaN / Inf（大小写不敏感）
    let (neg, body) = match s[0] {
        b'-' => (true, &s[1..]),
        b'+' => (false, &s[1..]),
        _ => (false, s),
    };
    if body.is_empty() {
        return Err(DecError::InvalidNumber);
    }
    if is_nonfinite_token(body) {
        return Err(DecError::NonFinite);
    }

    // 拆分尾数与科学计数法指数
    let (mantissa, exp_part) = match body.iter().position(|&b| b == b'e' || b == b'E') {
        Some(pos) => (&body[..pos], Some(&body[pos + 1..])),
        None => (body, None),
    };
    if mantissa.is_empty() {
        return Err(DecError::InvalidNumber);
    }

    let mut exp: i64 = match exp_part {
        Some(ep) => parse_exp(ep)?,
        None => 0,
    };

    let mut seen_dot = false;
    let mut frac_digits: i64 = 0;
    let mut digits = [0u8; MAX_MANTISSA_DIGITS];
    let mut digits_len: usize = 0;
    let mut pending_zeros: usize = 0;
    let mut has_any_digit = false;

    for &b in mantissa {
        if b == b'.' {
            if seen_dot {
                return Err(DecError::InvalidNumber);
            }
            seen_dot = true;
        } else if b.is_ascii_digit() {
            has_any_digit = true;
            if seen_dot {
                frac_digits += 1;
            }
            if b == b'0' {
                if digits_len > 0 {
                    pending_zeros = pending_zeros.saturating_add(1);
                }
            } else {
                if digits_len + pending_zeros + 1 > MAX_MANTISSA_DIGITS {
                    return Err(DecError::InvalidNumber);
                }
                if pending_zeros > 0 {
                    digits[digits_len..digits_len + pending_zeros].fill(0);
                    digits_len += pending_zeros;
                    pending_zeros = 0;
                }
                digits[digits_len] = b - b'0';
                digits_len += 1;
            }
        } else {
            return Err(DecError::InvalidNumber);
        }
    }

    if !has_any_digit {
        return Err(DecError::InvalidNumber);
    }
    if digits_len == 0 {
        // 含 "-0", "-0.0", "0E+999" 均等价于 0（与 Python Decimal("-0") == 0 严格一致）
        return Ok(NonNegDec::Zero);
    }
    if neg {
        return Err(DecError::InvalidLevel);
    }

    // 末尾连续零已保存在 pending_zeros 中，等价于指数 + pending_zeros - frac_digits
    exp = exp
        .checked_sub(frac_digits)
        .and_then(|v| v.checked_add(pending_zeros as i64))
        .ok_or(DecError::InvalidNumber)?;
    if exp.abs() > MAX_EXPONENT_ABS {
        return Err(DecError::InvalidNumber);
    }
    Ok(NonNegDec::Pos(PriceKey::from_canonical_pos(
        &digits[..digits_len],
        exp,
    )))
}

fn parse_exp(ep: &[u8]) -> Result<i64, DecError> {
    if ep.is_empty() {
        return Err(DecError::InvalidNumber);
    }
    let (neg, rest) = match ep[0] {
        b'-' => (true, &ep[1..]),
        b'+' => (false, &ep[1..]),
        _ => (false, ep),
    };
    if rest.is_empty() || !rest.iter().all(|b| b.is_ascii_digit()) {
        return Err(DecError::InvalidNumber);
    }
    let mut val: i64 = 0;
    for &b in rest {
        val = val
            .saturating_mul(10)
            .saturating_add((b - b'0') as i64);
        if val > MAX_EXPONENT_ABS * 2 {
            // 仅零值尾数时可忽略超大指数；非零值在外层会触发范围拦截
            break;
        }
    }
    Ok(if neg { -val } else { val })
}

#[inline]
fn is_nonfinite_token(body: &[u8]) -> bool {
    if body.first().is_some_and(|b| b.is_ascii_digit() || *b == b'.') {
        return false;
    }
    body.eq_ignore_ascii_case(b"nan")
        || body.eq_ignore_ascii_case(b"snan")
        || body.eq_ignore_ascii_case(b"inf")
        || body.eq_ignore_ascii_case(b"infinity")
}

#[inline]
fn trim_ascii(mut bytes: &[u8]) -> &[u8] {
    while let Some(&first) = bytes.first() {
        if first.is_ascii_whitespace() {
            bytes = &bytes[1..];
        } else {
            break;
        }
    }
    while let Some(&last) = bytes.last() {
        if last.is_ascii_whitespace() {
            bytes = &bytes[..bytes.len() - 1];
        } else {
            break;
        }
    }
    bytes
}

/// 从 JSON 原始值中零浮点转换且优先零拷贝借用地提取十进制字面量字节：
/// - JSON 字符串（如 `"100.2500"`）：无转义直接借用切片，含转义时解转义
/// - JSON 数字（如 `100.25` / `12`）：直取原始字节切片
/// - 拒绝 `bool`/`null`/`array`/`object`
pub fn extract_raw_decimal_cow<'a>(raw: &'a RawValue) -> Result<Cow<'a, [u8]>, DecError> {
    let s = raw.get().trim();
    let bytes = s.as_bytes();
    if bytes.is_empty() {
        return Err(DecError::InvalidType);
    }
    if bytes[0] == b'"' {
        if bytes.len() < 2 || *bytes.last().unwrap() != b'"' {
            return Err(DecError::InvalidType);
        }
        let inner = &bytes[1..bytes.len() - 1];
        if !inner.contains(&b'\\') {
            Ok(Cow::Borrowed(inner))
        } else {
            let unescaped: String =
                serde_json::from_str(s).map_err(|_| DecError::InvalidNumber)?;
            Ok(Cow::Owned(unescaped.into_bytes()))
        }
    } else if bytes[0] == b'-' || bytes[0].is_ascii_digit() {
        Ok(Cow::Borrowed(bytes))
    } else {
        Err(DecError::InvalidType)
    }
}

/// 从 JSON 原始值中零浮点转换地提取十进制字面量字节（拥有态 `Bytes`）。
pub fn extract_raw_decimal(raw: &RawValue) -> Result<Bytes, DecError> {
    match extract_raw_decimal_cow(raw)? {
        Cow::Borrowed(slice) => Ok(Bytes::copy_from_slice(slice)),
        Cow::Owned(vec) => Ok(Bytes::from(vec)),
    }
}

/// 严格解析非负整数（对应 `ws_books.py:_integer`，拒绝 bool/负值/小数/空串）。
pub fn parse_nonneg_u64_raw(raw: &RawValue) -> Result<u64, DecError> {
    let s = raw.get().trim();
    let bytes = s.as_bytes();
    if bytes.is_empty() {
        return Err(DecError::InvalidType);
    }
    if bytes[0] == b'"' {
        if bytes.len() < 2 || *bytes.last().unwrap() != b'"' {
            return Err(DecError::InvalidNumber);
        }
        let inner = &s[1..s.len() - 1];
        let cow: Cow<'_, str> = if !inner.as_bytes().contains(&b'\\') {
            Cow::Borrowed(inner)
        } else {
            Cow::Owned(serde_json::from_str::<String>(s).map_err(|_| DecError::InvalidNumber)?)
        };
        let t = cow.trim();
        let t = t.strip_prefix('+').unwrap_or(t);
        if t.is_empty() || !t.bytes().all(|b| b.is_ascii_digit()) {
            return Err(DecError::InvalidNumber);
        }
        t.parse::<u64>().map_err(|_| DecError::InvalidNumber)
    } else if bytes[0].is_ascii_digit() {
        if !bytes.iter().all(|b| b.is_ascii_digit()) {
            return Err(DecError::InvalidNumber);
        }
        s.parse::<u64>().map_err(|_| DecError::InvalidNumber)
    } else {
        Err(DecError::InvalidType)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn fast_and_exact_ordering_and_equality() {
        let p1 = PriceKey::parse(b"100.0").unwrap();
        let p2 = PriceKey::parse(b"100.000").unwrap();
        let p3 = PriceKey::parse(b"1E+2").unwrap();
        assert_eq!(p1, p2);
        assert_eq!(p2, p3);
        assert!(matches!(p1, PriceKey::Fast(_)));

        // 超出 i128 10^-18 精度的极小价与超大价走 Exact，绝不溢出且排序严格正确
        let tiny = PriceKey::parse(b"1E-30").unwrap();
        let small = PriceKey::parse(b"0.000000000000000001").unwrap();
        let huge = PriceKey::parse(b"100000000000000000000000000").unwrap();
        assert!(matches!(tiny, PriceKey::Exact(_)));
        assert!(matches!(small, PriceKey::Fast(1)));
        assert!(matches!(huge, PriceKey::Exact(_)));
        assert!(tiny < small);
        assert!(small < p1);
        assert!(p1 < huge);
        assert!(tiny < huge);
    }

    #[test]
    fn negative_zero_and_invalid_inputs() {
        assert_eq!(QtyVal::parse(b"0").unwrap(), QtyVal::Zero);
        assert_eq!(QtyVal::parse(b"-0").unwrap(), QtyVal::Zero);
        assert_eq!(QtyVal::parse(b"-0.000").unwrap(), QtyVal::Zero);
        assert_eq!(QtyVal::parse(b"-0E+999").unwrap(), QtyVal::Zero);
        assert!(PriceKey::parse(b"0").is_err());
        assert!(PriceKey::parse(b"-0").is_err());
        assert!(PriceKey::parse(b"-1").is_err());
        assert!(QtyVal::parse(b"-0.001").is_err());
        assert!(PriceKey::parse(b"NaN").is_err());
        assert!(PriceKey::parse(b"sNaN").is_err());
        assert!(PriceKey::parse(b"Inf").is_err());
        assert!(PriceKey::parse(b"-Infinity").is_err());
        assert!(PriceKey::parse(b"invalid").is_err());
    }

    #[test]
    fn extract_raw_decimal_rejects_bool_null_and_preserves_trailing_zeros() {
        let s: Box<RawValue> = serde_json::from_str("\"12.500\"").unwrap();
        assert_eq!(extract_raw_decimal(&s).unwrap(), Bytes::from_static(b"12.500"));
        let n: Box<RawValue> = serde_json::from_str("0.0010").unwrap();
        assert_eq!(extract_raw_decimal(&n).unwrap(), Bytes::from_static(b"0.0010"));
        for bad in ["true", "false", "null", "[]", "{}"] {
            let v: Box<RawValue> = serde_json::from_str(bad).unwrap();
            assert!(extract_raw_decimal(&v).is_err(), "expected err for {bad}");
        }
    }

    #[test]
    fn extract_raw_decimal_cow_borrows_unescaped_and_owns_escaped() {
        let s: Box<RawValue> = serde_json::from_str("\"12.500\"").unwrap();
        assert!(matches!(
            extract_raw_decimal_cow(&s).unwrap(),
            Cow::Borrowed(b"12.500")
        ));
        let n: Box<RawValue> = serde_json::from_str("0.0010").unwrap();
        assert!(matches!(
            extract_raw_decimal_cow(&n).unwrap(),
            Cow::Borrowed(b"0.0010")
        ));
        let esc: Box<RawValue> = serde_json::from_str(r#""12\u002e500""#).unwrap();
        match extract_raw_decimal_cow(&esc).unwrap() {
            Cow::Owned(v) => assert_eq!(v, b"12.500"),
            Cow::Borrowed(_) => panic!("escaped string must decode into Cow::Owned"),
        }
        let u_esc: Box<RawValue> = serde_json::from_str(r#""179657\u0030000""#).unwrap();
        assert_eq!(parse_nonneg_u64_raw(&u_esc).unwrap(), 1_796_570_000);
    }
}
