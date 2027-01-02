"""跨进程只读 Event-Intel 防雷上下文读取器（持久化父目录挂载 + inode/mtime 感知 + >30s Fail-Closed）。

严禁对单文件做 Docker bind mount（宿主机 os.replace 换 inode 会导致容器永久冻结旧快照）。
要求宿主机持久化导出目录（如 /var/lib/evradar/export）只读挂载至容器（如 /var/run/evradar-export:ro），
本模块每次通过父目录按文件名重开 active_context.json，检测 (st_ino, st_mtime_ns, st_size) 变化后刷新内存缓存。
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import logging
import os
from pathlib import Path
import re
import time
from types import MappingProxyType
from typing import Any

from app.runtime.perf_flags import perf_event_intel_index_enabled

logger = logging.getLogger(__name__)

ACTIVE_CONTEXT_FILENAME = "active_context.json"
SUPPORTED_SCHEMA_VERSION = 1

# 派息 / 公司行动高敏感美股与 ETF 基础标的（当防雷源失联 >30s 时自动降级为 WATCH）
DIVIDEND_SENSITIVE_BASES = frozenset({
    "EWY", "EWT", "EWZ", "ARTY", "URNM", "SQQQ", "SOXS", "SOXL", "KORU",
    "QQQ", "SPY", "IWM", "TLT", "GLD", "SLV", "USO", "NVDA", "TSLA", "AAPL",
    "MSFT", "META", "AMZN", "GOOGL", "MSTR", "COIN", "AMD", "PLTR", "MUU",
})


def _normalize_asset_base(symbol: str) -> str:
    s = str(symbol or "").strip().upper()
    if "/" in s:
        s = s.split("/", 1)[0].strip()
    elif ":" in s:
        s = s.split(":", 1)[1].strip()
    s = re.sub(r"-USD_UM_XPERP-\d+$", "", s)
    for suffix in ("-USDT-SWAP", "-USD-SWAP", "_UMCBL", "-SWAP", "_SWAP", "-PERP", "_PERP"):
        if s.endswith(suffix) and len(s) > len(suffix):
            s = s[: -len(suffix)]
            break
    changed = True
    while changed:
        changed = False
        for suffix in ("STOCKUSDT", "-USDT", "_USDT", "USDT", "-USDC", "_USDC", "USDC", "-USD", "_USD", "USD"):
            if s.endswith(suffix) and len(s) > len(suffix):
                s = s[: -len(suffix)]
                changed = True
                break
    return s.replace("-", "").replace("_", "").replace("/", "")


def is_dividend_sensitive_symbol(
    symbol: str,
    *,
    buy_raw_symbol: str | None = None,
    sell_raw_symbol: str | None = None,
    buy_hl_dex: str | None = None,
    sell_hl_dex: str | None = None,
    extra_bases: frozenset[str] = frozenset(),
) -> bool:
    """判断标的是否属于美股/ETF 等派息敏感标的（防雷源失联时降级禁止强推）。"""
    for dex in (buy_hl_dex, sell_hl_dex):
        if dex and str(dex).strip().lower() not in {"", "main"}:
            return True
    for raw in (buy_raw_symbol, sell_raw_symbol, symbol):
        text = str(raw or "").strip().upper()
        if ":" in text or "STOCK" in text:
            return True
        base = _normalize_asset_base(text)
        if base in DIVIDEND_SENSITIVE_BASES or base in extra_bases:
            return True
    return False


@dataclass(frozen=True)
class EventIntelRedFlag:
    code: str
    severity: str  # hard | warning
    title: str
    detail: str
    venue: str = ""
    expires_at_ms: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "severity": self.severity,
            "title": self.title,
            "detail": self.detail,
            "venue": self.venue,
            "expires_at_ms": self.expires_at_ms,
        }


@dataclass(frozen=True)
class EventIntelSymbolContext:
    configured: bool
    stale: bool
    stale_age_seconds: float | None
    stale_reason: str
    dividend_sensitive: bool
    downgrade_to_watch: bool
    red_flags: tuple[EventIntelRedFlag, ...] = ()
    active_events: tuple[dict[str, Any], ...] = ()
    generated_at_ms: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "configured": self.configured,
            "available": (not self.stale) if self.configured else False,
            "stale": self.stale,
            "age_seconds": self.stale_age_seconds,
            "stale_age_seconds": self.stale_age_seconds,
            "stale_reason": self.stale_reason,
            "writer_healthy": (not self.stale) if self.configured else False,
            "dividend_sensitive": self.dividend_sensitive,
            "downgrade_to_watch": self.downgrade_to_watch,
            "generated_at_ms": self.generated_at_ms,
            "red_flags": [flag.to_dict() for flag in self.red_flags],
            "active_events": list(self.active_events),
        }


@dataclass
class _CachedSnapshot:
    stat_key: tuple[int, int, int]
    payload: dict[str, Any]
    corp_bases: frozenset[str] = field(default_factory=frozenset)
    corp_by_base: MappingProxyType[str, tuple[dict[str, Any], ...]] = field(
        default_factory=lambda: MappingProxyType({})
    )
    corridors_by_base: MappingProxyType[str, tuple[dict[str, Any], ...]] = field(
        default_factory=lambda: MappingProxyType({})
    )
    depegs_by_base: MappingProxyType[str, tuple[dict[str, Any], ...]] = field(
        default_factory=lambda: MappingProxyType({})
    )
    hip3_by_base: MappingProxyType[str, tuple[dict[str, Any], ...]] = field(
        default_factory=lambda: MappingProxyType({})
    )
    param_by_base: MappingProxyType[str, tuple[dict[str, Any], ...]] = field(
        default_factory=lambda: MappingProxyType({})
    )
    opps_by_base: MappingProxyType[str, tuple[dict[str, Any], ...]] = field(
        default_factory=lambda: MappingProxyType({})
    )
    dividend_corp_by_base: MappingProxyType[str, tuple[Any, ...]] = field(
        default_factory=lambda: MappingProxyType({})
    )
    dividend_param_by_base: MappingProxyType[str, tuple[Any, ...]] = field(
        default_factory=lambda: MappingProxyType({})
    )


def _freeze_items_by_base(items: Any) -> MappingProxyType[str, tuple[dict[str, Any], ...]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for item in items or ():
        if not isinstance(item, dict):
            continue
        base = _normalize_asset_base(str(item.get("asset") or ""))
        if base:
            grouped.setdefault(base, []).append(item)
    return MappingProxyType({k: tuple(v) for k, v in grouped.items()})


class EventIntelContextReader:
    """无网络端口、零共享 SQLite 的只读防雷上下文读取器。"""

    def __init__(
        self,
        export_dir: str | Path = "",
        *,
        stale_seconds: float = 30.0,
        filename: str = ACTIVE_CONTEXT_FILENAME,
    ) -> None:
        self.export_dir = Path(str(export_dir).strip()) if str(export_dir).strip() else None
        self.stale_seconds = max(5.0, float(stale_seconds))
        self.filename = filename
        self._cached: _CachedSnapshot | None = None
        self._last_stat_mono: float = -1e9

    @property
    def configured(self) -> bool:
        return self.export_dir is not None

    def _snapshot_path(self) -> Path | None:
        if self.export_dir is None:
            return None
        return self.export_dir / self.filename

    def _load_payload(self, *, allow_stat_throttle: bool = False) -> tuple[dict[str, Any] | None, str]:
        path = self._snapshot_path()
        if path is None:
            return None, ""
        use_index = perf_event_intel_index_enabled()
        now_mono = time.monotonic()
        if (
            allow_stat_throttle
            and use_index
            and self._cached is not None
            and 0.0 <= (now_mono - self._last_stat_mono) < min(1.0, self.stale_seconds / 5.0)
        ):
            return self._cached.payload, ""
        try:
            st = os.stat(path)
        except FileNotFoundError:
            self._cached = None
            self._last_stat_mono = -1e9
            return None, "active_context.json 缺失"
        except OSError as exc:
            self._cached = None
            self._last_stat_mono = -1e9
            return None, f"读取防雷快照失败: {type(exc).__name__}"

        stat_key = (st.st_ino, st.st_mtime_ns, st.st_size)
        if self._cached is not None and self._cached.stat_key == stat_key:
            self._last_stat_mono = now_mono
            return self._cached.payload, ""

        try:
            raw = path.read_bytes()
            if len(raw) > 2 * 1024 * 1024:
                self._cached = None
                self._last_stat_mono = -1e9
                return None, "防雷快照超过 2 MiB 安全上限"
            parsed = json.loads(raw.decode("utf-8"))
        except Exception as exc:  # noqa: BLE001 - corrupt export fails closed to stale
            self._cached = None
            self._last_stat_mono = -1e9
            return None, f"防雷快照解析失败: {type(exc).__name__}"

        if not isinstance(parsed, dict):
            self._cached = None
            self._last_stat_mono = -1e9
            return None, "防雷快照格式非法（非 JSON 对象）"
        if parsed.get("schema_version") != SUPPORTED_SCHEMA_VERSION:
            self._cached = None
            self._last_stat_mono = -1e9
            return None, f"防雷快照 schema_version 不支持: {parsed.get('schema_version')}"

        from app.services.dividend_context import build_frozen_intel_dividend_indexes

        corp_by_base = _freeze_items_by_base(parsed.get("corp_actions"))
        div_corp_idx, div_param_idx = build_frozen_intel_dividend_indexes(parsed)
        self._cached = _CachedSnapshot(
            stat_key=stat_key,
            payload=parsed,
            corp_bases=frozenset(corp_by_base.keys()),
            corp_by_base=corp_by_base,
            corridors_by_base=_freeze_items_by_base(parsed.get("closed_corridors")),
            depegs_by_base=_freeze_items_by_base(parsed.get("depeg_freezes")),
            hip3_by_base=_freeze_items_by_base(parsed.get("hip3_guardrails")),
            param_by_base=_freeze_items_by_base(parsed.get("funding_param_events")),
            opps_by_base=_freeze_items_by_base(parsed.get("active_opportunities")),
            dividend_corp_by_base=div_corp_idx,
            dividend_param_by_base=div_param_idx,
        )
        self._last_stat_mono = now_mono
        return parsed, ""

    def get_cached_dividend_indexes(
        self,
    ) -> tuple[MappingProxyType[str, tuple[Any, ...]], MappingProxyType[str, tuple[Any, ...]]] | None:
        """返回与当前快照 stat_key 绑定的预解析派息/调参不可变索引（供 DividendContextIndex O(1) 查表）。"""
        if not self.configured:
            return None
        payload, _err = self._load_payload(allow_stat_throttle=True)
        if payload is None or self._cached is None:
            return None
        return self._cached.dividend_corp_by_base, self._cached.dividend_param_by_base

    def health(self, *, now_ms: int | None = None) -> dict[str, Any]:
        ts = now_ms if now_ms is not None else int(time.time() * 1000)
        if not self.configured:
            return {
                "configured": False,
                "available": False,
                "stale": False,
                "age_seconds": None,
                "stale_age_seconds": None,
                "writer_healthy": False,
                "stale_reason": "",
                "error": "",
                "generated_at_ms": None,
            }
        payload, err = self._load_payload()
        if payload is None:
            return {
                "configured": True,
                "available": False,
                "stale": True,
                "age_seconds": None,
                "stale_age_seconds": None,
                "writer_healthy": False,
                "stale_reason": err,
                "error": err,
                "generated_at_ms": None,
            }
        gen_ms = int(payload.get("generated_at_ms") or 0)
        writer_healthy = payload.get("writer_healthy") is True
        age_s = max(0.0, (ts - gen_ms) / 1000.0) if gen_ms > 0 else float("inf")
        stale = (not writer_healthy) or (gen_ms <= 0) or (age_s > self.stale_seconds)
        reason = ""
        if not writer_healthy:
            reason = "Event-Intel 写者健康检查异常"
        elif gen_ms <= 0:
            reason = "防雷快照缺少 generated_at_ms"
        elif age_s > self.stale_seconds:
            reason = f"事件防雷源失联 {int(age_s)}s（超过 {int(self.stale_seconds)}s 阈值）"
        rounded_age = round(age_s, 1) if gen_ms > 0 else None
        return {
            "configured": True,
            "available": not stale,
            "stale": stale,
            "age_seconds": rounded_age,
            "stale_age_seconds": rounded_age,
            "writer_healthy": writer_healthy,
            "stale_reason": reason,
            "error": reason,
            "generated_at_ms": gen_ms or None,
        }

    def get_active_corp_actions(self, *, now_ms: int | None = None) -> list[dict[str, Any]]:
        """返回快照中尚未过期的全所派息/公司行动条目（只读）。"""
        if not self.configured:
            return []
        payload, _err = self._load_payload()
        if payload is None:
            return []
        ts = now_ms if now_ms is not None else int(time.time() * 1000)
        out: list[dict[str, Any]] = []
        for item in payload.get("corp_actions") or ():
            if not isinstance(item, dict) or not item.get("asset"):
                continue
            exp = item.get("expires_at_ms")
            if isinstance(exp, (int, float)) and exp > 0 and exp <= ts:
                continue
            out.append(item)
        return out

    def get_recent_funding_param_events(
        self,
        *,
        now_ms: int | None = None,
        max_age_hours: float = 48.0,
    ) -> list[dict[str, Any]]:
        """返回近 max_age_hours 内 Event-Intel 捕获的交易所参数调整事件（只读）。"""
        if not self.configured:
            return []
        payload, _err = self._load_payload()
        if payload is None:
            return []
        ts = now_ms if now_ms is not None else int(time.time() * 1000)
        cutoff_ms = ts - int(max(1.0, float(max_age_hours)) * 3_600_000)
        out: list[dict[str, Any]] = []
        for item in payload.get("funding_param_events") or ():
            if not isinstance(item, dict) or not item.get("asset"):
                continue
            exp = item.get("expires_at_ms")
            if isinstance(exp, (int, float)) and exp > 0 and exp <= ts:
                continue
            obs = item.get("observed_ms") or item.get("event_ts_ms")
            if isinstance(obs, (int, float)) and obs > 0 and obs < cutoff_ms:
                continue
            out.append(item)
        return out

    def get_symbol_context(
        self,
        symbol: str,
        *,
        exchanges: tuple[str, ...] = (),
        buy_raw_symbol: str | None = None,
        sell_raw_symbol: str | None = None,
        buy_hl_dex: str | None = None,
        sell_hl_dex: str | None = None,
        now_ms: int | None = None,
    ) -> EventIntelSymbolContext:
        ts = now_ms if now_ms is not None else int(time.time() * 1000)
        base = _normalize_asset_base(symbol)
        ex_set = {str(ex).strip().lower() for ex in exchanges if ex}

        if not self.configured:
            sensitive = is_dividend_sensitive_symbol(
                symbol,
                buy_raw_symbol=buy_raw_symbol,
                sell_raw_symbol=sell_raw_symbol,
                buy_hl_dex=buy_hl_dex,
                sell_hl_dex=sell_hl_dex,
            )
            return EventIntelSymbolContext(
                configured=False,
                stale=False,
                stale_age_seconds=None,
                stale_reason="",
                dividend_sensitive=sensitive,
                downgrade_to_watch=False,
            )

        payload, err = self._load_payload()
        extra_bases = self._cached.corp_bases if self._cached is not None else frozenset()
        sensitive = is_dividend_sensitive_symbol(
            symbol,
            buy_raw_symbol=buy_raw_symbol,
            sell_raw_symbol=sell_raw_symbol,
            buy_hl_dex=buy_hl_dex,
            sell_hl_dex=sell_hl_dex,
            extra_bases=extra_bases,
        )

        if payload is None:
            flag = EventIntelRedFlag(
                code="EVENT_INTEL_STALE",
                severity="hard" if sensitive else "warning",
                title="事件防雷源失联",
                detail=f"{err}，请人工核查公告/派息/充提状态",
            )
            return EventIntelSymbolContext(
                configured=True,
                stale=True,
                stale_age_seconds=None,
                stale_reason=err,
                dividend_sensitive=sensitive,
                downgrade_to_watch=sensitive,
                red_flags=(flag,),
            )

        gen_ms = int(payload.get("generated_at_ms") or 0)
        writer_healthy = payload.get("writer_healthy") is True
        age_s = max(0.0, (ts - gen_ms) / 1000.0) if gen_ms > 0 else None
        stale = (not writer_healthy) or (age_s is None) or (age_s > self.stale_seconds)
        stale_reason = ""
        red_flags: list[EventIntelRedFlag] = []
        active_events: list[dict[str, Any]] = []

        if stale:
            if not writer_healthy:
                stale_reason = "Event-Intel 写者异常"
            elif age_s is None:
                stale_reason = "防雷快照时间戳缺失"
            else:
                stale_reason = f"事件防雷源失联 {int(age_s)}s"
            red_flags.append(
                EventIntelRedFlag(
                    code="EVENT_INTEL_STALE",
                    severity="hard" if sensitive else "warning",
                    title="事件防雷源失联",
                    detail=f"{stale_reason}，请人工核查公告/派息/充提状态",
                )
            )

        use_fast_index = perf_event_intel_index_enabled() and self._cached is not None
        snap = self._cached

        # 1) 大额派息 / 公司行动（命中即硬红灯，严禁按常规费率开反方向）
        corp_iter = snap.corp_by_base.get(base, ()) if (use_fast_index and snap is not None) else (payload.get("corp_actions") or ())
        for item in corp_iter:
            if not isinstance(item, dict):
                continue
            if not use_fast_index:
                item_base = _normalize_asset_base(str(item.get("asset") or ""))
                if item_base != base:
                    continue
            exp = item.get("expires_at_ms")
            if isinstance(exp, int) and exp > 0 and exp <= ts:
                continue
            is_large = bool(item.get("is_large", True))
            title = str(item.get("title") or f"{base} 派息/公司行动窗口")
            detail = str(item.get("detail") or "处于派息/公司行动窗口，严禁按常规费率盲目开反向单")
            red_flags.append(
                EventIntelRedFlag(
                    code="CORP_ACTION_DIVIDEND",
                    severity="hard" if is_large else "warning",
                    title=title,
                    detail=detail,
                    venue=str(item.get("venue") or ""),
                    expires_at_ms=exp if isinstance(exp, int) else None,
                )
            )
            active_events.append({"kind": "corp_action", **item})

        # 2) 充提通道暂停 / 关闭（命中参与交易所或全标的即硬红灯）
        corridor_iter = snap.corridors_by_base.get(base, ()) if (use_fast_index and snap is not None) else (payload.get("closed_corridors") or ())
        for item in corridor_iter:
            if not isinstance(item, dict):
                continue
            if not use_fast_index:
                item_base = _normalize_asset_base(str(item.get("asset") or ""))
                if item_base != base:
                    continue
            venue = str(item.get("venue") or "").strip().lower()
            if ex_set and venue and venue not in ex_set:
                continue
            chain = str(item.get("chain") or "")
            red_flags.append(
                EventIntelRedFlag(
                    code="CORRIDOR_SUSPENDED",
                    severity="hard",
                    title=f"{venue or '交易所'} 充提通道受限",
                    detail=str(item.get("detail") or f"{base} ({chain or '主网'}) 充提关闭或暂停"),
                    venue=venue,
                )
            )
            active_events.append({"kind": "corridor", **item})

        # 3) 脱锚冻结
        depeg_iter = snap.depegs_by_base.get(base, ()) if (use_fast_index and snap is not None) else (payload.get("depeg_freezes") or ())
        for item in depeg_iter:
            if not isinstance(item, dict):
                continue
            if not use_fast_index:
                item_base = _normalize_asset_base(str(item.get("asset") or ""))
                if item_base != base:
                    continue
            venue = str(item.get("venue") or "").strip().lower()
            red_flags.append(
                EventIntelRedFlag(
                    code="DEPEG_FREEZE",
                    severity="hard",
                    title="脱锚风险冻结",
                    detail=str(item.get("detail") or f"{base} 触发 Event-Intel 脱锚风控冻结"),
                    venue=venue,
                )
            )
            active_events.append({"kind": "depeg", **item})

        # 4) Hyperliquid HIP-3 护栏触顶 / 休市（仅当路线涉及 Hyperliquid 或未指定交易所时生效，防误杀 Bybit<->OKX）
        involves_hl = (not ex_set) or bool(ex_set & {"hyperliquid", "hl", "gc-hl"})
        hip3_iter = snap.hip3_by_base.get(base, ()) if (use_fast_index and snap is not None) else (payload.get("hip3_guardrails") or ())
        for item in hip3_iter:
            if not isinstance(item, dict):
                continue
            if not use_fast_index:
                item_base = _normalize_asset_base(str(item.get("asset") or ""))
                if item_base != base:
                    continue
            state = str(item.get("state") or "HIT").upper()
            active_events.append({"kind": "hip3_guardrail", **item})
            if not involves_hl:
                continue
            red_flags.append(
                EventIntelRedFlag(
                    code="HIP3_GUARDRAIL_HIT",
                    severity="hard" if state in {"HIT", "LOCKED", "HALTED"} else "warning",
                    title=f"HL HIP-3 护栏 ({state})",
                    detail=str(item.get("detail") or f"{base} 触发或逼近 Hyperliquid HIP-3 价格护栏"),
                    venue="hyperliquid",
                )
            )

        # 5) 近期资费上限/周期静默异动
        param_iter = snap.param_by_base.get(base, ()) if (use_fast_index and snap is not None) else (payload.get("funding_param_events") or ())
        for item in param_iter:
            if not isinstance(item, dict):
                continue
            if not use_fast_index:
                item_base = _normalize_asset_base(str(item.get("asset") or ""))
                if item_base != base:
                    continue
            exp = item.get("expires_at_ms")
            if isinstance(exp, int) and exp > 0 and exp <= ts:
                continue
            red_flags.append(
                EventIntelRedFlag(
                    code="FUNDING_CAP_CHANGE",
                    severity="warning",
                    title="资费参数异动",
                    detail=str(item.get("detail") or f"{base} 近期发生资金费上限/周期变更"),
                    venue=str(item.get("venue") or ""),
                    expires_at_ms=exp if isinstance(exp, int) else None,
                )
            )
            active_events.append({"kind": "funding_param", **item})

        # 6) 其他活跃事件摘要
        opps_iter = snap.opps_by_base.get(base, ()) if (use_fast_index and snap is not None) else (payload.get("active_opportunities") or ())
        for item in opps_iter:
            if not isinstance(item, dict):
                continue
            if not use_fast_index and _normalize_asset_base(str(item.get("asset") or "")) != base:
                continue
            active_events.append({"kind": "event_opportunity", **item})

        return EventIntelSymbolContext(
            configured=True,
            stale=stale,
            stale_age_seconds=round(age_s, 1) if age_s is not None else None,
            stale_reason=stale_reason,
            dividend_sensitive=sensitive,
            downgrade_to_watch=(stale and sensitive),
            red_flags=tuple(red_flags),
            active_events=tuple(active_events[:10]),
            generated_at_ms=gen_ms or None,
        )
