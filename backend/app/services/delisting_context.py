"""交易所下架公告轻索引：为半自动信号推送、一屏研判与大价差告警提供前置「下架币提醒」。

设计约束：
1. 仅基于 `exchange_announcements` 中 `kind='delisting'` 的有效现货/合约下架公告；
2. 过滤「暂缓/取消下架」、非 USD 交叉现货对（如 CELO/TRY、OPEN/BNB）、纯杠杆/抵押/借贷移除及杠杆代币（如 PNUT3L）误报；
3. 按 (base_symbol, exchange, market_scope) 合并同源镜像与官网公告，优先保留含精确 `event_time`（含逐币 `event_schedule`）与中文标题的记录，并在合并后再套用「下架时间 +72h 过期 / 无时间 14d 过期」窗口；
4. 保持只读轻缓存（默认 30s TTL + 异步单飞锁），零阻塞 5s 扫描事件循环；下架标记采用 warning 提醒而非静默吞单，让交易员推送前与队列里一眼识别风险。
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import logging
import re
import time
from typing import Any
from zoneinfo import ZoneInfo

from app.models.announcement import AnnouncementKind, ExchangeAnnouncement

logger = logging.getLogger(__name__)

DELISTING_FLAG_CODE = "DELISTING_ANNOUNCED"
_SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")

_EXCHANGE_ZH: dict[str, str] = {
    "binance": "币安",
    "okx": "OKX",
    "bybit": "Bybit",
    "bitget": "Bitget",
    "gate": "Gate",
    "hyperliquid": "Hyperliquid",
    "lighter": "Lighter",
    "htx": "HTX",
    "kucoin": "KuCoin",
    "mexc": "MEXC",
    "aster": "Aster",
}

_USD_QUOTES = frozenset({"USDT", "USDC", "USD"})
_MULTIPLIER_RE = re.compile(r"^(?:1000000|100000|10000|1000)([A-Z]{2,})$")
_POSTPONED_KEYWORDS = (
    "暂缓下架",
    "延期下架",
    "推迟下架",
    "取消下架",
    "中止下架",
    "恢复交易",
    "postpone",
    "delay delist",
    "cancel delist",
    "suspend delist",
    "revok",
    "not to delist",
    "will not delist",
    "did not vote to delist",
    "not be delist",
    "against delist",
    "against the delist",
)
_FUTURES_TITLE_KEYWORDS = (
    "perpetual",
    "futures",
    "usdⓈ-m",
    "usdt-m",
    "永续",
    "合约",
    "期货",
)
_SPOT_TITLE_KEYWORDS = (
    "spot trading pair",
    "spot pair",
    "现货交易对",
    "现货币对",
    "现货下架",
    "下架现货",
)
_MARGIN_LOAN_TITLE_KEYWORDS = (
    "collateral",
    "lending",
    "crypto loans",
    "margin",
    "leveraged token",
    "leveraged etf",
    "杠杆代币",
    "杠杆etf",
    "质押借贷",
    "抵押",
    "可借",
    "杠杆",
    "借币",
    "理财",
)
_COIN_MARGINED_KEYWORDS = (
    "coin-m",
    "coin-margined",
    "coin margined",
    "usd_cm",
    "币本位",
    "反向合约",
    "inverse perpetual",
    "inverse futures",
)
_LENDING_COLLATERAL_ONLY_TITLE_KEYWORDS = (
    "disable lending",
    "lending feature",
    "collateral and lending",
    "collateral support",
    "end collateral",
    "remove collateral",
    "as collateral",
    "crypto loans",
    "质押借贷",
    "抵押和可借",
    "抵押支持",
    "抵押品",
    "借贷下架",
)
_USD_ONLY_FUTURES_EXCHANGES = frozenset({"binance", "bitget", "bybit", "okx", "gate"})
_EQUITY_PERP_KEYWORDS = ("equity", "stock", "x-perp", "x-合约", "股票")
_USD_MARGINED_KEYWORDS = (
    "usdⓈ-m",
    "usdt-m",
    "usdc-m",
    "u本位",
    "usdt永续",
    "usdt perpetual",
    "linear perpetual",
)
_LEVERAGED_TOKEN_TITLE_KEYWORDS = (
    "leveraged token",
    "leveraged etf",
    "杠杆代币",
    "杠杆etf",
    "etf专区",
    "etf 专区",
)
_LEVERAGED_TOKEN_SYMBOL_RE = re.compile(r"^[A-Z0-9]{2,}[2-5][LS]$")
_CONTRACT_SUFFIXES = ("-USDT-SWAP", "-USD-SWAP", "_UMCBL", "-SWAP", "_SWAP", "-PERP", "_PERP")
_QUOTE_SUFFIXES = ("-USDT", "_USDT", "USDT", "-USDC", "_USDC", "USDC", "-USD", "_USD", "USD")
_HL_K_MULTIPLIER_RE = re.compile(r"^k([A-Z][A-Z0-9]{1,14})$")
_HL_DEX_QUALIFIED_RE = re.compile(r"\b(?![0-9]+:[0-9]+\b)[A-Za-z0-9][A-Za-z0-9_-]*:[A-Za-z0-9_-]+\b")
_HL_URL_RE = re.compile(r"https?://\S+", re.I)
_HL_DELIST_SEGMENT_RE = re.compile(
    r"\bdelist(?:ed|ing)?(?:\s+of)?\s+([^.;\n]{1,180}?)(?=\s+\b(?:around|at|on|by|before|after|from|due|effective|starting)\b|[.;\n]|$)",
    re.I,
)
_HL_PASSIVE_DELIST_SEGMENT_RE = re.compile(
    r"(?:^|[.;\n]\s*)([^.;\n]{1,180}?)\s+(?:will|is|are|has|have)\s+(?:be\s+|been\s+|being\s+)?delisted\b",
    re.I,
)
_HL_DELIST_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_:])\$?(k[A-Z][A-Z0-9]{1,14}|[0-9]{0,7}[A-Z][A-Z0-9]{0,14})(?![A-Za-z0-9_:])"
)
_HL_ORDINAL_OR_UNIT_RE = re.compile(r"^\d+(?:ST|ND|RD|TH|AM|PM|H|M|S|D|X)$")
_HL_PERP_MENTION_RE = re.compile(r"\bperps?\b|\bperpetuals?\b", re.I)
_HL_STOP_WORDS = frozenset({
    "A", "I", "THE", "AN", "AND", "OR", "OF", "TO", "IN", "ON", "AT", "BY", "FOR",
    "IS", "ARE", "BE", "BEEN", "BEING", "WILL", "HAS", "HAVE", "WAS", "WERE",
    "NOT", "NO", "IF", "AS", "IT", "ITS", "UTC", "USD", "USDT", "USDC",
    "PERP", "PERPS", "PERPETUAL", "PERPETUALS", "SPOT", "TRADING", "PAIR", "PAIRS",
    "HIP", "DEX", "ASSET", "ASSETS", "MARKET", "MARKETS", "CONTRACT", "CONTRACTS",
    "TOKEN", "TOKENS", "HYPERLIQUID", "VALIDATORS",
})
_EN_MONTHS: dict[str, int] = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6,
    "jul": 7, "july": 7, "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}
_HL_TIME_BEFORE_DAY_MON_RE = re.compile(
    r"\b(\d{1,2}):(\d{2})\s*UTC\s+(?:on\s+)?(\d{1,2})(?:st|nd|rd|th)?\s+([A-Za-z]{3,9})\.?(?:,?\s*(20\d{2}))?\b",
    re.I,
)
_HL_TIME_BEFORE_MON_DAY_RE = re.compile(
    r"\b(\d{1,2}):(\d{2})\s*UTC\s+(?:on\s+)?([A-Za-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s*(20\d{2}))?\b",
    re.I,
)
_HL_DAY_MON_BEFORE_TIME_RE = re.compile(
    r"\b(\d{1,2})(?:st|nd|rd|th)?\s+([A-Za-z]{3,9})\.?(?:,?\s*(20\d{2}))?\s+(?:at|around)\s+(\d{1,2}):(\d{2})\s*UTC\b",
    re.I,
)
_HL_MON_DAY_BEFORE_TIME_RE = re.compile(
    r"\b([A-Za-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s*(20\d{2}))?\s+(?:at|around)\s+(\d{1,2}):(\d{2})\s*UTC\b",
    re.I,
)


def _infer_hl_utc_datetime(
    *,
    month: int,
    day: int,
    hour: int,
    minute: int,
    explicit_year: int | None,
    published_at: datetime | None,
) -> datetime | None:
    if not (0 <= hour <= 23 and 0 <= minute <= 59 and 1 <= month <= 12 and 1 <= day <= 31):
        return None
    pub = _as_utc(published_at)
    if explicit_year is not None:
        try:
            return datetime(explicit_year, month, day, hour, minute, tzinfo=UTC)
        except ValueError:
            return None
    if pub is None:
        return None
    candidates: list[datetime] = []
    for y in (pub.year - 1, pub.year, pub.year + 1):
        try:
            candidates.append(datetime(y, month, day, hour, minute, tzinfo=UTC))
        except ValueError:
            continue
    if not candidates:
        return None
    return min(candidates, key=lambda dt: abs((dt - pub).total_seconds()))


def extract_hyperliquid_delisting_info(
    title: str,
    *,
    summary: str = "",
    published_at: datetime | None = None,
) -> tuple[list[str], datetime | None, str | None]:
    """从 Hyperliquid 官方下架公告标题提取原生币种、UTC 下架投票时间与合约市场类型（排除 HIP-3 符号与否决公告）。"""
    raw_title = str(title or "").strip()
    if not raw_title:
        return [], None, None
    if any(kw in raw_title.lower() for kw in _POSTPONED_KEYWORDS):
        return [], None, None

    sanitized = _HL_DEX_QUALIFIED_RE.sub(" ", _HL_URL_RE.sub(" ", raw_title))
    symbols: list[str] = []
    seen: set[str] = set()
    segments = [m.group(1) for m in _HL_DELIST_SEGMENT_RE.finditer(sanitized)]
    if not segments:
        segments = [m.group(1) for m in _HL_PASSIVE_DELIST_SEGMENT_RE.finditer(sanitized)]
    for segment in segments:
        for tok_match in _HL_DELIST_TOKEN_RE.finditer(segment):
            tok = tok_match.group(1)
            k_match = _HL_K_MULTIPLIER_RE.fullmatch(tok)
            norm_tok = f"1000{k_match.group(1)}" if k_match else tok.upper()
            if (
                len(norm_tok) > 15
                or norm_tok in _HL_STOP_WORDS
                or _HL_ORDINAL_OR_UNIT_RE.fullmatch(norm_tok)
                or norm_tok in seen
            ):
                continue
            seen.add(norm_tok)
            symbols.append(norm_tok)

    event_time: datetime | None = None
    time_sources = (raw_title, str(summary or "")) if summary else (raw_title,)
    for src_text in time_sources:
        if not src_text:
            continue
        for pat, kind in (
            (_HL_TIME_BEFORE_DAY_MON_RE, "t_dm"),
            (_HL_TIME_BEFORE_MON_DAY_RE, "t_md"),
            (_HL_DAY_MON_BEFORE_TIME_RE, "dm_t"),
            (_HL_MON_DAY_BEFORE_TIME_RE, "md_t"),
        ):
            m = pat.search(src_text)
            if not m:
                continue
            if kind == "t_dm":
                hour, minute, day_s, mon_s, yr_s = m.groups()
            elif kind == "t_md":
                hour, minute, mon_s, day_s, yr_s = m.groups()
            elif kind == "dm_t":
                day_s, mon_s, yr_s, hour, minute = m.groups()
            else:
                mon_s, day_s, yr_s, hour, minute = m.groups()
            month_num = _EN_MONTHS.get(mon_s.lower())
            if month_num is None:
                continue
            event_time = _infer_hl_utc_datetime(
                month=month_num,
                day=int(day_s),
                hour=int(hour),
                minute=int(minute),
                explicit_year=int(yr_s) if yr_s else None,
                published_at=published_at,
            )
            if event_time is not None:
                break
        if event_time is not None:
            break

    market_type = "futures" if _HL_PERP_MENTION_RE.search(f"{raw_title} {summary or ''}") else None
    return symbols, event_time, market_type


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _exchange_label(exchange: str) -> str:
    ex = exchange.strip().lower()
    return _EXCHANGE_ZH.get(ex, ex.upper() if len(ex) <= 4 else ex.capitalize())


def _extract_delisting_base(raw_symbol: str, *, skip_leveraged_tokens: bool = False) -> str | None:
    """将公告/路线中的标的规范化为基础币种；拒绝非 USD 现货交叉对（如 CELO/TRY）并兼容 CCXT/合约后缀。"""
    raw_trimmed = str(raw_symbol or "").strip()
    if not raw_trimmed:
        return None
    k_match = _HL_K_MULTIPLIER_RE.fullmatch(raw_trimmed)
    s = f"1000{k_match.group(1)}" if k_match else raw_trimmed.upper()
    if "/" in s:
        base_part, quote_raw = s.split("/", 1)
        # 兼容 CCXT 格式如 GUA/USDT:USDT
        quote_part = quote_raw.split(":", 1)[0].strip()
        if quote_part and quote_part not in _USD_QUOTES:
            return None
        s = base_part.strip()
    elif ":" in s:
        # Hyperliquid 子 DEX 前缀如 xyz:NVDA
        s = s.split(":", 1)[1].strip()
    # 第一步剥离合约后缀（如 _UMCBL / -PERP / -USDT-SWAP）
    for suffix in _CONTRACT_SUFFIXES:
        if s.endswith(suffix) and len(s) > len(suffix):
            s = s[: -len(suffix)]
            break
    # 第二步剥离计价货币后缀（如 USDT / USDC / USD）
    for suffix in _QUOTE_SUFFIXES:
        if s.endswith(suffix) and len(s) > len(suffix):
            s = s[: -len(suffix)]
            break
    s = s.replace("-", "").replace("_", "").replace("/", "")
    if not s:
        return None
    if skip_leveraged_tokens and _LEVERAGED_TOKEN_SYMBOL_RE.fullmatch(s):
        return None
    return s


def _expand_base_keys(base: str) -> tuple[str, ...]:
    m = _MULTIPLIER_RE.match(base)
    if m:
        return (base, m.group(1))
    return (base,)


def _route_base_keys(
    symbol: str,
    *,
    buy_raw_symbol: str | None = None,
    sell_raw_symbol: str | None = None,
) -> set[str]:
    keys: set[str] = set()
    for raw in (symbol, buy_raw_symbol, sell_raw_symbol):
        if not raw:
            continue
        base = _extract_delisting_base(raw)
        if base:
            keys.update(_expand_base_keys(base))
    return keys


def _classify_market_scope(ann: ExchangeAnnouncement) -> str | None:
    """识别下架公告适用市场范围；返回 None 表示应跳过（暂缓下架、杠杆代币/ETF、纯币本位或抵押借贷移除）。"""
    title_combined = f"{ann.title or ''} {ann.title_zh or ''}".lower()
    if any(kw in title_combined for kw in _POSTPONED_KEYWORDS):
        return None
    if any(kw in title_combined for kw in _LEVERAGED_TOKEN_TITLE_KEYWORDS):
        return None
    # 明确仅关闭借贷/抵押功能的公告，即使抓取器给 market_type 填了泛化字符串也不得误判为下架交易对
    if any(kw in title_combined for kw in _LENDING_COLLATERAL_ONLY_TITLE_KEYWORDS) and not any(
        kw in title_combined for kw in ("perpetual", "永续", "现货交易对", "spot trading pair")
    ):
        return None
    # 纯币本位/反向合约下架（含 Bitget USD_CM 或全量裸 *USD 币本位合约）不影响 U 本位套利
    has_usd_m_hint = any(kw in title_combined for kw in _USD_MARGINED_KEYWORDS)
    if any(kw in title_combined for kw in _COIN_MARGINED_KEYWORDS) and not has_usd_m_hint:
        return None

    mt = (ann.market_type or "").strip().lower()
    has_futures = ("future" in mt) or ("perp" in mt) or any(kw in title_combined for kw in _FUTURES_TITLE_KEYWORDS)
    # 注意："spot margin" 属于现货杠杆借贷，不能误当作现货交易对下架
    mt_without_spot_margin = mt.replace("spot margin", "")
    has_spot = ("spot" in mt_without_spot_margin) or any(kw in title_combined for kw in _SPOT_TITLE_KEYWORDS)

    # CEX 合约下架公告若全部标的均以裸 USD 结尾（如 DOTUSD/BCHUSD/TRXUSD）且不含 USDT/USDC/美股词，属于币本位反向合约
    if (
        has_futures
        and not has_spot
        and not has_usd_m_hint
        and (ann.exchange or "").strip().lower() in _USD_ONLY_FUTURES_EXCHANGES
        and not any(kw in title_combined for kw in _EQUITY_PERP_KEYWORDS)
    ):
        raw_syms = [str(s).strip().upper() for s in (ann.symbols or ()) if str(s).strip()]
        if raw_syms and all(
            s.endswith("USD") and not s.endswith(("USDT", "USDC")) and "/" not in s
            for s in raw_syms
        ):
            return None

    if has_futures and has_spot:
        return "all"
    if has_futures:
        return "futures"
    if has_spot:
        return "spot"

    if any(kw in mt for kw in ("margin", "loan", "alpha", "earn", "option")):
        return None
    if any(kw in title_combined for kw in _MARGIN_LOAN_TITLE_KEYWORDS):
        return None
    if (ann.exchange or "").strip().lower() == "hyperliquid" and _HL_PERP_MENTION_RE.search(ann.summary or ""):
        return "futures"
    return "all"


def _market_scope_label(scope: str) -> str:
    if scope == "futures":
        return "合约"
    if scope == "spot":
        return "现货"
    return "现货/合约"


def _market_scope_matches_leg(scope: str, leg_market_type: str) -> bool:
    if scope == "all":
        return True
    leg = (leg_market_type or "future").strip().lower()
    if scope == "futures":
        return leg == "future"
    if scope == "spot":
        return leg == "spot"
    return True


def _format_event_time_zh(event_time: datetime | None, now: datetime) -> str:
    if event_time is None:
        return ""
    local_dt = event_time.astimezone(_SHANGHAI_TZ)
    stamp = local_dt.strftime("%m-%d %H:%M")
    delta_s = int((event_time - now).total_seconds())
    if delta_s <= 0:
        return f"{stamp} 已到点"
    if delta_s < 3600:
        return f"{stamp} 剩{max(1, delta_s // 60)}m"
    if delta_s < 86400:
        hrs = delta_s // 3600
        mins = (delta_s % 3600) // 60
        return f"{stamp} 剩{hrs}h{mins}m" if mins else f"{stamp} 剩{hrs}h"
    days = delta_s // 86400
    hrs = (delta_s % 86400) // 3600
    return f"{stamp} 剩{days}d{hrs}h" if hrs else f"{stamp} 剩{days}d"


@dataclass(frozen=True)
class DelistingNotice:
    exchange: str
    base_symbol: str
    market_scope: str  # "futures" | "spot" | "all"
    title: str
    published_at: datetime
    event_time: datetime | None
    url: str = ""
    announcement_id: str = ""

    def to_announcement_dict(self) -> dict[str, Any]:
        return {
            "source": "announcement",
            "kind": "delisting",
            "exchange": self.exchange,
            "market_type": self.market_scope,
            "title": self.title[:140],
            "published_at": self.published_at.isoformat(),
            "event_time": self.event_time.isoformat() if self.event_time else None,
            "url": self.url,
        }


def build_delisting_map(
    announcements: list[ExchangeAnnouncement],
    *,
    now: datetime,
    no_event_max_age_days: int = 14,
    post_event_grace_hours: int = 72,
) -> dict[str, list[DelistingNotice]]:
    """从下架公告集合构建去重且已做过期裁剪的 `base_symbol -> list[DelistingNotice]` 索引。"""
    now_utc = _as_utc(now) or datetime.now(UTC)
    merged: dict[tuple[str, str, str], DelistingNotice] = {}

    for ann in announcements:
        if ann.kind != AnnouncementKind.DELISTING:
            continue
        scope = _classify_market_scope(ann)
        if scope is None:
            continue
        exchange = (ann.exchange or "").strip().lower()
        if not exchange:
            continue
        published_at = _as_utc(ann.published_at) or now_utc
        default_event_time = _as_utc(ann.event_time)
        display_title = (ann.title_zh or ann.title or "").strip() or f"{exchange} 下架公告"

        # 优先取逐币 event_schedule 精确时间，再补齐 symbols 中未在 schedule 出现的币
        symbol_times: dict[str, datetime | None] = {}
        for sched in ann.event_schedule or ():
            base = _extract_delisting_base(sched.symbol, skip_leveraged_tokens=True)
            if not base:
                continue
            sched_dt = _as_utc(sched.event_time)
            for k in _expand_base_keys(base):
                prev = symbol_times.get(k)
                if prev is None or (sched_dt is not None and sched_dt < prev):
                    symbol_times[k] = sched_dt
        for raw_sym in ann.symbols or ():
            base = _extract_delisting_base(raw_sym, skip_leveraged_tokens=True)
            if not base:
                continue
            for k in _expand_base_keys(base):
                symbol_times.setdefault(k, default_event_time)
        if exchange == "hyperliquid" and (not symbol_times or any(v is None for v in symbol_times.values())):
            hl_syms, hl_evt, _ = extract_hyperliquid_delisting_info(
                ann.title or "", summary=ann.summary or "", published_at=published_at
            )
            if not symbol_times:
                fallback_evt = default_event_time or hl_evt
                for raw_sym in hl_syms:
                    base = _extract_delisting_base(raw_sym, skip_leveraged_tokens=True)
                    if not base:
                        continue
                    for k in _expand_base_keys(base):
                        symbol_times.setdefault(k, fallback_evt)
            elif hl_evt is not None:
                for k, v in list(symbol_times.items()):
                    if v is None:
                        symbol_times[k] = hl_evt

        for sym_key, evt_dt in symbol_times.items():
            mkey = (sym_key, exchange, scope)
            cand = DelistingNotice(
                exchange=exchange,
                base_symbol=sym_key,
                market_scope=scope,
                title=display_title,
                published_at=published_at,
                event_time=evt_dt,
                url=ann.url_zh or ann.url or "",
                announcement_id=ann.id,
            )
            prev_notice = merged.get(mkey)
            if prev_notice is None:
                merged[mkey] = cand
                continue
            # 合并同源公告：保留含 event_time 的记录；禁止无 event_time 镜像覆盖有 event_time 官网标题与链接
            best_evt = prev_notice.event_time
            if evt_dt is not None and (best_evt is None or published_at > prev_notice.published_at):
                best_evt = evt_dt
            if prev_notice.event_time is not None and cand.event_time is None:
                prefer_cand_meta = False
            elif cand.event_time is not None and prev_notice.event_time is None:
                prefer_cand_meta = True
            else:
                prefer_cand_meta = (
                    (cand.published_at > prev_notice.published_at and bool(cand.title))
                    or (bool(ann.title_zh) and not any("\u4e00" <= ch <= "\u9fff" for ch in prev_notice.title))
                )
            chosen = cand if prefer_cand_meta else prev_notice
            merged[mkey] = DelistingNotice(
                exchange=exchange,
                base_symbol=sym_key,
                market_scope=scope,
                title=chosen.title,
                published_at=max(prev_notice.published_at, cand.published_at),
                event_time=best_evt,
                url=chosen.url or prev_notice.url or cand.url,
                announcement_id=chosen.announcement_id,
            )

    post_cutoff = now_utc - timedelta(hours=post_event_grace_hours)
    no_evt_cutoff = now_utc - timedelta(days=no_event_max_age_days)
    by_symbol: dict[str, list[DelistingNotice]] = {}
    for notice in merged.values():
        if notice.event_time is not None:
            if notice.event_time < post_cutoff:
                continue
        elif notice.published_at < no_evt_cutoff:
            continue
        by_symbol.setdefault(notice.base_symbol, []).append(notice)

    for items in by_symbol.values():
        items.sort(
            key=lambda n: (
                0 if n.event_time is not None else 1,
                n.event_time.timestamp() if n.event_time is not None else -n.published_at.timestamp(),
                n.exchange,
            )
        )
    return by_symbol


class DelistingContextIndex:
    """线程/协程安全的下架公告轻缓存索引（默认 30s TTL）。"""

    def __init__(self, *, refresh_ttl_seconds: float = 30.0) -> None:
        self._ttl_seconds = max(5.0, float(refresh_ttl_seconds))
        self._lock = asyncio.Lock()
        self._last_refresh_mono: float | None = None
        self._by_symbol: dict[str, list[DelistingNotice]] = {}
        self.version: int = 0

    def load_announcements(self, announcements: list[ExchangeAnnouncement], *, now: datetime | None = None) -> int:
        current = _as_utc(now) or datetime.now(UTC)
        self._by_symbol = build_delisting_map(announcements, now=current)
        self._last_refresh_mono = time.monotonic()
        self.version += 1
        return len(self._by_symbol)

    async def refresh_if_stale(
        self,
        announcement_repo: Any | None,
        *,
        now: datetime | None = None,
        force: bool = False,
    ) -> bool:
        if announcement_repo is None:
            return False
        now_mono = time.monotonic()
        if (
            not force
            and self._last_refresh_mono is not None
            and (now_mono - self._last_refresh_mono) < self._ttl_seconds
        ):
            return False
        async with self._lock:
            now_mono = time.monotonic()
            if (
                not force
                and self._last_refresh_mono is not None
                and (now_mono - self._last_refresh_mono) < self._ttl_seconds
            ):
                return False
            current = _as_utc(now) or datetime.now(UTC)
            try:
                if hasattr(announcement_repo, "list_recent_delistings"):
                    rows = await announcement_repo.list_recent_delistings(
                        published_since=current - timedelta(days=21),
                        event_since=current - timedelta(days=3),
                        limit=300,
                    )
                else:
                    rows = await announcement_repo.list(kind=AnnouncementKind.DELISTING, limit=200)
                self._by_symbol = build_delisting_map(rows, now=current)
                self._last_refresh_mono = time.monotonic()
                self.version += 1
                return True
            except Exception as exc:  # noqa: BLE001 - 公告查询降级绝不阻断主信号引擎
                logger.warning("DelistingContextIndex refresh failed: %s", type(exc).__name__)
                return False

    def match_route(
        self,
        symbol: str,
        *,
        buy_exchange: str = "",
        buy_market_type: str = "future",
        sell_exchange: str = "",
        sell_market_type: str = "future",
        buy_raw_symbol: str | None = None,
        sell_raw_symbol: str | None = None,
        now: datetime | None = None,
    ) -> tuple[list[DelistingNotice], list[DelistingNotice]]:
        """返回 `(route_leg_hits, other_exchange_hits)`，已按紧迫度排序且去重。"""
        keys = _route_base_keys(
            symbol,
            buy_raw_symbol=buy_raw_symbol,
            sell_raw_symbol=sell_raw_symbol,
        )
        if not keys or not self._by_symbol:
            return [], []

        current = _as_utc(now) or datetime.now(UTC)
        post_cutoff = current - timedelta(hours=72)
        no_evt_cutoff = current - timedelta(days=14)
        dedup: dict[tuple[str, str], DelistingNotice] = {}
        for k in keys:
            for notice in self._by_symbol.get(k, ()):
                if notice.event_time is not None and notice.event_time < post_cutoff:
                    continue
                if notice.event_time is None and notice.published_at < no_evt_cutoff:
                    continue
                dkey = (notice.exchange, notice.market_scope)
                prev = dedup.get(dkey)
                if prev is None or (notice.event_time is not None and prev.event_time is None):
                    dedup[dkey] = notice

        if not dedup:
            return [], []

        # 当同所已有明确的 futures/spot 带时间官网记录时，抑制该所无 event_time 的 scope="all" 泛化镜像防重复展示
        specific_timed_exchanges = {
            ex
            for (ex, scope), n in dedup.items()
            if scope in {"futures", "spot"} and n.event_time is not None
        }
        filtered_notices = [
            n
            for n in dedup.values()
            if not (
                n.market_scope == "all"
                and n.event_time is None
                and n.exchange in specific_timed_exchanges
            )
        ]

        buy_ex = (buy_exchange or "").strip().lower()
        sell_ex = (sell_exchange or "").strip().lower()
        route_hits: list[DelistingNotice] = []
        other_hits: list[DelistingNotice] = []
        for notice in filtered_notices:
            hits_buy = bool(buy_ex) and notice.exchange == buy_ex and _market_scope_matches_leg(
                notice.market_scope, buy_market_type
            )
            hits_sell = bool(sell_ex) and notice.exchange == sell_ex and _market_scope_matches_leg(
                notice.market_scope, sell_market_type
            )
            if hits_buy or hits_sell:
                route_hits.append(notice)
            else:
                other_hits.append(notice)

        sort_key = lambda n: (
            0 if n.event_time is not None else 1,
            n.event_time.timestamp() if n.event_time is not None else -n.published_at.timestamp(),
            n.exchange,
        )
        route_hits.sort(key=sort_key)
        other_hits.sort(key=sort_key)
        return route_hits, other_hits

    def build_red_flag(
        self,
        symbol: str,
        *,
        buy_exchange: str = "",
        buy_market_type: str = "future",
        sell_exchange: str = "",
        sell_market_type: str = "future",
        buy_raw_symbol: str | None = None,
        sell_raw_symbol: str | None = None,
        now: datetime | None = None,
        has_holding: bool = False,
        idx_div_bp: float = 0.0,
        abs_initial_spread_bp: float = 40.0,
    ) -> dict[str, Any] | None:
        from app.services.huice_v23.m01_delisting_and_micro_event_guard import (
            evaluate_delisting_route_policy,
        )

        current = _as_utc(now) or datetime.now(UTC)
        route_hits, other_hits = self.match_route(
            symbol,
            buy_exchange=buy_exchange,
            buy_market_type=buy_market_type,
            sell_exchange=sell_exchange,
            sell_market_type=sell_market_type,
            buy_raw_symbol=buy_raw_symbol,
            sell_raw_symbol=sell_raw_symbol,
            now=current,
        )
        if not route_hits and not other_hits:
            return None

        def _compact_entry(n: DelistingNotice) -> str:
            ex_zh = _exchange_label(n.exchange)
            scope_zh = _market_scope_label(n.market_scope)
            when_zh = _format_event_time_zh(n.event_time, current)
            return f"{ex_zh}({scope_zh} {when_zh})" if when_zh else f"{ex_zh}({scope_zh})"

        all_hits = [*route_hits, *other_hits]
        exchanges = list(dict.fromkeys(n.exchange for n in all_hits))
        earliest_evt = min(
            (n.event_time for n in all_hits if n.event_time is not None),
            default=None,
        )
        hours_to_delist = (
            (earliest_evt - current).total_seconds() / 3600.0
            if earliest_evt is not None
            else None
        )
        newest_pub = max((n.published_at for n in all_hits), default=current)
        minutes_since_notice = max(0.0, (current - newest_pub).total_seconds() / 60.0)

        # Huice v2.3 m01 三分域判定：区分永续真下架 vs 纯现货下架（永续存活）
        has_perp_delist = any(n.market_scope in {"futures", "all"} for n in all_hits)
        buy_mt = str(buy_market_type or "future").strip().lower()
        sell_mt = str(sell_market_type or "future").strip().lower()
        spot_hits_route_spot_leg = any(
            n.market_scope == "spot"
            and (
                (n.exchange == (buy_exchange or "").strip().lower() and buy_mt == "spot")
                or (n.exchange == (sell_exchange or "").strip().lower() and sell_mt == "spot")
            )
            for n in route_hits
        )
        delist_kind = (
            "TRUE_PERP_DELIST"
            if (has_perp_delist or spot_hits_route_spot_leg)
            else "TRUE_SPOT_DELIST"
        )
        verdict = evaluate_delisting_route_policy(
            delist_kind=delist_kind,
            on_route_leg=bool(route_hits),
            hit_exchanges=set(exchanges),
            hours_to_delist=hours_to_delist,
            minutes_since_notice=minutes_since_notice,
            idx_div_bp=idx_div_bp,
            abs_initial_spread_bp=abs_initial_spread_bp,
            has_holding=has_holding,
        )

        if route_hits:
            leg_summary = "、".join(_compact_entry(n) for n in route_hits[:2])
            if len(route_hits) > 2:
                leg_summary += f" 等{len(route_hits)}条"
            title = f"下架币：{leg_summary}"
        else:
            other_ex_zh = "、".join(dict.fromkeys(_exchange_label(n.exchange) for n in other_hits[:3]))
            title = f"下架提醒：{other_ex_zh} 已发下架公告"

        detail_parts: list[str] = []
        if route_hits:
            detail_parts.append("本路线含下架所：" + "；".join(_compact_entry(n) for n in route_hits[:3]))
        if other_hits:
            other_summary = "；".join(_compact_entry(n) for n in other_hits[:3])
            detail_parts.append(f"{'另有其他所下架：' if route_hits else '关联下架公告：'}{other_summary}")
        lead_title = all_hits[0].title
        if lead_title:
            detail_parts.append(f"公告：{lead_title[:70]}")

        flag_severity = "hard" if verdict.severity == "hard" else "warning"
        return {
            "code": DELISTING_FLAG_CODE,
            "severity": flag_severity,
            "title": title[:96],
            "detail": " | ".join(detail_parts)[:240],
            "on_route_leg": bool(route_hits),
            "exchanges": exchanges,
            "earliest_event_time": earliest_evt.isoformat() if earliest_evt else None,
            "hours_to_delist": round(hours_to_delist, 2) if hours_to_delist is not None else None,
            "delist_kind": delist_kind,
            "policy_code": verdict.code,
            "forbid_s_tier_upgrade": verdict.forbid_s_tier_upgrade,
            "force_exit_12h": verdict.code == "FORCE_EXIT_PRE_DELIST_12H",
        }

    def format_alert_line(
        self,
        symbol: str,
        *,
        buy_exchange: str = "",
        buy_market_type: str = "future",
        sell_exchange: str = "",
        sell_market_type: str = "future",
        buy_raw_symbol: str | None = None,
        sell_raw_symbol: str | None = None,
        now: datetime | None = None,
    ) -> str | None:
        flag = self.build_red_flag(
            symbol,
            buy_exchange=buy_exchange,
            buy_market_type=buy_market_type,
            sell_exchange=sell_exchange,
            sell_market_type=sell_market_type,
            buy_raw_symbol=buy_raw_symbol,
            sell_raw_symbol=sell_raw_symbol,
            now=now,
        )
        if flag is None:
            return None
        return f"⚠️ {flag['title']}（请核对下架时间与强平风险）"
