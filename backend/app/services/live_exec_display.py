"""CrossEx 实盘跨端（Web/桌面 + Android）统一展示字典与 ETag 响应构造器。"""
from __future__ import annotations

import hashlib
import json
from typing import Any

from fastapi import Request, Response

SCHEMA_VERSION = 1

# 规范平仓原因：label 为展示文案，tone 用于端上语义配色（positive / warning / danger / neutral）。
EXIT_REASONS: dict[str, dict[str, str]] = {
    "converged": {"label": "收敛止盈", "tone": "positive"},
    "stop_loss": {"label": "止损", "tone": "danger"},
    "max_hold": {"label": "超时", "tone": "warning"},
    "pre_funding": {"label": "结算前平仓", "tone": "warning"},
    "stale": {"label": "行情中断", "tone": "danger"},
    "one_leg": {"label": "单腿处理", "tone": "danger"},
    "halt": {"label": "熔断", "tone": "danger"},
    "manual": {"label": "手动平仓", "tone": "neutral"},
    "manual_close": {"label": "手动平仓", "tone": "neutral"},
    "repair_failed": {"label": "残仓处理", "tone": "danger"},
}

# 规范零成交 Maker 撤单/拒单原因。
CANCEL_REASONS: dict[str, str] = {
    "maker_adverse_book": "盘口不利撤单",
    "maker_ttl": "挂单超时",
    "maker_hedge_book_stale": "对冲盘口陈旧",
    "post_only_rejected": "PostOnly 拒单",
    "maker_rejected": "挂单被拒",
    "maker_risk_gate": "风控拦截撤单",
    "maker_stopped": "停机撤单",
    "funding_near": "临近结算撤单",
    "maker_unfilled": "未成交撤单",
    "maker_status_unavailable": "状态不可核实",
    "manual_close": "手动撤销",
}

# 规范风控停机、停止锁与告警原因（全集覆盖 crossex-exec api_data.py 与 Wave 6.6-6.8）。
ALERT_REASONS: dict[str, str] = {
    "STOP": "手动停开文件生效",
    "account_snapshot_stale": "账户快照陈旧",
    "account_snapshot_unavailable": "账户快照不可用",
    "risk_stopped": "风控暂停开仓",
    "daily_loss": "触发日亏损上限",
    "total_loss": "触发累计亏损上限",
    "account_equity_drop": "账户净值回撤超限",
    "account_liability": "存在账户负债",
    "position_mismatch": "持仓不一致",
    "unknown_order": "存在未确认委托",
    "actual_fees_unavailable": "实际费率不可用",
    "accounting_pending": "账务核对中",
    "funding_settlement_accounting_required": "待结算资费入账",
    "cycle_failed_closed": "主循环保护熔断",
    "program_income_unverifiable": "程序损益待核实",
    "program_contract_mixed": "程序合约混用冲突",
    "isolated_position": "检测到逐仓持仓",
    "fills_pending": "成交明细待补账",
    "entry_accounting_unknown": "开仓账务未确认",
    "negative_local_position": "本地持仓账务异常",
    "unhedged_position": "存在未对冲敞口",
    "unknown_close": "平仓状态待核实",
    "close_incomplete": "平仓未完全收口",
    "funding_refresh_failed": "资金费率刷新失败",
    "exit_pricing_unavailable": "平仓定价不可用",
    "repair_stopped": "残仓修复已暂停",
    "execution_alert": "执行层告警",
    "external_refresh_pending": "外部账户刷新中",
    "flatten_pending": "待执行一键平仓",
    "stop_locked": "存在风控停机锁",
    "engine_halting": "引擎停机中",
    "engine_halted": "引擎已停机",
    "wave68_config_invalid": "排除交易所配置无效",
    "deployment_cap_exceeded": "超出部署资金上限",
    "reject_rate": "近期拒单率超限",
}

# 规范开仓跳过漏斗原因（有序，全集覆盖 admission.py SKIP_REASONS）。
OPENING_SKIPS: tuple[dict[str, str], ...] = (
    {"key": "book_skew", "label": "盘口不同步", "explanation": "两腿盘口的采样时间相差过大"},
    {"key": "book_stale", "label": "盘口陈旧", "explanation": "最新盘口已超过有效时间"},
    {"key": "funding_diff", "label": "资金费率未通过", "explanation": "两腿资金费差或费率未通过开仓条件"},
    {"key": "baseline_not_flat", "label": "基准不平坦", "explanation": "历史基准偏移或波动过大"},
    {"key": "not_single_venue_outlier", "label": "非单一所异常", "explanation": "未发现仅一家交易所的价格偏离"},
    {"key": "too_few_venues", "label": "交易所不足", "explanation": "可用于比价的有效参考交易所数量不足"},
    {"key": "size_too_small", "label": "定量不足", "explanation": "可开仓数量或名义额未达到最小门槛"},
    {"key": "oi_missing", "label": "缺少有效OI", "explanation": "缺少有效的合约持仓量数据"},
    {"key": "mapping_ratio_mismatch", "label": "映射价格比不符", "explanation": "标的映射后的价格比例异常"},
    {"key": "identity_price_mismatch", "label": "标的映射价差异常", "explanation": "同一映射两腿参考价格偏离过大"},
    {"key": "volume_too_low", "label": "成交额不足", "explanation": "成交额低于开仓门槛"},
    {"key": "volume_unknown", "label": "成交额未知", "explanation": "尚未取得有效成交额数据"},
    {"key": "category_unconfirmed", "label": "类别未确认", "explanation": "标的类别或市场尚未满足交易资格"},
    {"key": "tick_too_coarse", "label": "最小跳动过粗", "explanation": "合约单跳价差超过自动开仓上限"},
    {"key": "exchange_open_excluded", "label": "排除交易所", "explanation": "该交易所已配置为禁止自动开仓"},
)

POSITION_STATUSES: dict[str, str] = {
    "opening": "开仓中",
    "open": "持仓中",
    "closing": "平仓中",
    "one_leg": "单腿处理中",
}

FAILURE_LABELS: dict[str, str] = {
    "not_configured": "未配置",
    "timeout": "请求超时",
    "unreachable": "上游不可达",
    "invalid_json": "数据格式异常",
    "invalid_configuration": "配置无效",
    "request_failed": "请求失败",
}

EXCHANGES: dict[str, str] = {
    "binance": "Binance",
    "bitget": "Bitget",
    "bybit": "Bybit",
    "gate": "Gate",
    "okx": "OKX",
    "aster": "Aster",
    "hyperliquid": "Hyperliquid",
    "lighter": "Lighter",
    "crossex": "CrossEx",
}


def _build_static_catalog() -> tuple[dict[str, Any], bytes, str]:
    body_without_version: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "exit_reasons": EXIT_REASONS,
        "cancel_reasons": CANCEL_REASONS,
        "alert_reasons": ALERT_REASONS,
        "opening_skips": list(OPENING_SKIPS),
        "position_statuses": POSITION_STATUSES,
        "failure_labels": FAILURE_LABELS,
        "exchanges": EXCHANGES,
    }
    # 摘要与响应统一使用 sort_keys=True 规范序列化，确保强 ETag 与实际响应字节严格一一对应。
    digest_bytes = json.dumps(
        body_without_version, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False,
    ).encode("utf-8")
    catalog_version = hashlib.sha256(digest_bytes).hexdigest()[:12]
    payload: dict[str, Any] = {"catalog_version": catalog_version, **body_without_version}
    encoded = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False,
    ).encode("utf-8")
    etag = f'"{catalog_version}"'
    return payload, encoded, etag


_CATALOG_PAYLOAD, _CATALOG_BYTES, _CATALOG_ETAG = _build_static_catalog()


def get_display_catalog() -> dict[str, Any]:
    """返回统一展示字典只读副本（供后端测试与内部核对使用）。"""
    return json.loads(_CATALOG_BYTES.decode("utf-8"))


def get_display_catalog_etag() -> str:
    return _CATALOG_ETAG


def _etag_matches(if_none_match_values: list[str], current_etag: str) -> bool:
    """按 RFC 9110 §13.1.2 实体标签语法解析重复 If-None-Match 头，避免引号内逗号或星号误判。"""
    combined = ",".join(value.strip() for value in if_none_match_values if value and value.strip()).strip()
    if not combined:
        return False
    if combined == "*":
        return True

    target = current_etag.strip()
    matched = False
    idx = 0
    length = len(combined)
    while idx < length:
        while idx < length and combined[idx] in " \t,":
            idx += 1
        if idx >= length:
            break
        # 弱实体标签前缀 W/ 严格区分大小写（RFC 9110 §8.8.3）。
        if combined.startswith("W/", idx):
            idx += 2
        if idx >= length or combined[idx] != '"':
            return False
        end = combined.find('"', idx + 1)
        if end == -1:
            return False
        opaque_tag = combined[idx : end + 1]
        # RFC 9110 §8.8.3: etagc 不允许包含空格或控制字符（仅允许 0x21、0x23-0x7E 及 obs-text >= 0x80）。
        if any(ord(ch) < 0x21 or ord(ch) == 0x7F for ch in opaque_tag[1:-1]):
            return False
        idx = end + 1
        while idx < length and combined[idx] in " \t":
            idx += 1
        if idx < length and combined[idx] != ",":
            return False
        if opaque_tag == target:
            matched = True
    return matched


def build_display_catalog_response(request: Request) -> Response:
    """构造支持 ETag / 304 协商缓存的展示字典响应（零上游依赖、内存直出）。"""
    headers = {
        "ETag": _CATALOG_ETAG,
        "Cache-Control": "private, no-cache",
        "Vary": "Cookie",
    }
    if _etag_matches(request.headers.getlist("if-none-match"), _CATALOG_ETAG):
        return Response(status_code=304, headers=headers)
    return Response(content=_CATALOG_BYTES, media_type="application/json", headers=headers)
