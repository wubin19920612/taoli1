import { ReloadOutlined } from "@ant-design/icons";
import {
  Alert, Button, Card, Checkbox, Form, Input, InputNumber, Modal, Popconfirm,
  Segmented, Select, Space, Spin, Switch, Table, Tag, theme, Tooltip, Typography
} from "antd";
import type { ColumnsType } from "antd/es/table";
import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type CSSProperties,
  type MutableRefObject
} from "react";
import { ApiError } from "../../api/client";
import { startAdaptivePoll } from "../../utils/pageVisibility";
import {
  closeOptionsMonitorPosition,
  comparePlainDecimals,
  createOptionsMonitorPosition,
  createOptionsMonitorRule,
  deleteOptionsMonitorPosition,
  deleteOptionsMonitorRule,
  formatDecimalPercent,
  formatDecimalStr,
  formatSignedDecimalStr,
  getOptionsMonitorStatus,
  isPlainDecimalString,
  listOptionsMonitorEvents,
  listOptionsMonitorPositions,
  listOptionsMonitorRules,
  MAX_ALERT_RULES,
  MAX_OPEN_POSITIONS,
  numberToPlainDecimalString,
  OptionsMonitorApiError,
  parseDecimalStr,
  patchOptionsMonitorEnabled,
  sendOptionsMonitorTestNotify,
  TEST_NOTIFY_COOLDOWN_SECONDS,
  updateOptionsMonitorPosition,
  updateOptionsMonitorRule,
  updateOptionsMonitorSettings,
  type AlertSeverity,
  type AlertSourceType,
  type ArbCalendarRuleParams,
  type ArbCrossRuleParams,
  type ArbParityRuleParams,
  type DeliveryStatus,
  type EffectiveMonitorMode,
  type FeeCurrency,
  type ItmStatus,
  type MonitorUnderlying,
  type OptionSide,
  type OptionsAlertEventRecord,
  type OptionsAlertRuleCreate,
  type OptionsAlertRuleRecord,
  type OptionsMonitorSettings,
  type OptionsMonitorStatusResponse,
  type OptionsPositionCloseRequest,
  type OptionsPositionCreate,
  type OptionsPositionRecord,
  type OptionsPositionUpdate,
  type PositionExchange,
  type PositionSide,
  type PositionStatus,
  type QuickPositionDraft,
  type RegimeShiftRuleParams,
  type RegimeTarget,
  type RuleExchange,
  type RuleParamsInput,
  type RuleType,
  type SellCallRuleParams,
  type SellPutRuleParams
} from "../../api/optionsMonitor";
import type { RadarExchange, RadarUnderlying } from "../../api/optionsRadar";
import { formatOptionTime } from "../optionsPut/OptionsPutRecommendations";
import type { RadarDepthTarget } from "./RadarDepthDrawer";

export interface MonitorTabProps {
  active: boolean;
  defaultExchange: RadarExchange;
  defaultUnderlying: RadarUnderlying;
  forceRefreshNonce: number;
  pendingPositionDraft?: QuickPositionDraft | null;
  onConsumePositionDraft?: () => void;
  onOpenDepth: (target: RadarDepthTarget) => void;
  onLoadingChange?: (loading: boolean) => void;
}

type MonitorSubView = "rules" | "positions" | "events";

const UTC8_OFFSET_MS = 8 * 3_600_000;
const SYMBOL_PATTERN = /^[A-Za-z0-9._-]+$/;
const BOTH_EXCHANGE_RULE_TYPES: ReadonlySet<RuleType> = new Set(["regime_shift", "arb_cross"]);
const DTE_REMINDER_OPTIONS = [
  { label: "72 小时", value: 72 },
  { label: "48 小时", value: 48 },
  { label: "24 小时", value: 24 },
  { label: "12 小时", value: 12 },
  { label: "4 小时", value: 4 },
  { label: "1 小时", value: 1 }
];

const RULE_TYPE_LABELS: Record<RuleType, string> = {
  regime_shift: "市场体制 / IVR",
  sell_put: "卖 Put 机会",
  sell_call: "卖 Call 机会",
  arb_cross: "跨所套利",
  arb_parity: "平价基差",
  arb_calendar: "日历倒挂"
};

const REGIME_TARGET_OPTIONS: { value: RegimeTarget; label: string }[] = [
  { value: "extreme_cheap", label: "极度便宜 (extreme_cheap)" },
  { value: "cheap", label: "偏便宜 (cheap)" },
  { value: "normal", label: "中性 (normal)" },
  { value: "rich", label: "偏贵 (rich)" },
  { value: "extreme_rich", label: "极度昂贵 (extreme_rich)" }
];

const REGIME_TARGET_SHORT: Record<RegimeTarget, string> = {
  extreme_cheap: "极便宜",
  cheap: "偏便宜",
  normal: "中性",
  rich: "偏贵",
  extreme_rich: "极昂贵"
};

const DELIVERY_STATUS_META: Record<DeliveryStatus, { label: string; className: string }> = {
  sent: { label: "已推送", className: "options-radar-tag-sell-strong" },
  shadow: { label: "纯影子", className: "options-radar-tag-neutral" },
  delivery_unknown: { label: "投递未知", className: "options-radar-tag-warning" },
  failed: { label: "失败", className: "options-radar-tag-alert" }
};

const SEVERITY_META: Record<AlertSeverity, { label: string; className: string }> = {
  info: { label: "信息", className: "options-radar-tag-buy" },
  warn: { label: "预警", className: "options-radar-tag-warning" },
  critical: { label: "紧急", className: "options-radar-tag-alert" }
};

const SOURCE_TYPE_LABELS: Record<AlertSourceType, string> = {
  rule: "监控规则",
  position: "持仓提醒",
  test: "测试推送"
};

const ITM_STATUS_META: Record<ItmStatus, { label: string; className: string }> = {
  otm: { label: "虚值（OTM）", className: "options-radar-tag-neutral" },
  near_strike: { label: "临近行权", className: "options-radar-tag-warning" },
  at_strike: { label: "触及行权价", className: "options-radar-tag-warning" },
  itm: { label: "已穿破实值", className: "options-radar-tag-alert" },
  unknown: { label: "安全垫未知", className: "options-radar-tag-neutral" }
};

function errorMessage(error: unknown, fallback: string): string {
  if (error instanceof Error && error.message) return error.message;
  return fallback;
}

function isAbortError(error: unknown): boolean {
  return error instanceof Error && error.name === "AbortError";
}

function isConflictError(error: unknown): boolean {
  return (
    (error instanceof OptionsMonitorApiError || error instanceof ApiError)
    && error.status === 409
  );
}

function isRateLimitError(error: unknown): boolean {
  return (
    (error instanceof OptionsMonitorApiError || error instanceof ApiError)
    && error.status === 429
  );
}

function resolveCooldownSeconds(error: unknown): number {
  if (
    error instanceof OptionsMonitorApiError
    && typeof error.retryAfterSeconds === "number"
    && error.retryAfterSeconds > 0
  ) {
    return Math.min(Math.ceil(error.retryAfterSeconds), 3600);
  }
  const msg = errorMessage(error, "");
  const match = msg.match(/(\d+)\s*(?:s|sec|seconds?|秒)/i);
  if (match) {
    const parsed = Number.parseInt(match[1], 10);
    if (Number.isFinite(parsed) && parsed > 0) return Math.min(parsed, 3600);
  }
  return TEST_NOTIFY_COOLDOWN_SECONDS;
}

function createLinkedAbortController(parentSignal?: AbortSignal): {
  controller: AbortController;
  cleanup: () => void;
} {
  const controller = new AbortController();
  if (!parentSignal) {
    return { controller, cleanup: () => undefined };
  }
  if (parentSignal.aborted) {
    controller.abort();
    return { controller, cleanup: () => undefined };
  }
  const onAbort = () => controller.abort();
  parentSignal.addEventListener("abort", onAbort, { once: true });
  return {
    controller,
    cleanup: () => parentSignal.removeEventListener("abort", onAbort)
  };
}

function formatExchangeLabel(exchange: string): string {
  const lower = exchange.toLowerCase();
  if (lower === "binance") return "Binance";
  if (lower === "okx") return "OKX";
  if (lower === "both") return "双所 (both)";
  return exchange || "—";
}

function deriveEffectiveMode(status: OptionsMonitorStatusResponse, enabled: boolean): EffectiveMonitorMode {
  if (!status.env_monitor_enabled || !enabled) return "disabled";
  if (status.env_notify_enabled && status.feishu_live_send_enabled && status.feishu_webhook_configured) {
    return "live";
  }
  return "shadow";
}

function msToUtc8Input(ms: number): string {
  const shifted = new Date(ms + UTC8_OFFSET_MS);
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${shifted.getUTCFullYear()}-${pad(shifted.getUTCMonth() + 1)}-${pad(shifted.getUTCDate())}T${pad(shifted.getUTCHours())}:${pad(shifted.getUTCMinutes())}`;
}

function utc8InputToMs(value: string): number | null {
  const match = value.trim().match(/^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})$/);
  if (!match) return null;
  const year = Number(match[1]);
  const month = Number(match[2]);
  const day = Number(match[3]);
  const hour = Number(match[4]);
  const minute = Number(match[5]);
  if (month < 1 || month > 12 || day < 1 || day > 31 || hour > 23 || minute > 59) return null;
  const utcMs = Date.UTC(year, month - 1, day, hour, minute, 0, 0) - UTC8_OFFSET_MS;
  if (!Number.isFinite(utcMs) || utcMs <= 0) return null;
  const verify = new Date(utcMs + UTC8_OFFSET_MS);
  if (
    verify.getUTCFullYear() !== year
    || verify.getUTCMonth() !== month - 1
    || verify.getUTCDate() !== day
    || verify.getUTCHours() !== hour
    || verify.getUTCMinutes() !== minute
  ) {
    return null;
  }
  return utcMs;
}

function formatDteCountdown(dteHours: number): string {
  if (!Number.isFinite(dteHours)) return "—";
  if (dteHours <= 0) return "已到期";
  if (dteHours < 48) return `剩余 ${dteHours.toFixed(1)} 小时`;
  return `剩余 ${(dteHours / 24).toFixed(1)} 天`;
}

interface DecimalValidationOptions {
  label: string;
  required?: boolean;
  min?: string;
  max?: string;
  strictPositive?: boolean;
}

/**
 * 严格校验普通十进制字符串，拒绝科学计数法（如 1e-8）、NaN 与 Infinity；
 * 校验通过时零改动返回原始去除首尾空白的十进制字符串。
 */
function validatePlainDecimalField(
  raw: unknown,
  options: DecimalValidationOptions
): { ok: true; value: string | null } | { ok: false; error: string } {
  if (raw === null || raw === undefined) {
    return options.required
      ? { ok: false, error: `请填写${options.label}。` }
      : { ok: true, value: null };
  }
  if (typeof raw !== "string") {
    return { ok: false, error: `${options.label}须为普通十进制数字格式（不支持科学计数法）。` };
  }
  const trimmed = raw.trim();
  if (!trimmed) {
    return options.required
      ? { ok: false, error: `请填写${options.label}。` }
      : { ok: true, value: null };
  }
  if (!isPlainDecimalString(trimmed)) {
    return { ok: false, error: `${options.label}须为合法普通十进制数字（不支持科学计数法、NaN 或 Infinity）。` };
  }
  if (options.strictPositive && comparePlainDecimals(trimmed, "0") <= 0) {
    return { ok: false, error: `${options.label}须大于 0。` };
  }
  if (options.min !== undefined && comparePlainDecimals(trimmed, options.min) < 0) {
    return { ok: false, error: `${options.label}不能小于 ${options.min}。` };
  }
  if (options.max !== undefined && comparePlainDecimals(trimmed, options.max) > 0) {
    return { ok: false, error: `${options.label}不能大于 ${options.max}。` };
  }
  return { ok: true, value: trimmed };
}

function makeDecimalFormRule(options: DecimalValidationOptions) {
  return {
    validator: async (_: unknown, value: unknown) => {
      const check = validatePlainDecimalField(value, options);
      if (!check.ok) {
        throw new Error(check.error);
      }
    }
  };
}

function keepOriginalDecimalStr(raw: unknown): string | null {
  if (raw === null || raw === undefined) return null;
  if (typeof raw === "string") {
    const trimmed = raw.trim();
    return trimmed ? trimmed : null;
  }
  if (typeof raw === "number") {
    return numberToPlainDecimalString(raw);
  }
  return null;
}

function validateContractIdentity(
  exchange: PositionExchange,
  underlying: MonitorUnderlying,
  side: OptionSide,
  cleanedSymbol: string
): string | null {
  if (!SYMBOL_PATTERN.test(cleanedSymbol)) {
    return "合约代码仅允许字母、数字及 . _ - 字符。";
  }
  const upper = cleanedSymbol.toUpperCase();
  const parts = upper.split("-");
  if (parts.length >= 2) {
    const firstSeg = parts[0];
    if (firstSeg !== underlying) {
      return `合约代码标的（${firstSeg}）与所选标的（${underlying}）不匹配，请核对。`;
    }
    if (exchange === "binance" && parts[1] === "USD") {
      return "合约代码包含 -USD-，疑似 OKX 反向合约，与所选交易所 Binance 不匹配。";
    }
    if (exchange === "okx" && /^\d{6}$/.test(parts[1])) {
      return "合约代码缺少 -USD-，疑似 Binance 合约，与所选交易所 OKX 不匹配。";
    }
    const lastSeg = parts[parts.length - 1];
    if (lastSeg === "P" && side !== "PUT") {
      return "合约代码以 -P 结尾（看跌 PUT），与所选合约类型不匹配。";
    }
    if (lastSeg === "C" && side !== "CALL") {
      return "合约代码以 -C 结尾（看涨 CALL），与所选合约类型不匹配。";
    }
  }
  return null;
}

function useModalThemeStyles(): {
  modalPalette: CSSProperties;
  paramCardStyle: CSSProperties;
} {
  const { token } = theme.useToken();
  return useMemo(() => {
    const modalPalette = {
      "--options-put-primary": token.colorPrimary,
      "--options-put-surface": token.colorBgContainer,
      "--options-put-border": token.colorBorderSecondary,
      "--options-put-text": token.colorText,
      "--options-put-secondary": token.colorTextSecondary,
      "--options-put-bg-subtle": token.colorFillAlter,
      "--options-put-success": token.colorSuccess,
      "--options-put-warning": token.colorWarning,
      "--options-put-error": token.colorError,
      "--options-put-info": token.colorInfo
    } as CSSProperties;
    const paramCardStyle: CSSProperties = {
      marginTop: 8,
      borderColor: token.colorBorderSecondary,
      background: token.colorBgContainer
    };
    return { modalPalette, paramCardStyle };
  }, [token]);
}

function summarizeRuleParams(rule: OptionsAlertRuleRecord): string {
  switch (rule.rule_type) {
    case "regime_shift": {
      const p = rule.params as RegimeShiftRuleParams;
      const parts: string[] = [];
      if (p.target_regimes?.length) {
        parts.push(`档位 ${p.target_regimes.map((item) => REGIME_TARGET_SHORT[item] ?? item).join("/")}`);
      }
      if (p.min_ivr_pct != null) parts.push(`IVR ≥ ${formatDecimalStr(p.min_ivr_pct, 1)}%`);
      if (p.max_ivr_pct != null) parts.push(`IVR ≤ ${formatDecimalStr(p.max_ivr_pct, 1)}%`);
      if (p.trigger_on_change_only) parts.push("仅切换触发");
      return parts.join(" · ") || "体制条件";
    }
    case "sell_put": {
      const p = rule.params as SellPutRuleParams;
      const parts = [
        `净年化 ≥ ${formatDecimalPercent(p.min_net_apr_pct, 2)}`,
        `DTE ${formatDecimalStr(p.min_dte_days, 1)}-${formatDecimalStr(p.max_dte_days, 1)}天`,
        `|Δ| ${formatDecimalStr(p.min_abs_delta, 2)}-${formatDecimalStr(p.max_abs_delta, 2)}`,
        `点差 ≤ ${formatDecimalPercent(p.max_spread_pct, 2)}`
      ];
      if (parseDecimalStr(p.target_buy_price) !== null) {
        parts.push(`目标价 ≤ ${formatDecimalStr(p.target_buy_price, 2)}`);
      }
      return parts.join(" · ");
    }
    case "sell_call": {
      const p = rule.params as SellCallRuleParams;
      const parts = [
        `净年化 ≥ ${formatDecimalPercent(p.min_net_apr_pct, 2)}`,
        `DTE ${formatDecimalStr(p.min_dte_days, 1)}-${formatDecimalStr(p.max_dte_days, 1)}天`,
        `|Δ| ${formatDecimalStr(p.min_abs_delta, 2)}-${formatDecimalStr(p.max_abs_delta, 2)}`,
        `备兑 ${formatDecimalStr(p.holding_coin_qty, 4)} 币`
      ];
      if (parseDecimalStr(p.holding_cost_usd) !== null) {
        parts.push(`成本 ${formatDecimalStr(p.holding_cost_usd, 2)}`);
      }
      return parts.join(" · ");
    }
    case "arb_cross": {
      const p = rule.params as ArbCrossRuleParams;
      const dirLabel = p.direction === "sell_binance_buy_okx"
        ? "卖BN买OKX"
        : p.direction === "sell_okx_buy_binance"
          ? "卖OKX买BN"
          : "双向";
      return [
        dirLabel,
        p.side ? p.side : "PUT/CALL",
        `锁汇净边际 ≥ ${formatDecimalStr(p.min_spot_hedged_edge_usd, 2)} USD`,
        `原币敞口 ≤ ${formatDecimalStr(p.max_coin_exposure, 3)}`
      ].join(" · ");
    }
    case "arb_parity": {
      const p = rule.params as ArbParityRuleParams;
      const parts: string[] = [];
      if (parseDecimalStr(p.min_basis_net_apr_pct) !== null) {
        parts.push(`基差净年化 ≥ ${formatDecimalPercent(p.min_basis_net_apr_pct, 2)}`);
      }
      if (p.min_combined_ref_apr_pct != null) {
        parts.push(`综合年化 ≥ ${formatDecimalPercent(p.min_combined_ref_apr_pct, 2)}`);
      }
      parts.push(p.match_mode === "any" ? "任一满足" : "全部满足");
      parts.push(`偏离 ≤ ${formatDecimalPercent(p.max_moneyness_pct, 2)}`);
      return parts.join(" · ");
    }
    case "arb_calendar": {
      const p = rule.params as ArbCalendarRuleParams;
      const parts = [
        p.side ? p.side : "PUT/CALL",
        `IV 差 ≥ ${formatDecimalStr(p.min_iv_spread_pts * 100, 1)}pp`,
        `近 ${formatDecimalStr(p.near_min_dte_days, 0)}-${formatDecimalStr(p.near_max_dte_days, 0)}天 / 远 ${formatDecimalStr(p.far_min_dte_days, 0)}-${formatDecimalStr(p.far_max_dte_days, 0)}天`
      ];
      if (p.require_entry_credit) parts.push("仅收款入场");
      if (parseDecimalStr(p.min_vol_crush_dn5_usd) !== null) {
        parts.push(`-5pp ≥ ${formatDecimalStr(p.min_vol_crush_dn5_usd, 1)} USD`);
      }
      return parts.join(" · ");
    }
  }
}

const RULE_DECIMAL_KEYS = new Set([
  "target_buy_price", "min_net_apr_pct", "max_spread_pct", "capital_usdt",
  "holding_cost_usd", "holding_coin_qty", "min_spot_hedged_edge_usd",
  "max_coin_exposure", "min_basis_net_apr_pct", "max_moneyness_pct",
  "min_vol_crush_dn5_usd"
]);

function defaultRuleParams(ruleType: RuleType): Record<string, unknown> {
  switch (ruleType) {
    case "regime_shift":
      return {
        target_regimes: ["rich", "extreme_rich"],
        min_ivr_pct: null,
        max_ivr_pct: null,
        trigger_on_change_only: false
      };
    case "sell_put":
      return {
        target_buy_price: null,
        min_net_apr_pct: "15",
        min_dte_days: 5,
        max_dte_days: 45,
        min_abs_delta: 0.1,
        max_abs_delta: 0.35,
        max_spread_pct: "8",
        otm_only: true,
        capital_usdt: "50000"
      };
    case "sell_call":
      return {
        holding_cost_usd: null,
        min_net_apr_pct: "12",
        min_dte_days: 5,
        max_dte_days: 45,
        min_abs_delta: 0.1,
        max_abs_delta: 0.35,
        max_spread_pct: "8",
        otm_only: true,
        holding_coin_qty: "1"
      };
    case "arb_cross":
      return {
        side: null,
        direction: "both",
        min_spot_hedged_edge_usd: "10",
        max_coin_exposure: "0.25",
        max_abs_delta: 0.65,
        max_spread_pct: "15",
        min_dte_days: 1,
        max_dte_days: 180
      };
    case "arb_parity":
      return {
        min_basis_net_apr_pct: "5",
        min_combined_ref_apr_pct: null,
        match_mode: "all",
        min_dte_days: 1,
        max_dte_days: 180,
        max_moneyness_pct: "12",
        max_spread_pct: "10"
      };
    case "arb_calendar":
      return {
        side: null,
        min_iv_spread_pts: 0.05,
        require_entry_credit: false,
        min_vol_crush_dn5_usd: null,
        near_min_dte_days: 2,
        near_max_dte_days: 21,
        far_min_dte_days: 14,
        far_max_dte_days: 90,
        min_dte_gap_days: 7,
        max_moneyness_pct: "15",
        max_spread_pct: "12"
      };
  }
}

function hydrateRuleFormParams(rule: OptionsAlertRuleRecord): Record<string, unknown> {
  const base = defaultRuleParams(rule.rule_type);
  const raw = rule.params as unknown as Record<string, unknown>;
  const out: Record<string, unknown> = { ...base };
  for (const key of Object.keys(base)) {
    const val = raw[key];
    if (val === undefined) continue;
    if (RULE_DECIMAL_KEYS.has(key)) {
      // 全程保留原始 DecimalStr 字符串，绝不转 JS number 丢失精度或产生科学计数法。
      out[key] = keepOriginalDecimalStr(val);
    } else {
      out[key] = val;
    }
  }
  return out;
}

function buildRuleParamsPayload(
  ruleType: RuleType,
  values: Record<string, unknown>
): { params?: RuleParamsInput; error?: string } {
  const num = (key: string): number | null => {
    const raw = values[key];
    if (raw === null || raw === undefined || raw === "") return null;
    const parsed = Number(raw);
    return Number.isFinite(parsed) ? parsed : null;
  };
  const checkDec = (key: string, options: DecimalValidationOptions) =>
    validatePlainDecimalField(values[key], options);

  switch (ruleType) {
    case "regime_shift": {
      const targetRegimes = Array.isArray(values.target_regimes) ? (values.target_regimes as RegimeTarget[]) : [];
      const minIvr = num("min_ivr_pct");
      const maxIvr = num("max_ivr_pct");
      if (targetRegimes.length === 0 && minIvr === null && maxIvr === null) {
        return { error: "请至少设置目标档位、最低 IVR 或最高 IVR 中的一项。" };
      }
      if (minIvr !== null && maxIvr !== null && minIvr > maxIvr) {
        return { error: "最低 IVR 不能大于最高 IVR。" };
      }
      return {
        params: {
          target_regimes: targetRegimes,
          min_ivr_pct: minIvr,
          max_ivr_pct: maxIvr,
          trigger_on_change_only: Boolean(values.trigger_on_change_only)
        }
      };
    }
    case "sell_put": {
      const targetBuy = checkDec("target_buy_price", { label: "目标接货价", strictPositive: true });
      if (!targetBuy.ok) return { error: targetBuy.error };
      const minNetApr = checkDec("min_net_apr_pct", { label: "最低净年化", required: true, min: "0", max: "10000" });
      if (!minNetApr.ok || minNetApr.value === null) return { error: minNetApr.ok ? "请填写最低净年化。" : minNetApr.error };
      const maxSpread = checkDec("max_spread_pct", { label: "最大点差", required: true, min: "0", max: "100" });
      if (!maxSpread.ok || maxSpread.value === null) return { error: maxSpread.ok ? "请填写最大点差。" : maxSpread.error };
      const capital = checkDec("capital_usdt", { label: "抄底资金", required: true, strictPositive: true });
      if (!capital.ok || capital.value === null) return { error: capital.ok ? "请填写抄底资金。" : capital.error };

      const minDte = num("min_dte_days") ?? 5;
      const maxDte = num("max_dte_days") ?? 45;
      const minDelta = num("min_abs_delta") ?? 0.1;
      const maxDelta = num("max_abs_delta") ?? 0.35;
      if (minDte > maxDte) return { error: "期限下限不能大于上限。" };
      if (minDelta > maxDelta) return { error: "|Delta| 下限不能大于上限。" };
      return {
        params: {
          target_buy_price: targetBuy.value,
          min_net_apr_pct: minNetApr.value,
          min_dte_days: minDte,
          max_dte_days: maxDte,
          min_abs_delta: minDelta,
          max_abs_delta: maxDelta,
          max_spread_pct: maxSpread.value,
          otm_only: values.otm_only !== false,
          capital_usdt: capital.value
        }
      };
    }
    case "sell_call": {
      const holdingCost = checkDec("holding_cost_usd", { label: "持仓成本价", strictPositive: true });
      if (!holdingCost.ok) return { error: holdingCost.error };
      const minNetApr = checkDec("min_net_apr_pct", { label: "最低净年化", required: true, min: "0", max: "10000" });
      if (!minNetApr.ok || minNetApr.value === null) return { error: minNetApr.ok ? "请填写最低净年化。" : minNetApr.error };
      const maxSpread = checkDec("max_spread_pct", { label: "最大点差", required: true, min: "0", max: "100" });
      if (!maxSpread.ok || maxSpread.value === null) return { error: maxSpread.ok ? "请填写最大点差。" : maxSpread.error };
      const holdingQty = checkDec("holding_coin_qty", { label: "备兑持币数", required: true, strictPositive: true });
      if (!holdingQty.ok || holdingQty.value === null) return { error: holdingQty.ok ? "请填写备兑持币数。" : holdingQty.error };

      const minDte = num("min_dte_days") ?? 5;
      const maxDte = num("max_dte_days") ?? 45;
      const minDelta = num("min_abs_delta") ?? 0.1;
      const maxDelta = num("max_abs_delta") ?? 0.35;
      if (minDte > maxDte) return { error: "期限下限不能大于上限。" };
      if (minDelta > maxDelta) return { error: "|Delta| 下限不能大于上限。" };
      return {
        params: {
          holding_cost_usd: holdingCost.value,
          min_net_apr_pct: minNetApr.value,
          min_dte_days: minDte,
          max_dte_days: maxDte,
          min_abs_delta: minDelta,
          max_abs_delta: maxDelta,
          max_spread_pct: maxSpread.value,
          otm_only: values.otm_only !== false,
          holding_coin_qty: holdingQty.value
        }
      };
    }
    case "arb_cross": {
      const minEdge = checkDec("min_spot_hedged_edge_usd", { label: "最低锁汇净边际", required: true, strictPositive: true, max: "100000" });
      if (!minEdge.ok || minEdge.value === null) return { error: minEdge.ok ? "请填写最低锁汇净边际。" : minEdge.error };
      const maxExposure = checkDec("max_coin_exposure", { label: "最大原币敞口", required: true, min: "0", max: "10" });
      if (!maxExposure.ok || maxExposure.value === null) return { error: maxExposure.ok ? "请填写最大原币敞口。" : maxExposure.error };
      const maxSpread = checkDec("max_spread_pct", { label: "最大点差", required: true, min: "0", max: "100" });
      if (!maxSpread.ok || maxSpread.value === null) return { error: maxSpread.ok ? "请填写最大点差。" : maxSpread.error };

      const minDte = num("min_dte_days") ?? 1;
      const maxDte = num("max_dte_days") ?? 180;
      if (minDte > maxDte) return { error: "期限下限不能大于上限。" };
      return {
        params: {
          side: (values.side as OptionSide | null) || null,
          direction: (values.direction as ArbCrossRuleParams["direction"]) || "both",
          min_spot_hedged_edge_usd: minEdge.value,
          max_coin_exposure: maxExposure.value,
          max_abs_delta: num("max_abs_delta") ?? 0.65,
          max_spread_pct: maxSpread.value,
          min_dte_days: minDte,
          max_dte_days: maxDte
        }
      };
    }
    case "arb_parity": {
      const minBasis = checkDec("min_basis_net_apr_pct", { label: "最低基差净年化", min: "-100", max: "1000" });
      if (!minBasis.ok) return { error: minBasis.error };
      const maxMoneyness = checkDec("max_moneyness_pct", { label: "最大价内外偏离", required: true, min: "0.1", max: "50" });
      if (!maxMoneyness.ok || maxMoneyness.value === null) return { error: maxMoneyness.ok ? "请填写最大价内外偏离。" : maxMoneyness.error };
      const maxSpread = checkDec("max_spread_pct", { label: "最大点差", required: true, min: "0", max: "100" });
      if (!maxSpread.ok || maxSpread.value === null) return { error: maxSpread.ok ? "请填写最大点差。" : maxSpread.error };

      const minCombined = num("min_combined_ref_apr_pct");
      const minDte = num("min_dte_days") ?? 1;
      const maxDte = num("max_dte_days") ?? 180;
      if (minBasis.value === null && minCombined === null) {
        return { error: "基差净年化与综合参考年化至少需要填写一个门槛。" };
      }
      if (minDte > maxDte) return { error: "期限下限不能大于上限。" };
      return {
        params: {
          min_basis_net_apr_pct: minBasis.value,
          min_combined_ref_apr_pct: minCombined,
          match_mode: (values.match_mode as "all" | "any") || "all",
          min_dte_days: minDte,
          max_dte_days: maxDte,
          max_moneyness_pct: maxMoneyness.value,
          max_spread_pct: maxSpread.value
        }
      };
    }
    case "arb_calendar": {
      const minVolCrush = checkDec("min_vol_crush_dn5_usd", { label: "Vol Crush -5pp 最低盈亏", min: "-100000", max: "100000" });
      if (!minVolCrush.ok) return { error: minVolCrush.error };
      const maxMoneyness = checkDec("max_moneyness_pct", { label: "最大偏离度", required: true, min: "0.1", max: "50" });
      if (!maxMoneyness.ok || maxMoneyness.value === null) return { error: maxMoneyness.ok ? "请填写最大偏离度。" : maxMoneyness.error };
      const maxSpread = checkDec("max_spread_pct", { label: "最大点差", required: true, min: "0", max: "100" });
      if (!maxSpread.ok || maxSpread.value === null) return { error: maxSpread.ok ? "请填写最大点差。" : maxSpread.error };

      const nearMin = num("near_min_dte_days") ?? 2;
      const nearMax = num("near_max_dte_days") ?? 21;
      const farMin = num("far_min_dte_days") ?? 14;
      const farMax = num("far_max_dte_days") ?? 90;
      const minGap = num("min_dte_gap_days") ?? 7;
      if (nearMin > nearMax) return { error: "近月期限下限不能大于上限。" };
      if (farMin > farMax) return { error: "远月期限下限不能大于上限。" };
      if (farMax - nearMin < minGap) return { error: "远月期限上限与近月期限下限之差不能小于最小期限间隔。" };
      return {
        params: {
          side: (values.side as OptionSide | null) || null,
          min_iv_spread_pts: num("min_iv_spread_pts") ?? 0.05,
          require_entry_credit: Boolean(values.require_entry_credit),
          min_vol_crush_dn5_usd: minVolCrush.value,
          near_min_dte_days: nearMin,
          near_max_dte_days: nearMax,
          far_min_dte_days: farMin,
          far_max_dte_days: farMax,
          min_dte_gap_days: minGap,
          max_moneyness_pct: maxMoneyness.value,
          max_spread_pct: maxSpread.value
        }
      };
    }
  }
}

function MonitorSettingsModal({
  initialSettings,
  getLifecycleSignal,
  isActiveRef,
  onClose,
  onSaved
}: {
  initialSettings: OptionsMonitorSettings;
  getLifecycleSignal: () => AbortSignal;
  isActiveRef: MutableRefObject<boolean>;
  onClose: () => void;
  onSaved: (saved: OptionsMonitorSettings) => void;
}) {
  const { modalPalette } = useModalThemeStyles();
  const [form] = Form.useForm<OptionsMonitorSettings>();
  const [saving, setSaving] = useState(false);
  const [submitError, setSubmitError] = useState<string | null>(null);
  const submitLockRef = useRef(false);
  const mountedRef = useRef(true);
  const activeCtrlRef = useRef<AbortController | null>(null);
  const quietEnabled = Form.useWatch("quiet_hours_enabled", form);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      activeCtrlRef.current?.abort();
      activeCtrlRef.current = null;
    };
  }, []);

  const handleOk = async () => {
    const lifecycleSignal = getLifecycleSignal();
    if (submitLockRef.current || lifecycleSignal.aborted || !isActiveRef.current) return;
    submitLockRef.current = true;
    setSaving(true);
    setSubmitError(null);
    const { controller, cleanup } = createLinkedAbortController(lifecycleSignal);
    activeCtrlRef.current = controller;
    try {
      const values = await form.validateFields();
      if (controller.signal.aborted || !mountedRef.current || !isActiveRef.current) return;
      if (values.quiet_hours_enabled && values.quiet_start_hour_utc8 === values.quiet_end_hour_utc8) {
        setSubmitError("静默起止小时不能相同（UTC+8 左闭右开区间）。");
        return;
      }
      const saved = await updateOptionsMonitorSettings(values, controller.signal);
      if (controller.signal.aborted || !mountedRef.current || !isActiveRef.current) return;
      onSaved(saved);
    } catch (cause) {
      if (controller.signal.aborted || isAbortError(cause) || !mountedRef.current || !isActiveRef.current) return;
      if (cause && typeof cause === "object" && "errorFields" in cause) return;
      setSubmitError(errorMessage(cause, "保存监控设置失败"));
    } finally {
      cleanup();
      if (activeCtrlRef.current === controller) {
        activeCtrlRef.current = null;
      }
      submitLockRef.current = false;
      if (mountedRef.current) {
        setSaving(false);
      }
    }
  };

  return (
    <Modal
      open
      title="期权监控全局设置"
      okText="保存设置"
      cancelText="取消"
      confirmLoading={saving}
      onOk={() => void handleOk()}
      onCancel={onClose}
      width={620}
      styles={{ content: modalPalette }}
    >
      <Form<OptionsMonitorSettings>
        form={form}
        layout="vertical"
        initialValues={initialSettings}
      >
        {submitError && <Alert type="error" showIcon message={submitError} className="options-monitor-modal-alert" />}
        <div className="options-monitor-form-grid">
          <Form.Item name="enabled" label="启用期权雷达监控" valuePropName="checked">
            <Switch />
          </Form.Item>
          <Form.Item name="record_mobile" label="实发同步记录手机通知" valuePropName="checked" extra="仅飞书真实推送生效，纯影子与静默期间不推送">
            <Switch />
          </Form.Item>
          <Form.Item
            name="poll_interval_seconds"
            label="轮询间隔（秒，30-600）"
            rules={[{ required: true, message: "请填写轮询间隔" }]}
          >
            <InputNumber min={30} max={600} step={10} precision={0} style={{ width: "100%" }} />
          </Form.Item>
          <Form.Item
            name="default_cooldown_minutes"
            label="默认冷却（分钟，5-1440）"
            rules={[{ required: true, message: "请填写默认冷却" }]}
          >
            <InputNumber min={5} max={1440} step={5} precision={0} style={{ width: "100%" }} />
          </Form.Item>
          <Form.Item
            name="max_notifications_per_cycle"
            label="每轮飞书发送上限（1-20）"
            rules={[{ required: true, message: "请填写每轮上限" }]}
          >
            <InputNumber min={1} max={20} step={1} precision={0} style={{ width: "100%" }} />
          </Form.Item>
          <Form.Item
            name="retention_days"
            label="事件保留天数（7-90）"
            rules={[{ required: true, message: "请填写保留天数" }]}
          >
            <InputNumber min={7} max={90} step={1} precision={0} style={{ width: "100%" }} />
          </Form.Item>
        </div>

        <div className="options-monitor-form-grid">
          <Form.Item name="quiet_hours_enabled" label="启用 UTC+8 静默时段" valuePropName="checked">
            <Switch />
          </Form.Item>
          <Form.Item name="quiet_allow_critical" label="critical 级别穿透静默" valuePropName="checked">
            <Switch disabled={!quietEnabled} />
          </Form.Item>
          <Form.Item
            name="quiet_start_hour_utc8"
            label="静默开始小时（UTC+8，0-23）"
            rules={[{ required: true, message: "请填写静默开始小时" }]}
          >
            <InputNumber min={0} max={23} precision={0} disabled={!quietEnabled} style={{ width: "100%" }} />
          </Form.Item>
          <Form.Item
            name="quiet_end_hour_utc8"
            label="静默结束小时（UTC+8，0-23）"
            rules={[{ required: true, message: "请填写静默结束小时" }]}
          >
            <InputNumber min={0} max={23} precision={0} disabled={!quietEnabled} style={{ width: "100%" }} />
          </Form.Item>
        </div>
        <Alert
          type="info"
          showIcon
          message="安全约束：飞书 Webhook 仅由服务端环境变量管理，前端不提供也不保存 Webhook 地址。"
        />
      </Form>
    </Modal>
  );
}

interface RuleFormValues extends Record<string, unknown> {
  name: string;
  rule_type: RuleType;
  exchange: RuleExchange;
  underlying: MonitorUnderlying;
  enabled: boolean;
  cooldown_minutes: number;
  confirm_hits: number;
}

function RuleEditorModal({
  editingRule,
  conflictNotice,
  defaultExchange,
  defaultUnderlying,
  defaultCooldownMinutes,
  getLifecycleSignal,
  isActiveRef,
  onClose,
  onSaved,
  onConflictRefresh
}: {
  editingRule: OptionsAlertRuleRecord | null;
  conflictNotice?: string | null;
  defaultExchange: RadarExchange;
  defaultUnderlying: RadarUnderlying;
  defaultCooldownMinutes: number;
  getLifecycleSignal: () => AbortSignal;
  isActiveRef: MutableRefObject<boolean>;
  onClose: () => void;
  onSaved: () => void;
  onConflictRefresh: (ruleId: string) => Promise<void>;
}) {
  const { modalPalette, paramCardStyle } = useModalThemeStyles();
  const [form] = Form.useForm<RuleFormValues>();
  const [saving, setSaving] = useState(false);
  const [submitError, setSubmitError] = useState<string | null>(null);
  const submitLockRef = useRef(false);
  const mountedRef = useRef(true);
  const activeCtrlRef = useRef<AbortController | null>(null);
  const initialRuleType: RuleType = editingRule?.rule_type ?? "sell_put";
  const [selectedType, setSelectedType] = useState<RuleType>(initialRuleType);
  const isBothLocked = BOTH_EXCHANGE_RULE_TYPES.has(selectedType);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      activeCtrlRef.current?.abort();
      activeCtrlRef.current = null;
    };
  }, []);

  const initialValues = useMemo<RuleFormValues>(() => {
    if (editingRule) {
      return {
        name: editingRule.name,
        rule_type: editingRule.rule_type,
        exchange: editingRule.exchange,
        underlying: editingRule.underlying,
        enabled: editingRule.enabled,
        cooldown_minutes: editingRule.cooldown_minutes,
        confirm_hits: editingRule.confirm_hits,
        ...hydrateRuleFormParams(editingRule)
      };
    }
    return {
      name: "",
      rule_type: "sell_put",
      exchange: defaultExchange,
      underlying: defaultUnderlying,
      enabled: true,
      cooldown_minutes: defaultCooldownMinutes,
      confirm_hits: 2,
      ...defaultRuleParams("sell_put")
    };
  }, [defaultCooldownMinutes, defaultExchange, defaultUnderlying, editingRule]);

  const handleRuleTypeChange = (nextType: RuleType) => {
    setSelectedType(nextType);
    setSubmitError(null);
    const currentExchange = form.getFieldValue("exchange") as RuleExchange | undefined;
    const nextExchange: RuleExchange = BOTH_EXCHANGE_RULE_TYPES.has(nextType)
      ? "both"
      : currentExchange === "binance" || currentExchange === "okx"
        ? currentExchange
        : defaultExchange;
    form.setFieldsValue({
      rule_type: nextType,
      exchange: nextExchange,
      ...defaultRuleParams(nextType)
    });
  };

  const handleOk = async () => {
    const lifecycleSignal = getLifecycleSignal();
    if (submitLockRef.current || lifecycleSignal.aborted || !isActiveRef.current) return;
    submitLockRef.current = true;
    setSaving(true);
    setSubmitError(null);
    const { controller, cleanup } = createLinkedAbortController(lifecycleSignal);
    activeCtrlRef.current = controller;
    try {
      const values = await form.validateFields();
      if (controller.signal.aborted || !mountedRef.current || !isActiveRef.current) return;
      const ruleType = editingRule ? editingRule.rule_type : (values.rule_type ?? selectedType);
      const { params, error } = buildRuleParamsPayload(ruleType, values);
      if (error || !params) {
        setSubmitError(error ?? "规则参数校验失败");
        return;
      }
      const exchange: RuleExchange = BOTH_EXCHANGE_RULE_TYPES.has(ruleType)
        ? "both"
        : (values.exchange === "okx" ? "okx" : "binance");
      if (editingRule) {
        await updateOptionsMonitorRule(
          editingRule.id,
          {
            expected_revision: editingRule.revision,
            name: values.name.trim(),
            enabled: Boolean(values.enabled),
            exchange,
            underlying: values.underlying,
            cooldown_minutes: values.cooldown_minutes,
            confirm_hits: values.confirm_hits,
            params
          },
          controller.signal
        );
      } else {
        const payload: OptionsAlertRuleCreate = {
          name: values.name.trim(),
          rule_type: ruleType,
          enabled: Boolean(values.enabled),
          exchange,
          underlying: values.underlying,
          cooldown_minutes: values.cooldown_minutes,
          confirm_hits: values.confirm_hits,
          params
        };
        await createOptionsMonitorRule(payload, controller.signal);
      }
      if (controller.signal.aborted || !mountedRef.current || !isActiveRef.current) return;
      onSaved();
    } catch (cause) {
      if (controller.signal.aborted || isAbortError(cause) || !mountedRef.current || !isActiveRef.current) return;
      if (cause && typeof cause === "object" && "errorFields" in cause) return;
      if (isConflictError(cause) && editingRule) {
        await onConflictRefresh(editingRule.id);
      } else {
        setSubmitError(errorMessage(cause, editingRule ? "更新监控规则失败" : "创建监控规则失败"));
      }
    } finally {
      cleanup();
      if (activeCtrlRef.current === controller) {
        activeCtrlRef.current = null;
      }
      submitLockRef.current = false;
      if (mountedRef.current) {
        setSaving(false);
      }
    }
  };

  return (
    <Modal
      open
      title={editingRule ? "编辑监控规则" : "新建监控规则"}
      okText={editingRule ? "保存规则" : "创建规则"}
      cancelText="取消"
      confirmLoading={saving}
      onOk={() => void handleOk()}
      onCancel={onClose}
      width={680}
      styles={{ content: modalPalette }}
    >
      <Form<RuleFormValues> form={form} layout="vertical" initialValues={initialValues}>
        {conflictNotice && <Alert type="warning" showIcon message={conflictNotice} className="options-monitor-modal-alert" />}
        {submitError && <Alert type="error" showIcon message={submitError} className="options-monitor-modal-alert" />}
        <div className="options-monitor-form-grid">
          <Form.Item
            name="name"
            label="规则名称"
            rules={[{ required: true, whitespace: true, message: "请输入规则名称" }]}
          >
            <Input maxLength={80} placeholder="例如：BTC 卖 Put 高息提醒" />
          </Form.Item>
          <Form.Item name="rule_type" label="策略类型" rules={[{ required: true }]}>
            <Select
              disabled={Boolean(editingRule)}
              onChange={handleRuleTypeChange}
              options={(Object.keys(RULE_TYPE_LABELS) as RuleType[]).map((key) => ({
                value: key,
                label: RULE_TYPE_LABELS[key]
              }))}
            />
          </Form.Item>
          <Form.Item
            name="exchange"
            label="交易所范围"
            extra={isBothLocked ? "该策略类型固定覆盖双所（both）" : "单所监控"}
            rules={[{ required: true }]}
          >
            <Select
              disabled={isBothLocked}
              options={
                isBothLocked
                  ? [{ value: "both", label: "双所 (both)" }]
                  : [
                    { value: "binance", label: "Binance" },
                    { value: "okx", label: "OKX" }
                  ]
              }
            />
          </Form.Item>
          <Form.Item name="underlying" label="标的" rules={[{ required: true }]}>
            <Select
              options={[
                { value: "BTC", label: "BTC" },
                { value: "ETH", label: "ETH" }
              ]}
            />
          </Form.Item>
          <Form.Item name="confirm_hits" label="连续确认次数（1-10）" rules={[{ required: true }]}>
            <InputNumber min={1} max={10} precision={0} style={{ width: "100%" }} />
          </Form.Item>
          <Form.Item name="cooldown_minutes" label="冷却时间（分钟，5-1440）" rules={[{ required: true }]}>
            <InputNumber min={5} max={1440} precision={0} style={{ width: "100%" }} />
          </Form.Item>
          <Form.Item name="enabled" label="立即启用" valuePropName="checked">
            <Switch />
          </Form.Item>
        </div>

        <Card
          size="small"
          title={`策略参数 · ${RULE_TYPE_LABELS[selectedType]}`}
          className="options-monitor-param-card"
          style={paramCardStyle}
        >
          {selectedType === "regime_shift" && (
            <div className="options-monitor-form-grid">
              <Form.Item name="target_regimes" label="目标波动率档位" className="options-monitor-form-span2">
                <Select mode="multiple" allowClear placeholder="可多选目标档位" options={REGIME_TARGET_OPTIONS} />
              </Form.Item>
              <Form.Item name="min_ivr_pct" label="最低 IVR（%，可选）">
                <InputNumber min={0} max={100} step={1} style={{ width: "100%" }} />
              </Form.Item>
              <Form.Item name="max_ivr_pct" label="最高 IVR（%，可选）">
                <InputNumber min={0} max={100} step={1} style={{ width: "100%" }} />
              </Form.Item>
              <Form.Item name="trigger_on_change_only" label="仅档位切换时触发" valuePropName="checked">
                <Switch />
              </Form.Item>
            </div>
          )}

          {selectedType === "sell_put" && (
            <div className="options-monitor-form-grid">
              <Form.Item
                name="min_net_apr_pct"
                label="最低净年化（%）"
                rules={[makeDecimalFormRule({ label: "最低净年化", required: true, min: "0", max: "10000" })]}
              >
                <InputNumber<string> stringMode min="0" max="10000" step="1" style={{ width: "100%" }} />
              </Form.Item>
              <Form.Item
                name="target_buy_price"
                label="目标接货价（USD，可选）"
                rules={[makeDecimalFormRule({ label: "目标接货价", strictPositive: true })]}
              >
                <InputNumber<string> stringMode min="0.00000001" step="100" style={{ width: "100%" }} />
              </Form.Item>
              <Form.Item name="min_dte_days" label="最短 DTE（天）" rules={[{ required: true }]}>
                <InputNumber min={0} max={3650} step={1} style={{ width: "100%" }} />
              </Form.Item>
              <Form.Item name="max_dte_days" label="最长 DTE（天）" rules={[{ required: true }]}>
                <InputNumber min={1} max={3650} step={1} style={{ width: "100%" }} />
              </Form.Item>
              <Form.Item name="min_abs_delta" label="|Delta| 下限" rules={[{ required: true }]}>
                <InputNumber min={0} max={1} step={0.01} style={{ width: "100%" }} />
              </Form.Item>
              <Form.Item name="max_abs_delta" label="|Delta| 上限" rules={[{ required: true }]}>
                <InputNumber min={0} max={1} step={0.01} style={{ width: "100%" }} />
              </Form.Item>
              <Form.Item
                name="max_spread_pct"
                label="最大点差（%）"
                rules={[makeDecimalFormRule({ label: "最大点差", required: true, min: "0", max: "100" })]}
              >
                <InputNumber<string> stringMode min="0" max="100" step="1" style={{ width: "100%" }} />
              </Form.Item>
              <Form.Item
                name="capital_usdt"
                label="抄底资金（USDT）"
                rules={[makeDecimalFormRule({ label: "抄底资金", required: true, strictPositive: true })]}
              >
                <InputNumber<string> stringMode min="1" step="1000" style={{ width: "100%" }} />
              </Form.Item>
              <Form.Item name="otm_only" label="仅虚值 Put" valuePropName="checked">
                <Switch />
              </Form.Item>
            </div>
          )}

          {selectedType === "sell_call" && (
            <div className="options-monitor-form-grid">
              <Form.Item
                name="min_net_apr_pct"
                label="最低净年化（%）"
                rules={[makeDecimalFormRule({ label: "最低净年化", required: true, min: "0", max: "10000" })]}
              >
                <InputNumber<string> stringMode min="0" max="10000" step="1" style={{ width: "100%" }} />
              </Form.Item>
              <Form.Item
                name="holding_cost_usd"
                label="持仓成本价（USD，可选）"
                rules={[makeDecimalFormRule({ label: "持仓成本价", strictPositive: true })]}
              >
                <InputNumber<string> stringMode min="0.00000001" step="100" style={{ width: "100%" }} />
              </Form.Item>
              <Form.Item
                name="holding_coin_qty"
                label="备兑持币数"
                rules={[makeDecimalFormRule({ label: "备兑持币数", required: true, strictPositive: true })]}
              >
                <InputNumber<string> stringMode min="0.00000001" step="1" style={{ width: "100%" }} />
              </Form.Item>
              <Form.Item
                name="max_spread_pct"
                label="最大点差（%）"
                rules={[makeDecimalFormRule({ label: "最大点差", required: true, min: "0", max: "100" })]}
              >
                <InputNumber<string> stringMode min="0" max="100" step="1" style={{ width: "100%" }} />
              </Form.Item>
              <Form.Item name="min_dte_days" label="最短 DTE（天）" rules={[{ required: true }]}>
                <InputNumber min={0} max={3650} step={1} style={{ width: "100%" }} />
              </Form.Item>
              <Form.Item name="max_dte_days" label="最长 DTE（天）" rules={[{ required: true }]}>
                <InputNumber min={1} max={3650} step={1} style={{ width: "100%" }} />
              </Form.Item>
              <Form.Item name="min_abs_delta" label="|Delta| 下限" rules={[{ required: true }]}>
                <InputNumber min={0} max={1} step={0.01} style={{ width: "100%" }} />
              </Form.Item>
              <Form.Item name="max_abs_delta" label="|Delta| 上限" rules={[{ required: true }]}>
                <InputNumber min={0} max={1} step={0.01} style={{ width: "100%" }} />
              </Form.Item>
              <Form.Item name="otm_only" label="仅虚值 Call" valuePropName="checked">
                <Switch />
              </Form.Item>
            </div>
          )}

          {selectedType === "arb_cross" && (
            <div className="options-monitor-form-grid">
              <Form.Item name="direction" label="套利方向" rules={[{ required: true }]}>
                <Select
                  options={[
                    { value: "both", label: "双向监控" },
                    { value: "sell_binance_buy_okx", label: "卖 Binance / 买 OKX" },
                    { value: "sell_okx_buy_binance", label: "卖 OKX / 买 Binance" }
                  ]}
                />
              </Form.Item>
              <Form.Item name="side" label="合约类型（可选）">
                <Select
                  allowClear
                  placeholder="PUT 与 CALL 均监控"
                  options={[
                    { value: "PUT", label: "仅 PUT" },
                    { value: "CALL", label: "仅 CALL" }
                  ]}
                />
              </Form.Item>
              <Form.Item
                name="min_spot_hedged_edge_usd"
                label="最低锁汇净边际（USD）"
                rules={[makeDecimalFormRule({ label: "最低锁汇净边际", required: true, strictPositive: true, max: "100000" })]}
              >
                <InputNumber<string> stringMode min="0.00000001" max="100000" step="5" style={{ width: "100%" }} />
              </Form.Item>
              <Form.Item
                name="max_coin_exposure"
                label="最大原币敞口"
                rules={[makeDecimalFormRule({ label: "最大原币敞口", required: true, min: "0", max: "10" })]}
              >
                <InputNumber<string> stringMode min="0" max="10" step="1" style={{ width: "100%" }} />
              </Form.Item>
              <Form.Item name="max_abs_delta" label="最大 |Delta|" rules={[{ required: true }]}>
                <InputNumber min={0.01} max={1} step={0.05} style={{ width: "100%" }} />
              </Form.Item>
              <Form.Item
                name="max_spread_pct"
                label="最大点差（%）"
                rules={[makeDecimalFormRule({ label: "最大点差", required: true, min: "0", max: "100" })]}
              >
                <InputNumber<string> stringMode min="0" max="100" step="1" style={{ width: "100%" }} />
              </Form.Item>
              <Form.Item name="min_dte_days" label="最短 DTE（天）" rules={[{ required: true }]}>
                <InputNumber min={0} max={3650} step={1} style={{ width: "100%" }} />
              </Form.Item>
              <Form.Item name="max_dte_days" label="最长 DTE（天）" rules={[{ required: true }]}>
                <InputNumber min={1} max={3650} step={1} style={{ width: "100%" }} />
              </Form.Item>
            </div>
          )}

          {selectedType === "arb_parity" && (
            <div className="options-monitor-form-grid">
              <Form.Item
                name="min_basis_net_apr_pct"
                label="最低基差净年化（%，可空）"
                rules={[makeDecimalFormRule({ label: "最低基差净年化", min: "-100", max: "1000" })]}
              >
                <InputNumber<string> stringMode min="-100" max="1000" step="1" style={{ width: "100%" }} />
              </Form.Item>
              <Form.Item name="min_combined_ref_apr_pct" label="最低综合参考年化（%，可空）">
                <InputNumber min={-100} max={1000} step={1} style={{ width: "100%" }} />
              </Form.Item>
              <Form.Item name="match_mode" label="多门槛匹配逻辑" rules={[{ required: true }]}>
                <Select
                  options={[
                    { value: "all", label: "全部已填门槛同时满足 (all)" },
                    { value: "any", label: "任一已填门槛满足即触发 (any)" }
                  ]}
                />
              </Form.Item>
              <Form.Item
                name="max_moneyness_pct"
                label="最大价内外偏离（%）"
                rules={[makeDecimalFormRule({ label: "最大价内外偏离", required: true, min: "0.1", max: "50" })]}
              >
                <InputNumber<string> stringMode min="0.1" max="50" step="1" style={{ width: "100%" }} />
              </Form.Item>
              <Form.Item
                name="max_spread_pct"
                label="最大点差（%）"
                rules={[makeDecimalFormRule({ label: "最大点差", required: true, min: "0", max: "100" })]}
              >
                <InputNumber<string> stringMode min="0" max="100" step="1" style={{ width: "100%" }} />
              </Form.Item>
              <Form.Item name="min_dte_days" label="最短 DTE（天）" rules={[{ required: true }]}>
                <InputNumber min={0} max={3650} step={1} style={{ width: "100%" }} />
              </Form.Item>
              <Form.Item name="max_dte_days" label="最长 DTE（天）" rules={[{ required: true }]}>
                <InputNumber min={1} max={3650} step={1} style={{ width: "100%" }} />
              </Form.Item>
            </div>
          )}

          {selectedType === "arb_calendar" && (
            <div className="options-monitor-form-grid">
              <Form.Item name="side" label="合约类型（可选）">
                <Select
                  allowClear
                  placeholder="PUT 与 CALL 均监控"
                  options={[
                    { value: "PUT", label: "仅 PUT" },
                    { value: "CALL", label: "仅 CALL" }
                  ]}
                />
              </Form.Item>
              <Form.Item name="min_iv_spread_pts" label="最低 IV 差（小数，0.05=5pp）" rules={[{ required: true }]}>
                <InputNumber min={0} max={5} step={0.01} style={{ width: "100%" }} />
              </Form.Item>
              <Form.Item
                name="min_vol_crush_dn5_usd"
                label="Vol Crush -5pp 最低盈亏（USD，可选）"
                rules={[makeDecimalFormRule({ label: "Vol Crush -5pp 最低盈亏", min: "-100000", max: "100000" })]}
              >
                <InputNumber<string> stringMode min="-100000" max="100000" step="10" style={{ width: "100%" }} />
              </Form.Item>
              <Form.Item name="require_entry_credit" label="仅监控开仓净收款" valuePropName="checked">
                <Switch />
              </Form.Item>
              <Form.Item name="near_min_dte_days" label="近月最短 DTE（天）" rules={[{ required: true }]}>
                <InputNumber min={0} max={3650} step={1} style={{ width: "100%" }} />
              </Form.Item>
              <Form.Item name="near_max_dte_days" label="近月最长 DTE（天）" rules={[{ required: true }]}>
                <InputNumber min={1} max={3650} step={1} style={{ width: "100%" }} />
              </Form.Item>
              <Form.Item name="far_min_dte_days" label="远月最短 DTE（天）" rules={[{ required: true }]}>
                <InputNumber min={1} max={3650} step={1} style={{ width: "100%" }} />
              </Form.Item>
              <Form.Item name="far_max_dte_days" label="远月最长 DTE（天）" rules={[{ required: true }]}>
                <InputNumber min={1} max={3650} step={1} style={{ width: "100%" }} />
              </Form.Item>
              <Form.Item name="min_dte_gap_days" label="最小近远月间隔（天）" rules={[{ required: true }]}>
                <InputNumber min={1} max={3650} step={1} style={{ width: "100%" }} />
              </Form.Item>
              <Form.Item
                name="max_moneyness_pct"
                label="最大偏离度（%）"
                rules={[makeDecimalFormRule({ label: "最大偏离度", required: true, min: "0.1", max: "50" })]}
              >
                <InputNumber<string> stringMode min="0.1" max="50" step="1" style={{ width: "100%" }} />
              </Form.Item>
              <Form.Item
                name="max_spread_pct"
                label="最大点差（%）"
                rules={[makeDecimalFormRule({ label: "最大点差", required: true, min: "0", max: "100" })]}
              >
                <InputNumber<string> stringMode min="0" max="100" step="1" style={{ width: "100%" }} />
              </Form.Item>
            </div>
          )}
        </Card>
      </Form>
    </Modal>
  );
}

interface PositionFormValues {
  exchange: PositionExchange;
  underlying: MonitorUnderlying;
  symbol: string;
  side: OptionSide;
  position_side: PositionSide;
  strike: string | null;
  expiry_input: string;
  unit: string | null;
  quantity_contracts: string | null;
  entry_price_usd: string | null;
  entry_native_price: string | null;
  entry_fee_amount: string | null;
  entry_fee_currency: FeeCurrency;
  notes: string;
  alerts_enabled: boolean;
  cooldown_minutes: number;
  remind_dte_hours: number[];
  take_profit_pct: string | null;
  stop_loss_pct: string | null;
  itm_alert_buffer_pct: string | null;
  max_abs_delta_alert: number | null;
}

function PositionEditorModal({
  editingPosition,
  draft,
  conflictNotice,
  queuedDraft,
  defaultExchange,
  defaultUnderlying,
  getLifecycleSignal,
  isActiveRef,
  onAcceptQueuedDraft,
  onDismissQueuedDraft,
  onClose,
  onSaved,
  onConflictRefresh
}: {
  editingPosition: OptionsPositionRecord | null;
  draft: QuickPositionDraft | null;
  conflictNotice?: string | null;
  queuedDraft?: QuickPositionDraft | null;
  defaultExchange: RadarExchange;
  defaultUnderlying: RadarUnderlying;
  getLifecycleSignal: () => AbortSignal;
  isActiveRef: MutableRefObject<boolean>;
  onAcceptQueuedDraft: () => void;
  onDismissQueuedDraft: () => void;
  onClose: () => void;
  onSaved: () => void;
  onConflictRefresh: (posId: string) => Promise<void>;
}) {
  const { modalPalette, paramCardStyle } = useModalThemeStyles();
  const [form] = Form.useForm<PositionFormValues>();
  const [saving, setSaving] = useState(false);
  const [submitError, setSubmitError] = useState<string | null>(null);
  const submitLockRef = useRef(false);
  const mountedRef = useRef(true);
  const activeCtrlRef = useRef<AbortController | null>(null);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      activeCtrlRef.current?.abort();
      activeCtrlRef.current = null;
    };
  }, []);

  const initialExchange: PositionExchange = editingPosition?.exchange ?? draft?.exchange ?? defaultExchange;
  const initialUnderlying: MonitorUnderlying = editingPosition?.underlying ?? draft?.underlying ?? defaultUnderlying;
  const isEditing = Boolean(editingPosition);

  const initialValues = useMemo<PositionFormValues>(() => {
    if (editingPosition) {
      // 编辑态严格保留后端 DecimalStr 原始字符串，只改备注时零改动透传。
      return {
        exchange: editingPosition.exchange,
        underlying: editingPosition.underlying,
        symbol: editingPosition.symbol,
        side: editingPosition.side,
        position_side: editingPosition.position_side,
        strike: keepOriginalDecimalStr(editingPosition.strike),
        expiry_input: msToUtc8Input(editingPosition.expiry_ms),
        unit: keepOriginalDecimalStr(editingPosition.unit),
        quantity_contracts: keepOriginalDecimalStr(editingPosition.quantity_contracts),
        entry_price_usd: keepOriginalDecimalStr(editingPosition.entry_price_usd),
        entry_native_price: editingPosition.exchange === "okx"
          ? keepOriginalDecimalStr(editingPosition.entry_native_price)
          : null,
        entry_fee_amount: keepOriginalDecimalStr(editingPosition.entry_fee_amount) ?? "0",
        entry_fee_currency: editingPosition.exchange === "binance" ? "USDT" : editingPosition.entry_fee_currency,
        notes: editingPosition.notes,
        alerts_enabled: editingPosition.alerts_enabled,
        cooldown_minutes: editingPosition.cooldown_minutes,
        remind_dte_hours: editingPosition.remind_dte_hours,
        take_profit_pct: keepOriginalDecimalStr(editingPosition.take_profit_pct),
        stop_loss_pct: keepOriginalDecimalStr(editingPosition.stop_loss_pct),
        itm_alert_buffer_pct: keepOriginalDecimalStr(editingPosition.itm_alert_buffer_pct),
        max_abs_delta_alert: editingPosition.max_abs_delta_alert
      };
    }
    const isOkx = initialExchange === "okx";
    // 新建/快捷草稿严禁填充示例行权价、7 天后到期、推定乘数或假入场价 100；缺失项一律留空由用户补齐。
    return {
      exchange: initialExchange,
      underlying: initialUnderlying,
      symbol: draft?.symbol ?? "",
      side: draft?.side ?? "PUT",
      position_side: draft?.position_side ?? "short",
      strike: keepOriginalDecimalStr(draft?.strike),
      expiry_input: draft?.expiry_ms ? msToUtc8Input(draft.expiry_ms) : "",
      unit: keepOriginalDecimalStr(draft?.unit),
      quantity_contracts: keepOriginalDecimalStr(draft?.quantity_contracts),
      entry_price_usd: keepOriginalDecimalStr(draft?.entry_price_usd),
      entry_native_price: isOkx ? keepOriginalDecimalStr(draft?.entry_native_price) : null,
      entry_fee_amount: "0",
      entry_fee_currency: isOkx ? initialUnderlying : "USDT",
      notes: "",
      alerts_enabled: true,
      cooldown_minutes: 120,
      remind_dte_hours: [24, 4],
      take_profit_pct: "50",
      stop_loss_pct: "100",
      itm_alert_buffer_pct: "3",
      max_abs_delta_alert: 0.45
    };
  }, [draft, editingPosition, initialExchange, initialUnderlying]);

  const draftHasMissingRequiredFields = Boolean(
    !isEditing
    && draft
    && (
      !initialValues.strike
      || !initialValues.expiry_input
      || !initialValues.unit
      || !initialValues.quantity_contracts
      || !initialValues.entry_price_usd
    )
  );

  const exchange = (Form.useWatch("exchange", form) ?? initialExchange) as PositionExchange;
  const underlying = (Form.useWatch("underlying", form) ?? initialUnderlying) as MonitorUnderlying;
  const positionSide = (Form.useWatch("position_side", form) ?? initialValues.position_side) as PositionSide;
  const feeCurrencyWatch = (Form.useWatch("entry_fee_currency", form) ?? initialValues.entry_fee_currency) as FeeCurrency;
  const qtyWatch = Form.useWatch("quantity_contracts", form);
  const unitWatch = Form.useWatch("unit", form);
  const isOkx = exchange === "okx";

  const coveredUnderlyingQty = useMemo(() => {
    const qtyNum = parseDecimalStr(qtyWatch);
    const unitNum = parseDecimalStr(unitWatch);
    return qtyNum !== null && unitNum !== null ? qtyNum * unitNum : null;
  }, [qtyWatch, unitWatch]);

  const handleExchangeChange = (nextExchange: PositionExchange) => {
    const currentUnderlying = (form.getFieldValue("underlying") as MonitorUnderlying | undefined) ?? initialUnderlying;
    // 切换交易所联动清空合约与成本字段，并同步更新默认结算与费用币种。
    form.setFieldsValue({
      symbol: "",
      strike: null,
      expiry_input: "",
      unit: null,
      entry_price_usd: null,
      entry_native_price: null,
      entry_fee_amount: null,
      entry_fee_currency: nextExchange === "binance" ? "USDT" : currentUnderlying
    });
    setSubmitError(null);
  };

  const handleUnderlyingChange = (nextUnderlying: MonitorUnderlying) => {
    const currentExchange = (form.getFieldValue("exchange") as PositionExchange | undefined) ?? initialExchange;
    // 切换标的联动清空合约与成本字段，防止旧标的数值沿用到新币种。
    form.setFieldsValue({
      symbol: "",
      strike: null,
      expiry_input: "",
      unit: null,
      entry_price_usd: null,
      entry_native_price: null,
      entry_fee_amount: null,
      entry_fee_currency: currentExchange === "okx" ? nextUnderlying : "USDT"
    });
    setSubmitError(null);
  };

  const handleOk = async () => {
    const lifecycleSignal = getLifecycleSignal();
    if (submitLockRef.current || lifecycleSignal.aborted || !isActiveRef.current) return;
    submitLockRef.current = true;
    setSaving(true);
    setSubmitError(null);
    const { controller, cleanup } = createLinkedAbortController(lifecycleSignal);
    activeCtrlRef.current = controller;
    try {
      const values = await form.validateFields();
      if (controller.signal.aborted || !mountedRef.current || !isActiveRef.current) return;

      const effectiveExchange: PositionExchange = editingPosition ? editingPosition.exchange : values.exchange;
      const effectiveUnderlying: MonitorUnderlying = editingPosition ? editingPosition.underlying : values.underlying;
      const effectivePositionSide: PositionSide = editingPosition ? editingPosition.position_side : values.position_side;

      const qtyCheck = validatePlainDecimalField(values.quantity_contracts, { label: "持仓张数", required: true, strictPositive: true });
      if (!qtyCheck.ok || qtyCheck.value === null) {
        setSubmitError(qtyCheck.ok ? "请填写持仓张数。" : qtyCheck.error);
        return;
      }
      const entryUsdCheck = validatePlainDecimalField(values.entry_price_usd, { label: "入场价格", required: true, strictPositive: true });
      if (!entryUsdCheck.ok || entryUsdCheck.value === null) {
        setSubmitError(entryUsdCheck.ok ? "请填写入场价格。" : entryUsdCheck.error);
        return;
      }
      const entryNativeCheck = effectiveExchange === "okx"
        ? validatePlainDecimalField(values.entry_native_price, { label: "OKX 原币入场价", strictPositive: true })
        : { ok: true as const, value: null };
      if (!entryNativeCheck.ok) {
        setSubmitError(entryNativeCheck.error);
        return;
      }
      const feeCheck = validatePlainDecimalField(values.entry_fee_amount, { label: "开仓手续费", min: "0" });
      if (!feeCheck.ok) {
        setSubmitError(feeCheck.error);
        return;
      }
      const tpCheck = validatePlainDecimalField(values.take_profit_pct, {
        label: "止盈提醒百分比",
        strictPositive: true,
        max: effectivePositionSide === "short" ? "100" : "10000"
      });
      if (!tpCheck.ok) {
        setSubmitError(
          effectivePositionSide === "short" && values.take_profit_pct && isPlainDecimalString(values.take_profit_pct) && comparePlainDecimals(values.take_profit_pct, "100") > 0
            ? "卖方止盈（占入场权利金）不能超过 100%。"
            : tpCheck.error
        );
        return;
      }
      const slCheck = validatePlainDecimalField(values.stop_loss_pct, {
        label: "止损提醒百分比",
        strictPositive: true,
        max: "10000"
      });
      if (!slCheck.ok) {
        setSubmitError(slCheck.error);
        return;
      }
      const bufferCheck = validatePlainDecimalField(values.itm_alert_buffer_pct, {
        label: "临近行权安全垫",
        min: "0",
        max: "50"
      });
      if (!bufferCheck.ok) {
        setSubmitError(bufferCheck.error);
        return;
      }
      if (values.remind_dte_hours.length > 5) {
        setSubmitError("到期提醒档位最多设置 5 档。");
        return;
      }

      const safeFeeCurrency: FeeCurrency = effectiveExchange === "binance"
        ? "USDT"
        : (values.entry_fee_currency === "USDT" ? "USDT" : effectiveUnderlying);

      if (editingPosition) {
        const updatePayload: OptionsPositionUpdate = {
          expected_revision: editingPosition.revision,
          quantity_contracts: qtyCheck.value,
          entry_price_usd: entryUsdCheck.value,
          entry_fee_amount: feeCheck.value ?? "0",
          entry_fee_currency: safeFeeCurrency,
          notes: values.notes ?? "",
          alerts_enabled: Boolean(values.alerts_enabled),
          cooldown_minutes: values.cooldown_minutes,
          remind_dte_hours: values.remind_dte_hours,
          take_profit_pct: tpCheck.value,
          stop_loss_pct: slCheck.value,
          itm_alert_buffer_pct: bufferCheck.value,
          max_abs_delta_alert: values.max_abs_delta_alert ?? null
        };
        if (editingPosition.exchange === "okx") {
          updatePayload.entry_native_price = entryNativeCheck.value;
        }
        await updateOptionsMonitorPosition(editingPosition.id, updatePayload, controller.signal);
      } else {
        const strikeCheck = validatePlainDecimalField(values.strike, { label: "行权价", required: true, strictPositive: true });
        if (!strikeCheck.ok || strikeCheck.value === null) {
          setSubmitError(strikeCheck.ok ? "请填写行权价。" : strikeCheck.error);
          return;
        }
        const unitCheck = validatePlainDecimalField(values.unit, { label: "合约乘数", required: true, strictPositive: true });
        if (!unitCheck.ok || unitCheck.value === null) {
          setSubmitError(unitCheck.ok ? "请填写合约乘数。" : unitCheck.error);
          return;
        }
        const expiryMs = utc8InputToMs(values.expiry_input);
        if (expiryMs === null) {
          setSubmitError("请填写合法的到期时间（北京时间）。");
          return;
        }
        const cleanedSymbol = values.symbol.trim();
        const identityErr = validateContractIdentity(values.exchange, values.underlying, values.side, cleanedSymbol);
        if (identityErr) {
          setSubmitError(identityErr);
          return;
        }
        // 新建 Binance linear 持仓彻底省略 entry_native_price 键（不传 null），费用币种固定为 USDT。
        const createPayload: OptionsPositionCreate = {
          exchange: values.exchange,
          underlying: values.underlying,
          symbol: cleanedSymbol,
          side: values.side,
          position_side: values.position_side,
          strike: strikeCheck.value,
          expiry_ms: expiryMs,
          unit: unitCheck.value,
          settlement_type: values.exchange === "okx" ? "inverse" : "linear",
          quantity_contracts: qtyCheck.value,
          entry_price_usd: entryUsdCheck.value,
          entry_fee_amount: feeCheck.value ?? "0",
          entry_fee_currency: safeFeeCurrency,
          notes: values.notes ?? "",
          alerts_enabled: Boolean(values.alerts_enabled),
          cooldown_minutes: values.cooldown_minutes,
          remind_dte_hours: values.remind_dte_hours,
          take_profit_pct: tpCheck.value,
          stop_loss_pct: slCheck.value,
          itm_alert_buffer_pct: bufferCheck.value,
          max_abs_delta_alert: values.max_abs_delta_alert ?? null
        };
        if (values.exchange === "okx") {
          createPayload.entry_native_price = entryNativeCheck.value;
        }
        await createOptionsMonitorPosition(createPayload, controller.signal);
      }
      if (controller.signal.aborted || !mountedRef.current || !isActiveRef.current) return;
      onSaved();
    } catch (cause) {
      if (controller.signal.aborted || isAbortError(cause) || !mountedRef.current || !isActiveRef.current) return;
      if (cause && typeof cause === "object" && "errorFields" in cause) return;
      if (isConflictError(cause) && editingPosition) {
        await onConflictRefresh(editingPosition.id);
      } else {
        setSubmitError(errorMessage(cause, editingPosition ? "更新持仓失败" : "登记持仓失败"));
      }
    } finally {
      cleanup();
      if (activeCtrlRef.current === controller) {
        activeCtrlRef.current = null;
      }
      submitLockRef.current = false;
      if (mountedRef.current) {
        setSaving(false);
      }
    }
  };

  return (
    <Modal
      open
      title={isEditing ? `编辑持仓与提醒 · ${editingPosition?.symbol}` : "登记期权持仓"}
      okText={isEditing ? "保存修改" : "确认登记"}
      cancelText="取消"
      confirmLoading={saving}
      onOk={() => void handleOk()}
      onCancel={onClose}
      width={720}
      styles={{ content: modalPalette }}
    >
      <Form<PositionFormValues> form={form} layout="vertical" initialValues={initialValues}>
        {queuedDraft && (
          <Alert
            type="warning"
            showIcon
            className="options-monitor-modal-alert"
            message={`收到新合约快捷草稿（${queuedDraft.symbol}），是否放弃当前编辑并替换？`}
            action={(
              <Space size={6}>
                <Button size="small" type="primary" onClick={onAcceptQueuedDraft}>
                  确认替换
                </Button>
                <Button size="small" onClick={onDismissQueuedDraft}>
                  忽略
                </Button>
              </Space>
            )}
          />
        )}
        {conflictNotice && <Alert type="warning" showIcon message={conflictNotice} className="options-monitor-modal-alert" />}
        {draftHasMissingRequiredFields && (
          <Alert
            type="info"
            showIcon
            message="快捷草稿中部分合约元数据或实际成交价缺失，已保留为空，请核对并补齐真实成交数据后再登记。"
            className="options-monitor-modal-alert"
          />
        )}
        {submitError && <Alert type="error" showIcon message={submitError} className="options-monitor-modal-alert" />}
        <div className="options-monitor-form-grid">
          <Form.Item
            name="exchange"
            label="交易所"
            extra={isOkx ? "结算方式自动锁定：OKX 币本位反向 (inverse)" : "结算方式自动锁定：Binance USDT 线性现金交割 (linear)"}
            rules={[{ required: true }]}
          >
            <Select
              disabled={isEditing}
              onChange={handleExchangeChange}
              options={[
                { value: "binance", label: "Binance (USDT 线性)" },
                { value: "okx", label: "OKX (币本位反向)" }
              ]}
            />
          </Form.Item>
          <Form.Item name="underlying" label="标的" rules={[{ required: true }]}>
            <Select
              disabled={isEditing}
              onChange={handleUnderlyingChange}
              options={[
                { value: "BTC", label: "BTC" },
                { value: "ETH", label: "ETH" }
              ]}
            />
          </Form.Item>
          <Form.Item
            name="symbol"
            label="合约代码"
            rules={[{ required: true, whitespace: true, message: "请输入合约代码" }]}
          >
            <Input
              disabled={isEditing}
              maxLength={80}
              placeholder={isOkx ? `${underlying}-USD-261218-50000-P` : `${underlying}-261218-50000-P`}
            />
          </Form.Item>
          <Form.Item name="position_side" label="持仓方向" rules={[{ required: true }]}>
            <Select
              disabled={isEditing}
              options={[
                { value: "short", label: "卖方 (Short)" },
                { value: "long", label: "买方 (Long)" }
              ]}
            />
          </Form.Item>
          <Form.Item name="side" label="合约类型" rules={[{ required: true }]}>
            <Select
              disabled={isEditing}
              options={[
                { value: "PUT", label: "看跌 PUT" },
                { value: "CALL", label: "看涨 CALL" }
              ]}
            />
          </Form.Item>
          <Form.Item
            name="strike"
            label="行权价（USD）"
            rules={[makeDecimalFormRule({ label: "行权价", required: true, strictPositive: true })]}
          >
            <InputNumber<string> stringMode disabled={isEditing} min="0.00000001" step="100" style={{ width: "100%" }} placeholder="请填写行权价" />
          </Form.Item>
          <Form.Item
            name="expiry_input"
            label="到期时间（北京时间 UTC+8）"
            rules={[{ required: true, message: "请填写到期时间" }]}
          >
            <Input type="datetime-local" disabled={isEditing} />
          </Form.Item>
          <Form.Item
            name="unit"
            label={`合约乘数（${underlying}/张）`}
            rules={[makeDecimalFormRule({ label: "合约乘数", required: true, strictPositive: true })]}
          >
            <InputNumber<string>
              stringMode
              disabled={isEditing}
              min="0.00000001"
              step="1"
              style={{ width: "100%" }}
              placeholder={isOkx ? (underlying === "ETH" ? "例如 0.1" : "例如 0.01") : "例如 1"}
            />
          </Form.Item>
        </div>

        <Card size="small" title="成交成本" className="options-monitor-param-card" style={paramCardStyle}>
          <div className="options-monitor-form-grid">
            <Form.Item
              name="quantity_contracts"
              label="持仓张数"
              extra={coveredUnderlyingQty !== null ? `折合标的数量 ≈ ${formatDecimalStr(coveredUnderlyingQty, 6)} ${underlying}` : undefined}
              rules={[makeDecimalFormRule({ label: "持仓张数", required: true, strictPositive: true })]}
            >
              <InputNumber<string> stringMode min="0.00000001" step="1" style={{ width: "100%" }} placeholder="请填写实际持仓张数" />
            </Form.Item>
            <Form.Item
              name="entry_price_usd"
              label={isOkx ? "入场折算价（USD / 币名义）" : "入场价格（USDT）"}
              rules={[makeDecimalFormRule({ label: "入场价格", required: true, strictPositive: true })]}
            >
              <InputNumber<string> stringMode min="0.00000001" step="10" style={{ width: "100%" }} placeholder="请填写实际成交价" />
            </Form.Item>
            {isOkx && (
              <Form.Item
                name="entry_native_price"
                label={`OKX 原币入场价（${underlying}，盈亏率真源）`}
                extra="留空将标记为「原币成本未知」，且禁用依赖原币成本的止盈/止损提醒"
                rules={[makeDecimalFormRule({ label: "OKX 原币入场价", strictPositive: true })]}
              >
                <InputNumber<string> stringMode min="0.00000001" step="1" style={{ width: "100%" }} placeholder="选填原币成交价" />
              </Form.Item>
            )}
            <Form.Item
              name="entry_fee_amount"
              label={`开仓手续费（${isOkx ? feeCurrencyWatch : "USDT"}）`}
              extra="留空默认按 0 登记"
              rules={[makeDecimalFormRule({ label: "开仓手续费", min: "0" })]}
            >
              <InputNumber<string> stringMode min="0" step="1" style={{ width: "100%" }} />
            </Form.Item>
            <Form.Item name="entry_fee_currency" label="开仓费用币种" rules={[{ required: true }]}>
              <Select
                disabled={!isOkx}
                options={
                  isOkx
                    ? [
                      { value: underlying, label: `${underlying}（推荐，与原币口径一致）` },
                      { value: "USDT", label: "USDT" }
                    ]
                    : [{ value: "USDT", label: "USDT" }]
                }
              />
            </Form.Item>
            <Form.Item name="notes" label="备注" className="options-monitor-form-span2">
              <Input maxLength={500} placeholder="选填：策略来源、接货计划或对冲说明" />
            </Form.Item>
          </div>
        </Card>

        <Card size="small" title="风控与到期提醒" className="options-monitor-param-card" style={paramCardStyle}>
          <div className="options-monitor-form-grid">
            <Form.Item name="alerts_enabled" label="启用持仓提醒" valuePropName="checked">
              <Switch />
            </Form.Item>
            <Form.Item name="cooldown_minutes" label="提醒冷却（分钟，5-1440）" rules={[{ required: true }]}>
              <InputNumber min={5} max={1440} precision={0} style={{ width: "100%" }} />
            </Form.Item>
            <Form.Item
              name="take_profit_pct"
              label={positionSide === "short" ? "止盈提醒（%，占入场权利金，上限 100）" : "止盈提醒（%）"}
              rules={[makeDecimalFormRule({
                label: "止盈提醒百分比",
                strictPositive: true,
                max: positionSide === "short" ? "100" : "10000"
              })]}
            >
              <InputNumber<string>
                stringMode
                min="0.0001"
                max={positionSide === "short" ? "100" : "10000"}
                step="5"
                style={{ width: "100%" }}
              />
            </Form.Item>
            <Form.Item
              name="stop_loss_pct"
              label={positionSide === "short" ? "止损提醒（%，占入场权利金）" : "止损提醒（%）"}
              rules={[makeDecimalFormRule({ label: "止损提醒百分比", strictPositive: true, max: "10000" })]}
            >
              <InputNumber<string> stringMode min="0.0001" max="10000" step="10" style={{ width: "100%" }} />
            </Form.Item>
            <Form.Item
              name="itm_alert_buffer_pct"
              label="临近行权安全垫（%，0-50）"
              rules={[makeDecimalFormRule({ label: "临近行权安全垫", min: "0", max: "50" })]}
            >
              <InputNumber<string> stringMode min="0" max="50" step="1" style={{ width: "100%" }} />
            </Form.Item>
            <Form.Item name="max_abs_delta_alert" label="|Delta| 警戒线（0-1）">
              <InputNumber min={0.01} max={1} step={0.05} style={{ width: "100%" }} />
            </Form.Item>
            <Form.Item name="remind_dte_hours" label="到期里程碑提醒档位（最多 5 档）" className="options-monitor-form-span2">
              <Checkbox.Group options={DTE_REMINDER_OPTIONS} />
            </Form.Item>
          </div>
        </Card>
      </Form>
    </Modal>
  );
}

interface CloseFormValues {
  close_price: string | null;
  close_price_currency: FeeCurrency;
  close_fee_known: boolean;
  close_fee_amount: string | null;
  notes: string;
}

function ClosePositionModal({
  position,
  conflictNotice,
  getLifecycleSignal,
  isActiveRef,
  onClose,
  onClosed,
  onConflictRefresh
}: {
  position: OptionsPositionRecord;
  conflictNotice?: string | null;
  getLifecycleSignal: () => AbortSignal;
  isActiveRef: MutableRefObject<boolean>;
  onClose: () => void;
  onClosed: () => void;
  onConflictRefresh: (posId: string) => Promise<void>;
}) {
  const { modalPalette } = useModalThemeStyles();
  const [form] = Form.useForm<CloseFormValues>();
  const [saving, setSaving] = useState(false);
  const [submitError, setSubmitError] = useState<string | null>(null);
  const submitLockRef = useRef(false);
  const mountedRef = useRef(true);
  const activeCtrlRef = useRef<AbortController | null>(null);
  const isOkx = position.exchange === "okx";

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      activeCtrlRef.current?.abort();
      activeCtrlRef.current = null;
    };
  }, []);

  const valuation = position.valuation;
  const valuationSnapshotPrice = useMemo(() => {
    if (!valuation?.quote_available) return null;
    if (isOkx) {
      const nativeRaw = keepOriginalDecimalStr(valuation.close_native_price);
      if (nativeRaw !== null && isPlainDecimalString(nativeRaw) && comparePlainDecimals(nativeRaw, "0") >= 0) {
        return { price: nativeRaw, currency: position.underlying as FeeCurrency };
      }
    }
    const usdRaw = keepOriginalDecimalStr(valuation.close_price_usd);
    if (usdRaw !== null && isPlainDecimalString(usdRaw) && comparePlainDecimals(usdRaw, "0") >= 0) {
      return { price: usdRaw, currency: "USDT" as FeeCurrency };
    }
    return null;
  }, [isOkx, position.underlying, valuation]);

  const isValuationStale = Boolean(valuation?.quote_available && valuation.stale);
  const isValuationFresh = Boolean(valuationSnapshotPrice && !valuation?.stale);
  const quoteAsOfLabel = valuation?.quote_as_of_ms ? `${formatOptionTime(valuation.quote_as_of_ms)}（北京时间）` : null;

  // 仅当 quote_available && !stale 且存在有效价格时才预填；无估值或陈旧估值一律留空。
  const initialValues = useMemo<CloseFormValues>(() => ({
    close_price: isValuationFresh && valuationSnapshotPrice ? valuationSnapshotPrice.price : null,
    close_price_currency: isValuationFresh && valuationSnapshotPrice
      ? valuationSnapshotPrice.currency
      : (isOkx ? position.underlying : "USDT"),
    close_fee_known: false,
    close_fee_amount: null,
    notes: ""
  }), [isOkx, isValuationFresh, position.underlying, valuationSnapshotPrice]);

  const lastCurrencyRef = useRef<FeeCurrency>(initialValues.close_price_currency);
  const closePriceCurrency = (Form.useWatch("close_price_currency", form) ?? initialValues.close_price_currency) as FeeCurrency;
  const closeFeeKnown = Form.useWatch("close_fee_known", form);

  const handleCurrencyChange = (nextCurrency: FeeCurrency) => {
    if (nextCurrency !== lastCurrencyRef.current) {
      lastCurrencyRef.current = nextCurrency;
      // 切换计价币种立即清空价格与手续费，避免旧币种数值污染新币种。
      form.setFieldsValue({
        close_price: null,
        close_fee_amount: null
      });
    }
    setSubmitError(null);
  };

  const handleApplySnapshotValuation = () => {
    if (!isValuationFresh || !valuationSnapshotPrice) return;
    const currencyChanged = lastCurrencyRef.current !== valuationSnapshotPrice.currency;
    lastCurrencyRef.current = valuationSnapshotPrice.currency;
    form.setFieldsValue({
      close_price: valuationSnapshotPrice.price,
      close_price_currency: valuationSnapshotPrice.currency,
      ...(currencyChanged ? { close_fee_amount: null } : {})
    });
    setSubmitError(null);
  };

  const handleSetZeroClosePrice = () => {
    form.setFieldsValue({ close_price: "0" });
    setSubmitError(null);
  };

  const handleOk = async () => {
    const lifecycleSignal = getLifecycleSignal();
    if (submitLockRef.current || lifecycleSignal.aborted || !isActiveRef.current) return;
    submitLockRef.current = true;
    setSaving(true);
    setSubmitError(null);
    const { controller, cleanup } = createLinkedAbortController(lifecycleSignal);
    activeCtrlRef.current = controller;
    try {
      const values = await form.validateFields();
      if (controller.signal.aborted || !mountedRef.current || !isActiveRef.current) return;

      const priceCheck = validatePlainDecimalField(values.close_price, {
        label: "平仓成交价",
        required: true,
        min: "0"
      });
      if (!priceCheck.ok || priceCheck.value === null) {
        setSubmitError(priceCheck.ok ? "请填写实际成交平仓价（或显式填入 0 归零作废）。" : priceCheck.error);
        return;
      }

      const feeKnown = Boolean(values.close_fee_known);
      let closeFeeValue: string | null = null;
      if (feeKnown) {
        const feeCheck = validatePlainDecimalField(values.close_fee_amount, {
          label: "平仓手续费金额",
          required: true,
          min: "0"
        });
        if (!feeCheck.ok || feeCheck.value === null) {
          setSubmitError(feeCheck.ok ? "勾选“已知平仓手续费”时必须填写非负十进制手续费金额。" : feeCheck.error);
          return;
        }
        closeFeeValue = feeCheck.value;
      }

      const payload: OptionsPositionCloseRequest = {
        expected_revision: position.revision,
        close_price: priceCheck.value,
        close_price_currency: isOkx ? values.close_price_currency : "USDT",
        close_fee_known: feeKnown,
        close_fee_amount: feeKnown ? closeFeeValue : null,
        notes: values.notes?.trim() ? values.notes.trim() : null
      };
      await closeOptionsMonitorPosition(position.id, payload, controller.signal);
      if (controller.signal.aborted || !mountedRef.current || !isActiveRef.current) return;
      onClosed();
    } catch (cause) {
      if (controller.signal.aborted || isAbortError(cause) || !mountedRef.current || !isActiveRef.current) return;
      if (cause && typeof cause === "object" && "errorFields" in cause) return;
      if (isConflictError(cause)) {
        await onConflictRefresh(position.id);
      } else {
        setSubmitError(errorMessage(cause, "整笔平仓失败"));
      }
    } finally {
      cleanup();
      if (activeCtrlRef.current === controller) {
        activeCtrlRef.current = null;
      }
      submitLockRef.current = false;
      if (mountedRef.current) {
        setSaving(false);
      }
    }
  };

  return (
    <Modal
      open
      title="整笔平仓（一次平掉全部数量）"
      okText="确认整笔平仓"
      cancelText="取消"
      confirmLoading={saving}
      onOk={() => void handleOk()}
      onCancel={onClose}
      width={580}
      styles={{ content: modalPalette }}
    >
      <Space direction="vertical" size={12} style={{ width: "100%" }}>
        <Alert
          type={isValuationStale ? "warning" : "info"}
          showIcon
          message={`${formatExchangeLabel(position.exchange)} · ${position.symbol} · ${position.position_side === "short" ? "卖方 Short" : "买方 Long"} · 全部 ${formatDecimalStr(position.quantity_contracts, 6)} 张`}
          description={
            isValuationFresh && valuationSnapshotPrice
              ? `已参考弹窗打开时的一档快照参考价预填（${valuationSnapshotPrice.price} ${valuationSnapshotPrice.currency}${quoteAsOfLabel ? ` · 快照时间 ${quoteAsOfLabel}` : ""}），请核对交易所实际成交价。`
              : isValuationStale
                ? `当前估值行情已陈旧${quoteAsOfLabel ? `（快照时间 ${quoteAsOfLabel}）` : ""}，为避免误用过期价格已默认留空，请手动输入实际成交价或显式选择归零。`
                : `当前暂无可用实时估值${quoteAsOfLabel ? `（最近时间 ${quoteAsOfLabel}）` : ""}，平仓价默认留空，请手动输入实际成交价；若合约归零作废请显式点击「填入 0（归零作废）」。`
          }
          action={(
            <Space direction="vertical" size={4}>
              {valuationSnapshotPrice && (
                <Button
                  size="small"
                  disabled={!isValuationFresh}
                  onClick={handleApplySnapshotValuation}
                >
                  重用快照参考价
                </Button>
              )}
              <Button size="small" onClick={handleSetZeroClosePrice}>
                填入 0（归零作废）
              </Button>
            </Space>
          )}
        />
        {conflictNotice && <Alert type="warning" showIcon message={conflictNotice} />}
        {submitError && <Alert type="error" showIcon message={submitError} />}
        <Form<CloseFormValues> form={form} layout="vertical" initialValues={initialValues}>
          <div className="options-monitor-form-grid">
            <Form.Item
              name="close_price"
              label={`平仓成交价（${closePriceCurrency}，支持 0 归零作废）`}
              rules={[makeDecimalFormRule({ label: "平仓成交价", required: true, min: "0" })]}
            >
              <InputNumber<string>
                stringMode
                min="0"
                step="1"
                style={{ width: "100%" }}
                placeholder={`请输入 ${closePriceCurrency} 实际成交价`}
              />
            </Form.Item>
            <Form.Item name="close_price_currency" label="成交币种" rules={[{ required: true }]}>
              <Select
                disabled={!isOkx}
                onChange={handleCurrencyChange}
                options={
                  isOkx
                    ? [
                      { value: position.underlying, label: position.underlying },
                      { value: "USDT", label: "USDT" }
                    ]
                    : [{ value: "USDT", label: "USDT" }]
                }
              />
            </Form.Item>
            <Form.Item name="close_fee_known" label="已知平仓手续费" valuePropName="checked">
              <Switch />
            </Form.Item>
            {closeFeeKnown && (
              <Form.Item
                name="close_fee_amount"
                label={`平仓手续费金额（${closePriceCurrency}）`}
                rules={[makeDecimalFormRule({ label: "平仓手续费金额", required: true, min: "0" })]}
              >
                <InputNumber<string>
                  stringMode
                  min="0"
                  step="1"
                  style={{ width: "100%" }}
                  placeholder={`请输入 ${closePriceCurrency} 手续费（可填 0）`}
                />
              </Form.Item>
            )}
            <Form.Item name="notes" label="平仓备注（可选）" className="options-monitor-form-span2">
              <Input maxLength={500} placeholder="例如：主动止盈离场 / 展期换仓" />
            </Form.Item>
          </div>
        </Form>
      </Space>
    </Modal>
  );
}

export function MonitorTab({
  active,
  defaultExchange,
  defaultUnderlying,
  forceRefreshNonce,
  pendingPositionDraft,
  onConsumePositionDraft,
  onOpenDepth,
  onLoadingChange
}: MonitorTabProps) {
  const [subView, setSubView] = useState<MonitorSubView>("rules");

  // 状态总览
  const [status, setStatus] = useState<OptionsMonitorStatusResponse | null>(null);
  const [statusLoaded, setStatusLoaded] = useState(false);
  const [statusLoading, setStatusLoading] = useState(false);
  const [statusError, setStatusError] = useState<string | null>(null);
  const [masterToggling, setMasterToggling] = useState(false);
  const [actionBanner, setActionBanner] = useState<{ type: "success" | "warning" | "error" | "info"; text: string } | null>(null);

  // 测试推送绝对截止时间倒计时
  const [testSending, setTestSending] = useState(false);
  const [cooldownDeadlineMs, setCooldownDeadlineMs] = useState<number | null>(null);
  const [nowMs, setNowMs] = useState<number>(() => Date.now());

  // 规则
  const [rules, setRules] = useState<OptionsAlertRuleRecord[]>([]);
  const [rulesLoaded, setRulesLoaded] = useState(false);
  const [rulesLoading, setRulesLoading] = useState(false);
  const [rulesError, setRulesError] = useState<string | null>(null);
  const [busyRuleIds, setBusyRuleIds] = useState<ReadonlySet<string>>(() => new Set());

  // 持仓（带查询键快照，避免新筛选下错显旧仓位）
  const [positionStatusFilter, setPositionStatusFilter] = useState<PositionStatus>("open");
  const [withValuation, setWithValuation] = useState(true);
  const [positionsSnapshot, setPositionsSnapshot] = useState<{
    queryKey: string;
    items: OptionsPositionRecord[];
  } | null>(null);
  const [positionsLoading, setPositionsLoading] = useState(false);
  const [positionsErrorState, setPositionsErrorState] = useState<{ queryKey: string; message: string } | null>(null);
  const [busyPositionIds, setBusyPositionIds] = useState<ReadonlySet<string>>(() => new Set());

  // 事件（带查询键快照）
  const [eventSourceFilter, setEventSourceFilter] = useState<AlertSourceType | "all">("all");
  const [eventDeliveryFilter, setEventDeliveryFilter] = useState<DeliveryStatus | "all">("all");
  const [eventsSnapshot, setEventsSnapshot] = useState<{
    queryKey: string;
    items: OptionsAlertEventRecord[];
  } | null>(null);
  const [eventsLoading, setEventsLoading] = useState(false);
  const [eventsErrorState, setEventsErrorState] = useState<{ queryKey: string; message: string } | null>(null);

  // 弹窗状态
  const [settingsModalOpen, setSettingsModalOpen] = useState(false);
  const [ruleModalState, setRuleModalState] = useState<{
    open: boolean;
    editing: OptionsAlertRuleRecord | null;
    conflictNotice: string | null;
  }>({ open: false, editing: null, conflictNotice: null });
  const [positionModalState, setPositionModalState] = useState<{
    open: boolean;
    editing: OptionsPositionRecord | null;
    draft: QuickPositionDraft | null;
    conflictNotice: string | null;
  }>({ open: false, editing: null, draft: null, conflictNotice: null });
  const [queuedDraft, setQueuedDraft] = useState<QuickPositionDraft | null>(null);
  const [closingModalState, setClosingModalState] = useState<{
    position: OptionsPositionRecord;
    conflictNotice: string | null;
  } | null>(null);

  // 生命周期活跃守卫与请求取消控制器
  const isActiveAndMountedRef = useRef(active);
  const lifecycleCtrlRef = useRef<AbortController>(new AbortController());
  if (active && !isActiveAndMountedRef.current) {
    isActiveAndMountedRef.current = true;
    if (lifecycleCtrlRef.current.signal.aborted) {
      lifecycleCtrlRef.current = new AbortController();
    }
  }
  const statusCtrlRef = useRef<AbortController | null>(null);
  const rulesCtrlRef = useRef<AbortController | null>(null);
  const positionsCtrlRef = useRef<AbortController | null>(null);
  const positionsInFlightKeyRef = useRef<string | null>(null);
  const eventsCtrlRef = useRef<AbortController | null>(null);
  const eventsInFlightKeyRef = useRef<string | null>(null);
  const statusSeqRef = useRef(0);
  const rulesSeqRef = useRef(0);
  const positionsSeqRef = useRef(0);
  const eventsSeqRef = useRef(0);
  const lastForceRefreshRef = useRef(forceRefreshNonce);
  const lastConsumedDraftNonceRef = useRef<number | null>(null);

  // 同步防重入锁与按行独立忙碌集合
  const masterToggleLockRef = useRef(false);
  const testNotifyLockRef = useRef(false);
  const busyRuleIdsRef = useRef<Set<string>>(new Set());
  const busyPositionIdsRef = useRef<Set<string>>(new Set());

  const positionsQueryKey = `${positionStatusFilter}|${positionStatusFilter === "open" ? withValuation : false}`;
  const eventsQueryKey = `${eventSourceFilter}|${eventDeliveryFilter}`;

  const testCooldown = cooldownDeadlineMs !== null
    ? Math.max(0, Math.ceil((cooldownDeadlineMs - nowMs) / 1000))
    : 0;

  const applyCooldownSeconds = useCallback((seconds: number) => {
    if (!Number.isFinite(seconds) || seconds <= 0) return;
    const clamped = Math.min(Math.ceil(seconds), 3600);
    const current = Date.now();
    const nextDeadline = current + clamped * 1000;
    setNowMs(current);
    setCooldownDeadlineMs((prev) => (prev !== null ? Math.max(prev, nextDeadline) : nextDeadline));
  }, []);

  const getLifecycleSignal = useCallback((): AbortSignal => {
    if (lifecycleCtrlRef.current.signal.aborted && isActiveAndMountedRef.current) {
      lifecycleCtrlRef.current = new AbortController();
    }
    return lifecycleCtrlRef.current.signal;
  }, []);

  const cancelAllRequests = useCallback((resetState = true) => {
    lifecycleCtrlRef.current.abort();
    statusCtrlRef.current?.abort();
    statusCtrlRef.current = null;
    rulesCtrlRef.current?.abort();
    rulesCtrlRef.current = null;
    positionsCtrlRef.current?.abort();
    positionsCtrlRef.current = null;
    positionsInFlightKeyRef.current = null;
    eventsCtrlRef.current?.abort();
    eventsCtrlRef.current = null;
    eventsInFlightKeyRef.current = null;
    masterToggleLockRef.current = false;
    testNotifyLockRef.current = false;
    busyRuleIdsRef.current.clear();
    busyPositionIdsRef.current.clear();
    if (resetState) {
      setStatusLoading(false);
      setRulesLoading(false);
      setPositionsLoading(false);
      setEventsLoading(false);
      setMasterToggling(false);
      setTestSending(false);
      setBusyRuleIds(new Set());
      setBusyPositionIds(new Set());
    }
  }, []);

  // 同步活跃态生命周期：切走立即中止一切在途读写请求，切回新建生命周期 AbortController
  useEffect(() => {
    if (active) {
      isActiveAndMountedRef.current = true;
      if (lifecycleCtrlRef.current.signal.aborted) {
        lifecycleCtrlRef.current = new AbortController();
      }
    } else {
      isActiveAndMountedRef.current = false;
      cancelAllRequests(true);
    }
  }, [active, cancelAllRequests]);

  // 组件卸载清理
  useEffect(() => () => {
    isActiveAndMountedRef.current = false;
    cancelAllRequests(false);
  }, [cancelAllRequests]);

  const loadStatus = useCallback(async (): Promise<OptionsMonitorStatusResponse | null> => {
    if (!isActiveAndMountedRef.current) return null;
    statusCtrlRef.current?.abort();
    const { controller, cleanup } = createLinkedAbortController(getLifecycleSignal());
    statusCtrlRef.current = controller;
    const seq = ++statusSeqRef.current;
    setStatusLoading(true);
    setStatusError(null);
    try {
      const data = await getOptionsMonitorStatus(controller.signal);
      if (controller.signal.aborted || !isActiveAndMountedRef.current || seq !== statusSeqRef.current) return null;
      setStatus(data);
      setStatusLoaded(true);
      if (data.test_notify_cooldown_remaining_seconds > 0) {
        applyCooldownSeconds(data.test_notify_cooldown_remaining_seconds);
      }
      return data;
    } catch (cause) {
      if (!controller.signal.aborted && !isAbortError(cause) && isActiveAndMountedRef.current && seq === statusSeqRef.current) {
        setStatusError(errorMessage(cause, "加载监控状态失败"));
      }
      return null;
    } finally {
      cleanup();
      if (statusCtrlRef.current === controller) {
        statusCtrlRef.current = null;
        if (isActiveAndMountedRef.current) setStatusLoading(false);
      }
    }
  }, [applyCooldownSeconds, getLifecycleSignal]);

  const loadRules = useCallback(async (): Promise<OptionsAlertRuleRecord[] | null> => {
    if (!isActiveAndMountedRef.current) return null;
    rulesCtrlRef.current?.abort();
    const { controller, cleanup } = createLinkedAbortController(getLifecycleSignal());
    rulesCtrlRef.current = controller;
    const seq = ++rulesSeqRef.current;
    setRulesLoading(true);
    setRulesError(null);
    try {
      const data = await listOptionsMonitorRules(controller.signal);
      if (controller.signal.aborted || !isActiveAndMountedRef.current || seq !== rulesSeqRef.current) return null;
      const list = Array.isArray(data) ? data : [];
      setRules(list);
      setRulesLoaded(true);
      return list;
    } catch (cause) {
      if (!controller.signal.aborted && !isAbortError(cause) && isActiveAndMountedRef.current && seq === rulesSeqRef.current) {
        setRulesError(errorMessage(cause, "加载监控规则失败"));
      }
      return null;
    } finally {
      cleanup();
      if (rulesCtrlRef.current === controller) {
        rulesCtrlRef.current = null;
        if (isActiveAndMountedRef.current) setRulesLoading(false);
      }
    }
  }, [getLifecycleSignal]);

  const loadPositions = useCallback(async (
    nextStatus: PositionStatus = positionStatusFilter,
    nextWithValuation: boolean = withValuation
  ): Promise<OptionsPositionRecord[] | null> => {
    if (!isActiveAndMountedRef.current) return null;
    positionsCtrlRef.current?.abort();
    const { controller, cleanup } = createLinkedAbortController(getLifecycleSignal());
    const effectiveValuation = nextStatus === "open" ? nextWithValuation : false;
    const key = `${nextStatus}|${effectiveValuation}`;
    positionsCtrlRef.current = controller;
    positionsInFlightKeyRef.current = key;
    const seq = ++positionsSeqRef.current;
    setPositionsLoading(true);
    setPositionsErrorState((prev) => (prev?.queryKey === key ? null : prev));
    try {
      const data = await listOptionsMonitorPositions(
        { status: nextStatus, with_valuation: effectiveValuation },
        controller.signal
      );
      if (controller.signal.aborted || !isActiveAndMountedRef.current || seq !== positionsSeqRef.current) return null;
      const list = Array.isArray(data) ? data : [];
      setPositionsSnapshot({ queryKey: key, items: list });
      setPositionsErrorState(null);
      return list;
    } catch (cause) {
      if (!controller.signal.aborted && !isAbortError(cause) && isActiveAndMountedRef.current && seq === positionsSeqRef.current) {
        setPositionsErrorState({ queryKey: key, message: errorMessage(cause, "加载持仓台账失败") });
      }
      return null;
    } finally {
      cleanup();
      if (positionsCtrlRef.current === controller) {
        positionsCtrlRef.current = null;
        positionsInFlightKeyRef.current = null;
        if (isActiveAndMountedRef.current) setPositionsLoading(false);
      }
    }
  }, [getLifecycleSignal, positionStatusFilter, withValuation]);

  const loadEvents = useCallback(async (
    nextSource: AlertSourceType | "all" = eventSourceFilter,
    nextDelivery: DeliveryStatus | "all" = eventDeliveryFilter
  ): Promise<OptionsAlertEventRecord[] | null> => {
    if (!isActiveAndMountedRef.current) return null;
    eventsCtrlRef.current?.abort();
    const { controller, cleanup } = createLinkedAbortController(getLifecycleSignal());
    const key = `${nextSource}|${nextDelivery}`;
    eventsCtrlRef.current = controller;
    eventsInFlightKeyRef.current = key;
    const seq = ++eventsSeqRef.current;
    setEventsLoading(true);
    setEventsErrorState((prev) => (prev?.queryKey === key ? null : prev));
    try {
      const data = await listOptionsMonitorEvents(
        {
          limit: 50,
          source_type: nextSource === "all" ? undefined : nextSource,
          delivery_status: nextDelivery === "all" ? undefined : nextDelivery
        },
        controller.signal
      );
      if (controller.signal.aborted || !isActiveAndMountedRef.current || seq !== eventsSeqRef.current) return null;
      const list = Array.isArray(data) ? data : [];
      setEventsSnapshot({ queryKey: key, items: list });
      setEventsErrorState(null);
      return list;
    } catch (cause) {
      if (!controller.signal.aborted && !isAbortError(cause) && isActiveAndMountedRef.current && seq === eventsSeqRef.current) {
        setEventsErrorState({ queryKey: key, message: errorMessage(cause, "加载告警事件失败") });
      }
      return null;
    } finally {
      cleanup();
      if (eventsCtrlRef.current === controller) {
        eventsCtrlRef.current = null;
        eventsInFlightKeyRef.current = null;
        if (isActiveAndMountedRef.current) setEventsLoading(false);
      }
    }
  }, [eventDeliveryFilter, eventSourceFilter, getLifecycleSignal]);

  // 1. 状态总览：仅当第 6 Tab 激活且尚未加载/报错时拉取
  useEffect(() => {
    if (!active) return;
    if (!statusLoaded && !statusError && !statusCtrlRef.current) {
      void loadStatus();
    }
  }, [active, loadStatus, statusError, statusLoaded]);

  // 2. 监控规则子视图：仅在规则子视图激活时按需加载
  useEffect(() => {
    if (!active || subView !== "rules") {
      rulesCtrlRef.current?.abort();
      rulesCtrlRef.current = null;
      setRulesLoading(false);
      return;
    }
    if (!rulesLoaded && !rulesError && !rulesCtrlRef.current) {
      void loadRules();
    }
  }, [active, loadRules, rulesError, rulesLoaded, subView]);

  // 3. 买卖持仓子视图：严格按需懒加载，切筛选立即取消旧请求
  useEffect(() => {
    if (!active || subView !== "positions") {
      positionsCtrlRef.current?.abort();
      positionsCtrlRef.current = null;
      positionsInFlightKeyRef.current = null;
      setPositionsLoading(false);
      return;
    }
    const alreadyLoaded = positionsSnapshot?.queryKey === positionsQueryKey;
    const sameKeyFailed = positionsErrorState?.queryKey === positionsQueryKey;
    const sameKeyInFlight = positionsInFlightKeyRef.current === positionsQueryKey;
    if (!alreadyLoaded && !sameKeyFailed && !sameKeyInFlight) {
      void loadPositions(positionStatusFilter, withValuation);
    }
  }, [
    active,
    loadPositions,
    positionStatusFilter,
    positionsErrorState,
    positionsQueryKey,
    positionsSnapshot,
    subView,
    withValuation
  ]);

  // 4. 告警事件子视图：严格按需懒加载，切筛选立即取消旧请求
  useEffect(() => {
    if (!active || subView !== "events") {
      eventsCtrlRef.current?.abort();
      eventsCtrlRef.current = null;
      eventsInFlightKeyRef.current = null;
      setEventsLoading(false);
      return;
    }
    const alreadyLoaded = eventsSnapshot?.queryKey === eventsQueryKey;
    const sameKeyFailed = eventsErrorState?.queryKey === eventsQueryKey;
    const sameKeyInFlight = eventsInFlightKeyRef.current === eventsQueryKey;
    if (!alreadyLoaded && !sameKeyFailed && !sameKeyInFlight) {
      void loadEvents(eventSourceFilter, eventDeliveryFilter);
    }
  }, [
    active,
    eventDeliveryFilter,
    eventSourceFilter,
    eventsErrorState,
    eventsQueryKey,
    eventsSnapshot,
    loadEvents,
    subView
  ]);

  // 响应页面顶部「立即刷新」按钮
  useEffect(() => {
    if (forceRefreshNonce === lastForceRefreshRef.current) return;
    lastForceRefreshRef.current = forceRefreshNonce;
    if (!active) return;
    void loadStatus();
    if (subView === "rules") {
      void loadRules();
    } else if (subView === "positions") {
      void loadPositions(positionStatusFilter, withValuation);
    } else {
      void loadEvents(eventSourceFilter, eventDeliveryFilter);
    }
  }, [
    active,
    eventDeliveryFilter,
    eventSourceFilter,
    forceRefreshNonce,
    loadEvents,
    loadPositions,
    loadRules,
    loadStatus,
    positionStatusFilter,
    subView,
    withValuation
  ]);

  // 接收前 5 Tab 快捷带入登记持仓：按 nonce 去重；若编辑器已打开，先暂存待用户确认替换，绝不覆盖正在编辑的弹窗
  useEffect(() => {
    if (!active || !pendingPositionDraft) return;
    if (lastConsumedDraftNonceRef.current === pendingPositionDraft.nonce) return;
    lastConsumedDraftNonceRef.current = pendingPositionDraft.nonce;
    setSubView("positions");
    if (positionModalState.open) {
      setQueuedDraft(pendingPositionDraft);
    } else {
      setQueuedDraft(null);
      setPositionModalState({
        open: true,
        editing: null,
        draft: pendingPositionDraft,
        conflictNotice: null
      });
    }
    onConsumePositionDraft?.();
  }, [active, onConsumePositionDraft, pendingPositionDraft, positionModalState.open]);

  // 绝对截止时间戳倒计时（不依赖每帧减 1 飘移，隐藏暂停、切回校时、卸载清除）
  useEffect(() => {
    if (cooldownDeadlineMs === null) return;
    const tick = () => {
      const current = Date.now();
      setNowMs(current);
      if (current >= cooldownDeadlineMs) {
        setCooldownDeadlineMs(null);
      }
    };
    tick();
    return startAdaptivePoll(tick, {
      activeMs: 1000,
      blurredMs: 5000,
      focusCatchupMinAgeMs: 1000,
      refreshOnVisible: true,
    });
  }, [cooldownDeadlineMs]);

  const anyLoading = statusLoading || rulesLoading || positionsLoading || eventsLoading;
  useEffect(() => {
    onLoadingChange?.(anyLoading);
  }, [anyLoading, onLoadingChange]);

  const acquireRuleBusy = (id: string): boolean => {
    if (busyRuleIdsRef.current.has(id)) return false;
    busyRuleIdsRef.current.add(id);
    setBusyRuleIds(new Set(busyRuleIdsRef.current));
    return true;
  };

  const releaseRuleBusy = (id: string): void => {
    if (!busyRuleIdsRef.current.delete(id)) return;
    if (isActiveAndMountedRef.current) {
      setBusyRuleIds(new Set(busyRuleIdsRef.current));
    }
  };

  const acquirePositionBusy = (id: string): boolean => {
    if (busyPositionIdsRef.current.has(id)) return false;
    busyPositionIdsRef.current.add(id);
    setBusyPositionIds(new Set(busyPositionIdsRef.current));
    return true;
  };

  const releasePositionBusy = (id: string): void => {
    if (!busyPositionIdsRef.current.delete(id)) return;
    if (isActiveAndMountedRef.current) {
      setBusyPositionIds(new Set(busyPositionIdsRef.current));
    }
  };

  const handleToggleMaster = async (checked: boolean) => {
    if (!status || masterToggleLockRef.current || settingsModalOpen || !isActiveAndMountedRef.current) return;
    masterToggleLockRef.current = true;
    const previous = status;
    setMasterToggling(true);
    setActionBanner(null);
    const { controller, cleanup } = createLinkedAbortController(getLifecycleSignal());
    setStatus({
      ...previous,
      effective_mode: deriveEffectiveMode(previous, checked),
      settings: { ...previous.settings, enabled: checked }
    });
    try {
      // 单字段 PATCH /settings 仅修改 enabled，彻底消除与设置弹窗/其他标签页的并发覆盖。
      const saved = await patchOptionsMonitorEnabled(checked, controller.signal);
      if (controller.signal.aborted || !isActiveAndMountedRef.current) return;
      setStatus((curr) => {
        const base = curr ?? previous;
        return {
          ...base,
          effective_mode: deriveEffectiveMode(base, saved.enabled),
          settings: saved
        };
      });
      setActionBanner({ type: "success", text: saved.enabled ? "已开启期权雷达监控总开关。" : "已关闭期权雷达监控总开关。" });
    } catch (cause) {
      if (controller.signal.aborted || isAbortError(cause) || !isActiveAndMountedRef.current) return;
      setStatus(previous);
      setActionBanner({ type: "error", text: `切换总开关失败：${errorMessage(cause, "请稍后重试")}` });
    } finally {
      cleanup();
      masterToggleLockRef.current = false;
      if (isActiveAndMountedRef.current) {
        setMasterToggling(false);
      }
    }
  };

  const handleTestNotify = async () => {
    if (!statusLoaded || !status || testNotifyLockRef.current || testCooldown > 0 || !isActiveAndMountedRef.current) return;
    testNotifyLockRef.current = true;
    setTestSending(true);
    setActionBanner(null);
    const { controller, cleanup } = createLinkedAbortController(getLifecycleSignal());
    try {
      const res = await sendOptionsMonitorTestNotify(controller.signal);
      if (controller.signal.aborted || !isActiveAndMountedRef.current) return;
      const nextCooldown = res.cooldown_remaining_seconds > 0
        ? res.cooldown_remaining_seconds
        : TEST_NOTIFY_COOLDOWN_SECONDS;
      applyCooldownSeconds(nextCooldown);
      const statusLabel = DELIVERY_STATUS_META[res.delivery_status]?.label ?? res.delivery_status;
      setActionBanner({
        type: res.ok ? "success" : "warning",
        text: `测试推送结果（${statusLabel}）：${res.message || (res.ok ? "已发送测试消息" : "未完成真实飞书发送")}`
      });
      if (!controller.signal.aborted && isActiveAndMountedRef.current) {
        void loadStatus();
        if (subView === "events") {
          void loadEvents(eventSourceFilter, eventDeliveryFilter);
        } else {
          setEventsSnapshot(null);
        }
      }
    } catch (cause) {
      if (controller.signal.aborted || isAbortError(cause) || !isActiveAndMountedRef.current) return;
      const msg = errorMessage(cause, "发送测试通知失败");
      if (isRateLimitError(cause)) {
        const seconds = resolveCooldownSeconds(cause);
        applyCooldownSeconds(seconds);
        setActionBanner({ type: "warning", text: `测试推送冷却中（HTTP 429）：${msg}（剩余约 ${seconds} 秒）` });
      } else {
        setActionBanner({ type: "error", text: `测试推送失败：${msg}` });
      }
    } finally {
      cleanup();
      testNotifyLockRef.current = false;
      if (isActiveAndMountedRef.current) {
        setTestSending(false);
      }
    }
  };

  const handleToggleRule = async (rule: OptionsAlertRuleRecord, checked: boolean) => {
    if (!isActiveAndMountedRef.current || !acquireRuleBusy(rule.id)) return;
    setActionBanner(null);
    const { controller, cleanup } = createLinkedAbortController(getLifecycleSignal());
    try {
      const updated = await updateOptionsMonitorRule(
        rule.id,
        {
          expected_revision: rule.revision,
          enabled: checked
        },
        controller.signal
      );
      if (controller.signal.aborted || !isActiveAndMountedRef.current) return;
      setRules((prev) => prev.map((item) => (item.id === updated.id ? updated : item)));
      void loadStatus();
    } catch (cause) {
      if (controller.signal.aborted || isAbortError(cause) || !isActiveAndMountedRef.current) return;
      if (isConflictError(cause)) {
        setActionBanner({ type: "warning", text: `规则「${rule.name}」修订号冲突，已刷新最新数据。` });
        void loadRules();
      } else {
        setActionBanner({ type: "error", text: `切换规则状态失败：${errorMessage(cause, "请重试")}` });
      }
    } finally {
      cleanup();
      releaseRuleBusy(rule.id);
    }
  };

  const handleDeleteRule = async (rule: OptionsAlertRuleRecord) => {
    if (!isActiveAndMountedRef.current || !acquireRuleBusy(rule.id)) return;
    setActionBanner(null);
    const { controller, cleanup } = createLinkedAbortController(getLifecycleSignal());
    try {
      await deleteOptionsMonitorRule(rule.id, controller.signal);
      if (controller.signal.aborted || !isActiveAndMountedRef.current) return;
      setRules((prev) => prev.filter((item) => item.id !== rule.id));
      void loadStatus();
      setActionBanner({ type: "success", text: `已删除监控规则「${rule.name}」。` });
    } catch (cause) {
      if (controller.signal.aborted || isAbortError(cause) || !isActiveAndMountedRef.current) return;
      setActionBanner({ type: "error", text: `删除规则失败：${errorMessage(cause, "请重试")}` });
    } finally {
      cleanup();
      releaseRuleBusy(rule.id);
    }
  };

  const handleTogglePositionAlerts = async (pos: OptionsPositionRecord, checked: boolean) => {
    if (!isActiveAndMountedRef.current || !acquirePositionBusy(pos.id)) return;
    setActionBanner(null);
    const currentKey = positionsQueryKey;
    const { controller, cleanup } = createLinkedAbortController(getLifecycleSignal());
    try {
      const updated = await updateOptionsMonitorPosition(
        pos.id,
        {
          expected_revision: pos.revision,
          alerts_enabled: checked
        },
        controller.signal
      );
      if (controller.signal.aborted || !isActiveAndMountedRef.current) return;
      setPositionsSnapshot((prev) => {
        if (!prev || prev.queryKey !== currentKey) return prev;
        return {
          queryKey: prev.queryKey,
          items: prev.items.map((item) => (item.id === updated.id ? { ...updated, valuation: item.valuation } : item))
        };
      });
    } catch (cause) {
      if (controller.signal.aborted || isAbortError(cause) || !isActiveAndMountedRef.current) return;
      if (isConflictError(cause)) {
        setActionBanner({ type: "warning", text: `持仓 ${pos.symbol} 修订号冲突，已刷新最新台账。` });
        void loadPositions(positionStatusFilter, withValuation);
      } else {
        setActionBanner({ type: "error", text: `切换持仓提醒失败：${errorMessage(cause, "请重试")}` });
      }
    } finally {
      cleanup();
      releasePositionBusy(pos.id);
    }
  };

  const handleDeletePosition = async (pos: OptionsPositionRecord) => {
    if (!isActiveAndMountedRef.current || !acquirePositionBusy(pos.id)) return;
    setActionBanner(null);
    const currentKey = positionsQueryKey;
    const { controller, cleanup } = createLinkedAbortController(getLifecycleSignal());
    try {
      await deleteOptionsMonitorPosition(pos.id, controller.signal);
      if (controller.signal.aborted || !isActiveAndMountedRef.current) return;
      setPositionsSnapshot((prev) => {
        if (!prev || prev.queryKey !== currentKey) return prev;
        return {
          queryKey: prev.queryKey,
          items: prev.items.filter((item) => item.id !== pos.id)
        };
      });
      void loadStatus();
      setActionBanner({ type: "success", text: `已删除持仓 ${pos.symbol}。` });
    } catch (cause) {
      if (controller.signal.aborted || isAbortError(cause) || !isActiveAndMountedRef.current) return;
      setActionBanner({ type: "error", text: `删除持仓失败：${errorMessage(cause, "请重试")}` });
    } finally {
      cleanup();
      releasePositionBusy(pos.id);
    }
  };

  const handleRuleConflictRefresh = useCallback(async (ruleId: string) => {
    const [freshRules] = await Promise.all([loadRules(), loadStatus()]);
    if (!isActiveAndMountedRef.current) return;
    if (!freshRules) {
      setRuleModalState((prev) => ({
        ...prev,
        conflictNotice: "规则版本冲突（HTTP 409），刷新最新规则失败，请关闭弹窗并手动刷新后重试。"
      }));
      return;
    }
    const latest = freshRules.find((item) => item.id === ruleId);
    if (!latest) {
      setRuleModalState({ open: false, editing: null, conflictNotice: null });
      setActionBanner({ type: "warning", text: "该监控规则已被删除或变更，已自动关闭编辑器并刷新列表。" });
      return;
    }
    setRuleModalState({
      open: true,
      editing: latest,
      conflictNotice: `规则版本冲突（HTTP 409），已同步最新规则（v${latest.revision}），请核对新版数据后再提交。`
    });
  }, [loadRules, loadStatus]);

  const handlePositionConflictRefresh = useCallback(async (posId: string) => {
    const [freshPositions] = await Promise.all([loadPositions(positionStatusFilter, withValuation), loadStatus()]);
    if (!isActiveAndMountedRef.current) return;
    if (!freshPositions) {
      setPositionModalState((prev) => ({
        ...prev,
        conflictNotice: "持仓版本冲突（HTTP 409），刷新最新持仓失败，请关闭弹窗并手动刷新后重试。"
      }));
      return;
    }
    const latest = freshPositions.find((item) => item.id === posId);
    if (!latest || latest.status !== "open") {
      setQueuedDraft(null);
      setPositionModalState({ open: false, editing: null, draft: null, conflictNotice: null });
      setActionBanner({ type: "warning", text: "该持仓记录已变更、已平仓或已删除，已自动关闭编辑器并刷新最新台账。" });
      return;
    }
    setPositionModalState({
      open: true,
      editing: latest,
      draft: null,
      conflictNotice: `持仓版本冲突（HTTP 409），已同步最新持仓（v${latest.revision}），请核对新版数据后再提交。`
    });
  }, [loadPositions, loadStatus, positionStatusFilter, withValuation]);

  const handleCloseConflictRefresh = useCallback(async (posId: string) => {
    const [freshPositions] = await Promise.all([loadPositions(positionStatusFilter, withValuation), loadStatus()]);
    if (!isActiveAndMountedRef.current) return;
    if (!freshPositions) {
      setClosingModalState((prev) => (prev ? {
        ...prev,
        conflictNotice: "持仓修订号冲突（HTTP 409），刷新最新持仓失败，请关闭弹窗并手动刷新后重试。"
      } : null));
      return;
    }
    const latest = freshPositions.find((item) => item.id === posId);
    if (!latest || latest.status !== "open") {
      setClosingModalState(null);
      setActionBanner({ type: "warning", text: "该持仓已平仓、已到期或已删除，已自动关闭平仓弹窗并刷新台账。" });
      return;
    }
    setClosingModalState({
      position: latest,
      conflictNotice: `持仓修订号冲突（HTTP 409），已同步最新持仓（v${latest.revision}），请核对新版数据后再提交平仓。`
    });
  }, [loadPositions, loadStatus, positionStatusFilter, withValuation]);

  const openPositionDepth = (pos: OptionsPositionRecord) => {
    const qty = parseDecimalStr(pos.quantity_contracts);
    const unit = parseDecimalStr(pos.unit);
    onOpenDepth({
      exchange: pos.exchange,
      underlying: pos.underlying,
      symbol: pos.symbol,
      side: pos.side,
      // 平仓方向：卖方平仓需买入（扫卖盘），买方平仓需卖出（扫买盘）
      orderSide: pos.position_side === "short" ? "buy" : "sell",
      orderQty: qty,
      unit: unit ?? undefined,
      settlementType: pos.settlement_type,
      quoteCurrency: pos.exchange === "okx" ? pos.underlying : "USDT",
      settleCurrency: pos.exchange === "okx" ? pos.underlying : "USDT",
      autoLoadDepth: true
    });
  };

  const jumpToUnknownEvents = () => {
    setEventSourceFilter("all");
    setEventDeliveryFilter("delivery_unknown");
    setEventsSnapshot(null);
    setEventsErrorState(null);
    setSubView("events");
  };

  // 严格区分配置模式（effective_mode）与后台循环实际运行态（running）
  const modeBadge = useMemo(() => {
    if (!status) return null;
    if (status.effective_mode === "live") {
      if (status.running) {
        return <Tag className="options-radar-status-tag options-radar-tag-sell-strong">飞书实发运行中</Tag>;
      }
      return <Tag className="options-radar-status-tag options-radar-tag-warning">飞书实发已配置 · 后台未运行</Tag>;
    }
    if (status.effective_mode === "shadow") {
      if (status.running) {
        return <Tag className="options-radar-status-tag options-radar-tag-warning">纯影子观察（落库不发飞书）</Tag>;
      }
      return <Tag className="options-radar-status-tag options-radar-tag-warning">纯影子已配置 · 后台未运行</Tag>;
    }
    return <Tag className="options-radar-status-tag options-radar-tag-neutral">已停用</Tag>;
  }, [status]);

  const testNotifyGateHint = useMemo(() => {
    if (!status) return null;
    const reasons: string[] = [];
    if (!status.feishu_webhook_configured) reasons.push("服务端未配置飞书 Webhook");
    if (!status.feishu_live_send_enabled) reasons.push("未开启飞书实发总闸（FEISHU_LIVE_SEND_ENABLED=false）");
    if (!status.env_notify_enabled) reasons.push("未开启期权监控实发开关（OPTIONS_RADAR_MONITOR_NOTIFY_ENABLED=false）");
    return reasons.length ? reasons.join("；") : null;
  }, [status]);

  const visiblePositions = positionsSnapshot?.queryKey === positionsQueryKey ? positionsSnapshot.items : [];
  const visiblePositionsError = positionsErrorState?.queryKey === positionsQueryKey ? positionsErrorState.message : null;
  const visibleEvents = eventsSnapshot?.queryKey === eventsQueryKey ? eventsSnapshot.items : [];
  const visibleEventsError = eventsErrorState?.queryKey === eventsQueryKey ? eventsErrorState.message : null;

  const positionsBadgeCount = status?.positions_open
    ?? (positionsSnapshot?.queryKey.startsWith("open|") ? positionsSnapshot.items.length : 0);

  const ruleColumns: ColumnsType<OptionsAlertRuleRecord> = [
    {
      title: "启用",
      dataIndex: "enabled",
      width: 72,
      render: (enabled: boolean, rule) => (
        <Switch
          size="small"
          aria-label={`启用规则 ${rule.name}`}
          checked={enabled}
          loading={busyRuleIds.has(rule.id)}
          disabled={busyRuleIds.has(rule.id)}
          onChange={(checked) => void handleToggleRule(rule, checked)}
        />
      )
    },
    {
      title: "规则名称",
      dataIndex: "name",
      render: (name: string, rule) => (
        <div className="options-radar-cell-stack">
          <Typography.Text strong>{name}</Typography.Text>
          <Typography.Text type="secondary" className="options-radar-subtext">
            v{rule.revision} · 更新 {formatOptionTime(rule.updated_at_ms)}
          </Typography.Text>
        </div>
      )
    },
    {
      title: "策略类型",
      dataIndex: "rule_type",
      render: (ruleType: RuleType) => (
        <Tag className="options-put-signal">{RULE_TYPE_LABELS[ruleType] ?? ruleType}</Tag>
      )
    },
    {
      title: "标的 / 交易所",
      render: (_, rule) => (
        <Space size={4} wrap>
          <Tag>{rule.underlying}</Tag>
          <Tag>{formatExchangeLabel(rule.exchange)}</Tag>
        </Space>
      )
    },
    {
      title: "触发条件摘要",
      render: (_, rule) => (
        <Typography.Text className="options-monitor-summary-text">{summarizeRuleParams(rule)}</Typography.Text>
      )
    },
    {
      title: "冷却 / 确认",
      render: (_, rule) => `冷却 ${rule.cooldown_minutes}m · 连续 ${rule.confirm_hits} 次`
    },
    {
      title: "操作",
      key: "actions",
      render: (_, rule) => {
        const isRowBusy = busyRuleIds.has(rule.id);
        return (
          <Space size={6}>
            <Button
              size="small"
              onClick={() => setRuleModalState({ open: true, editing: rule, conflictNotice: null })}
              disabled={isRowBusy}
            >
              编辑
            </Button>
            <Popconfirm
              title={`确认删除规则「${rule.name}」？`}
              okText="确认删除"
              cancelText="取消"
              onConfirm={() => void handleDeleteRule(rule)}
            >
              <Button size="small" danger loading={isRowBusy} disabled={isRowBusy}>删除</Button>
            </Popconfirm>
          </Space>
        );
      }
    }
  ];

  const positionColumns: ColumnsType<OptionsPositionRecord> = [
    {
      title: "合约与结算",
      dataIndex: "symbol",
      render: (symbol: string, pos) => {
        const isInverse = pos.settlement_type === "inverse" || pos.exchange === "okx";
        return (
          <div className="options-radar-symbol-cell">
            <Space size={4} wrap>
              <Tag className="options-put-signal">{formatExchangeLabel(pos.exchange)}</Tag>
              <Typography.Text strong>{symbol}</Typography.Text>
            </Space>
            <Space size={4} wrap>
              <Tag className={isInverse ? "options-radar-tag-warning" : "options-radar-tag-neutral"}>
                {isInverse ? "币本位反向结算" : "USDT 现金交割"}
              </Tag>
              {!pos.contract_verified && (
                <Tag className="options-radar-tag-warning">未核验合约 · 仅到期提醒</Tag>
              )}
              {pos.alerts_config_corrupted && (
                <Tag className="options-radar-tag-alert">提醒配置异常</Tag>
              )}
            </Space>
          </div>
        );
      }
    },
    {
      title: "方向与仓位",
      render: (_, pos) => {
        const qty = parseDecimalStr(pos.quantity_contracts);
        const unit = parseDecimalStr(pos.unit);
        const covered = qty !== null && unit !== null ? qty * unit : null;
        return (
          <div className="options-radar-cell-stack">
            <Space size={4} wrap>
              <Tag className={pos.position_side === "short" ? "options-radar-tag-sell" : "options-radar-tag-buy"}>
                {pos.position_side === "short" ? "卖方 Short" : "买方 Long"} · {pos.side}
              </Tag>
              <Typography.Text>K {formatDecimalStr(pos.strike, 2)}</Typography.Text>
            </Space>
            <Typography.Text type="secondary" className="options-radar-subtext">
              {formatDecimalStr(pos.quantity_contracts, 6)} 张 · 折合 {formatDecimalStr(covered, 6)} {pos.underlying}
            </Typography.Text>
          </div>
        );
      }
    },
    {
      title: "入场成本",
      render: (_, pos) => {
        const isInverse = pos.settlement_type === "inverse" || pos.exchange === "okx";
        const nativeEntry = parseDecimalStr(pos.entry_native_price);
        return (
          <div className="options-radar-cell-stack">
            {isInverse ? (
              nativeEntry !== null ? (
                <>
                  <Typography.Text strong>{formatDecimalStr(pos.entry_native_price, 8)} {pos.underlying}</Typography.Text>
                  <Typography.Text type="secondary" className="options-radar-subtext">
                    ≈ {formatDecimalStr(pos.entry_price_usd, 2)} USD（登记口径）
                  </Typography.Text>
                </>
              ) : (
                <>
                  <Tag className="options-radar-tag-warning">原币成本未知</Tag>
                  <Typography.Text type="secondary" className="options-radar-subtext">
                    {formatDecimalStr(pos.entry_price_usd, 2)} USD（禁用原币止盈止损）
                  </Typography.Text>
                </>
              )
            ) : (
              <Typography.Text strong>{formatDecimalStr(pos.entry_price_usd, 4)} USDT</Typography.Text>
            )}
            <Typography.Text type="secondary" className="options-radar-subtext">
              开仓费 {formatDecimalStr(pos.entry_fee_amount, 8)} {pos.entry_fee_currency}
            </Typography.Text>
          </div>
        );
      }
    },
    {
      title: positionStatusFilter === "open" ? "实时估值（一档价）" : "结转 / 平仓记录",
      render: (_, pos) => {
        const isInverse = pos.settlement_type === "inverse" || pos.exchange === "okx";
        if (pos.status === "closed") {
          return (
            <div className="options-radar-cell-stack">
              <Typography.Text strong>
                平仓价 {formatDecimalStr(pos.close_price, 8)} {pos.close_price_currency ?? ""}
              </Typography.Text>
              <Typography.Text type="secondary" className="options-radar-subtext">
                {pos.close_fee_known
                  ? `平仓费 ${formatDecimalStr(pos.close_fee_amount, 8)} ${pos.close_price_currency ?? ""}`
                  : "平仓费未知"}
              </Typography.Text>
              {pos.closed_at_ms && (
                <Typography.Text type="secondary" className="options-radar-subtext">
                  平仓时间 {formatOptionTime(pos.closed_at_ms)}
                </Typography.Text>
              )}
            </div>
          );
        }
        if (pos.status === "expired") {
          return (
            <div className="options-radar-cell-stack">
              <Tag className="options-radar-tag-neutral">已到期归档</Tag>
              <Typography.Text type="secondary" className="options-radar-subtext">
                到期 {formatOptionTime(pos.expiry_ms)}
              </Typography.Text>
            </div>
          );
        }
        const val = pos.valuation;
        if (!val) {
          return (
            <Typography.Text type="secondary">
              {withValuation ? "暂无实时估值" : "已关闭实时估值"}
            </Typography.Text>
          );
        }
        if (!val.quote_available) {
          return (
            <div className="options-radar-cell-stack">
              <Typography.Text type="secondary">一档报价暂不可用</Typography.Text>
              {val.warnings.length > 0 && (
                <Typography.Text type="secondary" className="options-radar-subtext">
                  {val.warnings.join("；")}
                </Typography.Text>
              )}
            </div>
          );
        }
        const pctLabel = pos.position_side === "short" ? "占入场权利金" : "盈亏率";
        const pnlPctClass = val.pnl_pct != null && val.pnl_pct < 0 ? "options-arb-stress-negative" : undefined;
        return (
          <div className="options-radar-cell-stack">
            {isInverse ? (
              <>
                <Space size={6} wrap>
                  <Typography.Text strong className={pnlPctClass}>
                    {formatSignedDecimalStr(val.unrealized_pnl_native, 6)} {pos.underlying}
                  </Typography.Text>
                  <Typography.Text strong className={pnlPctClass}>
                    {formatDecimalPercent(val.pnl_pct, 2, true)}（原币真源 · {pctLabel}）
                  </Typography.Text>
                </Space>
                <Typography.Text type="secondary" className="options-radar-subtext">
                  ≈ {formatSignedDecimalStr(val.unrealized_pnl_usd, 2)} USD（按当前指数折算） · 平仓估算 {formatDecimalStr(val.close_native_price, 6)} {pos.underlying}
                </Typography.Text>
              </>
            ) : (
              <>
                <Space size={6} wrap>
                  <Typography.Text strong className={pnlPctClass}>
                    {formatSignedDecimalStr(val.unrealized_pnl_usd, 2)} USDT
                  </Typography.Text>
                  <Typography.Text strong className={pnlPctClass}>
                    {formatDecimalPercent(val.pnl_pct, 2, true)}（{pctLabel}）
                  </Typography.Text>
                </Space>
                <Typography.Text type="secondary" className="options-radar-subtext">
                  平仓一档估算 {formatDecimalStr(val.close_price_usd, 4)} USDT
                </Typography.Text>
              </>
            )}
            <Space size={4} wrap>
              <Typography.Text type="secondary" className="options-radar-subtext">
                一档买/卖价估算，深度未知
              </Typography.Text>
              {val.stale && <Tag className="options-radar-tag-warning">行情陈旧</Tag>}
            </Space>
            {val.warnings.length > 0 && (
              <Typography.Text type="secondary" className="options-radar-subtext">
                提示：{val.warnings.join("；")}
              </Typography.Text>
            )}
          </div>
        );
      }
    },
    {
      title: "到期与实值安全垫",
      render: (_, pos) => {
        const val = pos.valuation;
        const dteHours = val?.dte_hours ?? (pos.expiry_ms - Date.now()) / 3_600_000;
        const itmMeta = ITM_STATUS_META[val?.itm_status ?? "unknown"];
        return (
          <div className="options-radar-cell-stack">
            <Typography.Text>{formatDteCountdown(dteHours)}</Typography.Text>
            <Typography.Text type="secondary" className="options-radar-subtext">
              到期 {formatOptionTime(pos.expiry_ms)}
            </Typography.Text>
            {pos.status === "open" && (
              <Space size={4} wrap>
                <Tag className={itmMeta.className}>{itmMeta.label}</Tag>
                {val?.distance_to_strike_pct != null && (
                  <Typography.Text type="secondary" className="options-radar-subtext">
                    距行权 {formatDecimalPercent(val.distance_to_strike_pct, 2, true)}
                  </Typography.Text>
                )}
                {val?.abs_delta != null && (
                  <Typography.Text type="secondary" className="options-radar-subtext">
                    |Δ| {formatDecimalStr(val.abs_delta, 2)}
                  </Typography.Text>
                )}
              </Space>
            )}
          </div>
        );
      }
    },
    {
      title: "提醒阈值",
      render: (_, pos) => {
        const isShort = pos.position_side === "short";
        const shortSuffix = isShort ? "（占入场权利金）" : "";
        const thresholds: string[] = [];
        if (parseDecimalStr(pos.take_profit_pct) !== null) {
          thresholds.push(`止盈 ${formatDecimalPercent(pos.take_profit_pct, 4)}${shortSuffix}`);
        }
        if (parseDecimalStr(pos.stop_loss_pct) !== null) {
          thresholds.push(`止损 ${formatDecimalPercent(pos.stop_loss_pct, 4)}${shortSuffix}`);
        }
        if (parseDecimalStr(pos.itm_alert_buffer_pct) !== null) {
          thresholds.push(`安全垫 ${formatDecimalPercent(pos.itm_alert_buffer_pct, 4)}`);
        }
        if (pos.max_abs_delta_alert != null) thresholds.push(`|Δ| ≥ ${formatDecimalStr(pos.max_abs_delta_alert, 2)}`);
        if (pos.remind_dte_hours.length) thresholds.push(`到期 ${pos.remind_dte_hours.join("/")}h`);
        const isRowBusy = busyPositionIds.has(pos.id);
        return (
          <div className="options-radar-cell-stack">
            {pos.status === "open" && (
              <Space size={6}>
                <Switch
                  size="small"
                  aria-label={`启用持仓提醒 ${pos.symbol}`}
                  checked={pos.alerts_enabled}
                  loading={isRowBusy}
                  disabled={isRowBusy}
                  onChange={(checked) => void handleTogglePositionAlerts(pos, checked)}
                />
                <Typography.Text type="secondary" className="options-radar-subtext">
                  冷却 {pos.cooldown_minutes}m
                </Typography.Text>
              </Space>
            )}
            <Typography.Text type="secondary" className="options-radar-subtext">
              {thresholds.join(" · ") || "仅默认到期推进"}
            </Typography.Text>
          </div>
        );
      }
    },
    {
      title: "操作",
      key: "actions",
      render: (_, pos) => {
        const isRowBusy = busyPositionIds.has(pos.id);
        return (
          <Space size={4} wrap>
            {pos.status === "open" && (
              <>
                <Button
                  size="small"
                  onClick={() => {
                    setQueuedDraft(null);
                    setPositionModalState({ open: true, editing: pos, draft: null, conflictNotice: null });
                  }}
                  disabled={isRowBusy}
                >
                  编辑阈值
                </Button>
                <Button
                  size="small"
                  type="primary"
                  ghost
                  onClick={() => setClosingModalState({ position: pos, conflictNotice: null })}
                  disabled={isRowBusy}
                >
                  整笔平仓
                </Button>
              </>
            )}
            <Button size="small" onClick={() => openPositionDepth(pos)}>
              10 档盘口
            </Button>
            <Popconfirm
              title={`确认删除持仓 ${pos.symbol}？`}
              okText="确认删除"
              cancelText="取消"
              onConfirm={() => void handleDeletePosition(pos)}
            >
              <Button size="small" danger loading={isRowBusy} disabled={isRowBusy}>删除</Button>
            </Popconfirm>
          </Space>
        );
      }
    }
  ];

  const eventColumns: ColumnsType<OptionsAlertEventRecord> = [
    {
      title: "时间",
      dataIndex: "created_at_ms",
      render: (createdAtMs: number, ev) => (
        <div className="options-radar-cell-stack">
          <Typography.Text>{formatOptionTime(createdAtMs)}</Typography.Text>
          {ev.delivered_at_ms && (
            <Typography.Text type="secondary" className="options-radar-subtext">
              送达 {formatOptionTime(ev.delivered_at_ms)}
            </Typography.Text>
          )}
        </div>
      )
    },
    {
      title: "级别 / 投递状态",
      render: (_, ev) => {
        const sev = SEVERITY_META[ev.severity] ?? SEVERITY_META.info;
        const del = DELIVERY_STATUS_META[ev.delivery_status] ?? DELIVERY_STATUS_META.shadow;
        return (
          <Space size={4} wrap>
            <Tag className={sev.className}>{sev.label}</Tag>
            <Tag className={del.className}>{del.label}</Tag>
          </Space>
        );
      }
    },
    {
      title: "来源 / 合约",
      render: (_, ev) => (
        <div className="options-radar-cell-stack">
          <Space size={4} wrap>
            <Tag>{SOURCE_TYPE_LABELS[ev.source_type] ?? ev.source_type}</Tag>
            {ev.exchange && <Tag>{formatExchangeLabel(ev.exchange)}</Tag>}
            {ev.underlying && <Tag>{ev.underlying}</Tag>}
          </Space>
          {ev.symbol && <Typography.Text type="secondary" className="options-radar-subtext">{ev.symbol}</Typography.Text>}
        </div>
      )
    },
    {
      title: "标题",
      dataIndex: "title",
      render: (title: string) => <Typography.Text strong>{title}</Typography.Text>
    },
    {
      title: "受控错误码",
      dataIndex: "delivery_error",
      render: (code: string) => (
        code ? <Tag className="options-radar-tag-alert">{code}</Tag> : <Typography.Text type="secondary">—</Typography.Text>
      )
    }
  ];

  return (
    <div className="options-put-pane options-monitor-tab" aria-label="期权监控与持仓工作区">
      <Card size="small" className="options-put-workbench" aria-label="期权监控状态总览">
        <div className="options-monitor-status-head">
          <Space size={8} wrap>
            <Typography.Title level={5} style={{ margin: 0 }}>飞书监控与持仓提醒</Typography.Title>
            {modeBadge}
            {status?.running && <Tag className="options-radar-tag-sell">后台循环运行中</Tag>}
            {status && !status.running && status.effective_mode !== "disabled" && (
              <Tag className="options-radar-tag-warning">后台循环未运行</Tag>
            )}
            {status?.in_quiet_hours && <Tag className="options-radar-tag-buy">静默时段中（UTC+8）</Tag>}
            {status && !status.env_monitor_enabled && (
              <Typography.Text type="secondary" className="options-radar-subtext">
                环境变量未开启后台循环（OPTIONS_RADAR_MONITOR_ENABLED=false）
              </Typography.Text>
            )}
            {statusLoading && <Spin size="small" />}
          </Space>

          <Space size={8} wrap>
            <Space size={6}>
              <Typography.Text type="secondary">总开关</Typography.Text>
              <Switch
                aria-label="期权监控总开关"
                checked={Boolean(status?.settings.enabled)}
                loading={masterToggling}
                disabled={!status || masterToggling || settingsModalOpen}
                onChange={(checked) => void handleToggleMaster(checked)}
              />
            </Space>
            <Button
              onClick={() => setSettingsModalOpen(true)}
              disabled={!status || masterToggling}
            >
              监控设置
            </Button>
            <Tooltip
              title={
                !statusLoaded
                  ? "正在获取服务端冷却状态…"
                  : (testNotifyGateHint ?? "发送一条受 60 秒冷却保护的飞书测试消息")
              }
            >
              <Button
                onClick={() => void handleTestNotify()}
                loading={testSending}
                disabled={!statusLoaded || !status || testSending || testCooldown > 0}
              >
                {testCooldown > 0 ? `测试飞书推送 (${testCooldown}s)` : "测试飞书推送"}
              </Button>
            </Tooltip>
          </Space>
        </div>

        {testNotifyGateHint && (
          <Typography.Text type="secondary" className="options-radar-subtext">
            当前推送门禁提示：{testNotifyGateHint}
          </Typography.Text>
        )}

        {statusError && (
          <Alert
            type="error"
            showIcon
            message={`监控状态加载失败：${statusError}`}
            action={<Button size="small" onClick={() => void loadStatus()}>重试</Button>}
          />
        )}

        {actionBanner && (
          <Alert
            type={actionBanner.type}
            showIcon
            closable
            onClose={() => setActionBanner(null)}
            message={actionBanner.text}
          />
        )}

        {status && status.delivery_unknown_count > 0 && (
          <Alert
            type="warning"
            showIcon
            message={`存在 ${status.delivery_unknown_count} 条投递结果未知记录，系统不盲重发`}
            description="为避免网络超时造成飞书重复轰炸，系统不会自动重发 delivery_unknown 记录；请核对飞书群实际接收情况。"
            action={<Button size="small" onClick={jumpToUnknownEvents}>查看未知记录</Button>}
          />
        )}

        {status && status.last_cycle_ok === false && status.last_cycle_error && (
          <Alert
            type="error"
            showIcon
            message={`最近一轮后台巡检异常：${status.last_cycle_error}`}
          />
        )}

        {status && (
          <div className="options-radar-kpi-grid">
            <div className="options-radar-kpi">
              <span className="options-radar-kpi-label">活跃监控规则</span>
              <strong className="options-radar-kpi-value">
                {status.rules_enabled} / {status.rules_total}
              </strong>
              <span className="options-radar-kpi-sub">上限 {MAX_ALERT_RULES} 条</span>
            </div>
            <div className="options-radar-kpi">
              <span className="options-radar-kpi-label">活跃持仓</span>
              <strong className="options-radar-kpi-value">{status.positions_open}</strong>
              <span className="options-radar-kpi-sub">
                累计 {status.positions_total} 笔 · 活跃上限 {MAX_OPEN_POSITIONS} 笔
              </span>
            </div>
            <div className="options-radar-kpi">
              <span className="options-radar-kpi-label">待确认投递</span>
              <strong
                className={`options-radar-kpi-value${status.delivery_unknown_count > 0 ? " options-arb-stress-negative" : ""}`}
              >
                {status.delivery_unknown_count}
              </strong>
              <span className="options-radar-kpi-sub">超时/模糊错误绝不盲重发</span>
            </div>
            <div className="options-radar-kpi">
              <span className="options-radar-kpi-label">最近成功推送 / 轮询</span>
              <strong className="options-radar-kpi-value">
                {status.last_sent_at_ms ? formatOptionTime(status.last_sent_at_ms) : "暂无推送"}
              </strong>
              <span className="options-radar-kpi-sub">
                最近轮询 {status.last_cycle_finished_at_ms ? formatOptionTime(status.last_cycle_finished_at_ms) : "尚未执行"}
              </span>
            </div>
            <div className="options-radar-kpi">
              <span className="options-radar-kpi-label">静默时段（UTC+8）</span>
              <strong className="options-radar-kpi-value">
                {status.settings.quiet_hours_enabled
                  ? `${String(status.settings.quiet_start_hour_utc8).padStart(2, "0")}:00 - ${String(status.settings.quiet_end_hour_utc8).padStart(2, "0")}:00`
                  : "未开启"}
              </strong>
              <span className="options-radar-kpi-sub">
                {status.settings.quiet_hours_enabled
                  ? (status.settings.quiet_allow_critical ? "critical 穿透静默" : "静默期间拦截全部")
                  : `轮询 ${status.settings.poll_interval_seconds}s · 每轮上限 ${status.settings.max_notifications_per_cycle} 条`}
              </span>
            </div>
          </div>
        )}
      </Card>

      <Card size="small" className="options-put-workbench">
        <div className="options-put-pane-toolbar">
          <div className="options-monitor-subview-scroll">
            <Segmented<MonitorSubView>
              aria-label="监控子视图"
              value={subView}
              onChange={setSubView}
              onFocus={(event) => {
                if (typeof event.target?.scrollIntoView === "function") {
                  event.target.scrollIntoView({ block: "nearest", inline: "nearest" });
                }
              }}
              options={[
                { value: "rules", label: `监控规则 (${rulesLoaded ? rules.length : status?.rules_total ?? 0})` },
                { value: "positions", label: `买卖持仓台账 (${positionsBadgeCount})` },
                { value: "events", label: "告警与影子记录" }
              ]}
            />
          </div>
          {subView === "rules" && (
            <Space wrap>
              <Button
                type="primary"
                disabled={rules.length >= MAX_ALERT_RULES}
                onClick={() => setRuleModalState({ open: true, editing: null, conflictNotice: null })}
              >
                新建监控规则
              </Button>
              <Button icon={<ReloadOutlined aria-hidden />} loading={rulesLoading} onClick={() => void loadRules()}>
                刷新规则
              </Button>
            </Space>
          )}
          {subView === "positions" && (
            <Space wrap>
              <Segmented<PositionStatus>
                aria-label="持仓状态筛选"
                value={positionStatusFilter}
                onChange={(val) => setPositionStatusFilter(val)}
                options={[
                  { value: "open", label: "进行中" },
                  { value: "closed", label: "已平仓" },
                  { value: "expired", label: "已到期" }
                ]}
              />
              {positionStatusFilter === "open" && (
                <Space size={6}>
                  <Switch
                    size="small"
                    aria-label="实时一档估值"
                    checked={withValuation}
                    onChange={(checked) => setWithValuation(checked)}
                  />
                  <Typography.Text type="secondary">实时一档估值</Typography.Text>
                </Space>
              )}
              <Button
                type="primary"
                disabled={(status?.positions_open ?? 0) >= MAX_OPEN_POSITIONS}
                onClick={() => {
                  setQueuedDraft(null);
                  setPositionModalState({ open: true, editing: null, draft: null, conflictNotice: null });
                }}
              >
                登记持仓
              </Button>
              <Button
                icon={<ReloadOutlined aria-hidden />}
                loading={positionsLoading}
                onClick={() => void loadPositions(positionStatusFilter, withValuation)}
              >
                刷新持仓
              </Button>
            </Space>
          )}
          {subView === "events" && (
            <Space wrap>
              <Select<AlertSourceType | "all">
                aria-label="事件来源筛选"
                value={eventSourceFilter}
                style={{ width: 132 }}
                onChange={setEventSourceFilter}
                options={[
                  { value: "all", label: "全部来源" },
                  { value: "rule", label: "监控规则" },
                  { value: "position", label: "持仓提醒" },
                  { value: "test", label: "测试推送" }
                ]}
              />
              <Select<DeliveryStatus | "all">
                aria-label="投递状态筛选"
                value={eventDeliveryFilter}
                style={{ width: 150 }}
                onChange={setEventDeliveryFilter}
                options={[
                  { value: "all", label: "全部投递状态" },
                  { value: "sent", label: "已推送 (sent)" },
                  { value: "shadow", label: "纯影子 (shadow)" },
                  { value: "delivery_unknown", label: "投递未知 (unknown)" },
                  { value: "failed", label: "失败 (failed)" }
                ]}
              />
              <Button
                icon={<ReloadOutlined aria-hidden />}
                loading={eventsLoading}
                onClick={() => void loadEvents(eventSourceFilter, eventDeliveryFilter)}
              >
                刷新记录
              </Button>
            </Space>
          )}
        </div>

        {subView === "rules" && (
          <section className="options-put-pane" aria-label="监控规则列表">
            {rulesError && <Alert type="error" showIcon message={rulesError} />}
            <Table<OptionsAlertRuleRecord>
              size="small"
              rowKey="id"
              loading={rulesLoading}
              columns={ruleColumns}
              dataSource={rules}
              pagination={{ pageSize: 10, hideOnSinglePage: true }}
              scroll={{ x: "max-content" }}
              locale={{ emptyText: "暂未配置监控规则，点击「新建监控规则」添加 6 类策略提醒" }}
            />
          </section>
        )}

        {subView === "positions" && (
          <section className="options-put-pane" aria-label="买卖持仓台账">
            {positionStatusFilter === "open" && (
              <Alert
                type="info"
                showIcon
                message="估值与结算口径说明"
                description="实时估值按平仓方向一档最优价（卖方取卖一 ask / 买方取买一 bid）估算，整仓深度未知；OKX 反向合约一律以原币（BTC/ETH）盈亏率为止盈止损唯一真源，USD 金额按当前指数折算；卖方盈亏率标明「占入场权利金」。"
              />
            )}
            {visiblePositionsError && <Alert type="error" showIcon message={visiblePositionsError} />}
            <Table<OptionsPositionRecord>
              size="small"
              rowKey="id"
              loading={positionsLoading}
              columns={positionColumns}
              dataSource={visiblePositions}
              pagination={{ pageSize: 10, hideOnSinglePage: true }}
              scroll={{ x: "max-content" }}
              locale={{
                emptyText: positionStatusFilter === "open"
                  ? "暂无进行中的持仓，可点击「登记持仓」或从前 5 个期权分析页一键带入"
                  : "该状态下暂无持仓记录"
              }}
            />
          </section>
        )}

        {subView === "events" && (
          <section className="options-put-pane" aria-label="告警与影子记录">
            {visibleEventsError && <Alert type="error" showIcon message={visibleEventsError} />}
            <Table<OptionsAlertEventRecord>
              size="small"
              rowKey="id"
              loading={eventsLoading}
              columns={eventColumns}
              dataSource={visibleEvents}
              pagination={{ pageSize: 15, hideOnSinglePage: true }}
              scroll={{ x: "max-content" }}
              expandable={{
                expandedRowRender: (ev) => (
                  <div className="options-monitor-event-expand">
                    <Typography.Text type="secondary" className="options-radar-subtext">
                      触发类型：{ev.trigger_kind} · 事件键：{ev.event_key}
                    </Typography.Text>
                    <pre className="options-monitor-event-message">{ev.message_text}</pre>
                  </div>
                )
              }}
              locale={{ emptyText: "暂无告警或影子记录" }}
            />
          </section>
        )}
      </Card>

      {settingsModalOpen && status && (
        <MonitorSettingsModal
          initialSettings={status.settings}
          getLifecycleSignal={getLifecycleSignal}
          isActiveRef={isActiveAndMountedRef}
          onClose={() => setSettingsModalOpen(false)}
          onSaved={(saved) => {
            setSettingsModalOpen(false);
            setStatus((prev) => (prev ? {
              ...prev,
              effective_mode: deriveEffectiveMode(prev, saved.enabled),
              settings: saved
            } : prev));
            setActionBanner({ type: "success", text: "期权监控全局设置已保存。" });
            if (isActiveAndMountedRef.current) {
              void loadStatus();
            }
          }}
        />
      )}

      {ruleModalState.open && (
        <RuleEditorModal
          key={ruleModalState.editing ? `edit-${ruleModalState.editing.id}-${ruleModalState.editing.revision}` : "new-rule"}
          editingRule={ruleModalState.editing}
          conflictNotice={ruleModalState.conflictNotice}
          defaultExchange={defaultExchange}
          defaultUnderlying={defaultUnderlying}
          defaultCooldownMinutes={status?.settings.default_cooldown_minutes ?? 60}
          getLifecycleSignal={getLifecycleSignal}
          isActiveRef={isActiveAndMountedRef}
          onClose={() => setRuleModalState({ open: false, editing: null, conflictNotice: null })}
          onSaved={() => {
            const wasEdit = Boolean(ruleModalState.editing);
            setRuleModalState({ open: false, editing: null, conflictNotice: null });
            setActionBanner({ type: "success", text: wasEdit ? "监控规则已更新。" : "监控规则已创建。" });
            if (isActiveAndMountedRef.current) {
              void loadRules();
              void loadStatus();
            }
          }}
          onConflictRefresh={handleRuleConflictRefresh}
        />
      )}

      {positionModalState.open && (
        <PositionEditorModal
          key={
            positionModalState.editing
              ? `edit-${positionModalState.editing.id}-${positionModalState.editing.revision}`
              : `new-${positionModalState.draft?.nonce ?? 0}`
          }
          editingPosition={positionModalState.editing}
          draft={positionModalState.draft}
          conflictNotice={positionModalState.conflictNotice}
          queuedDraft={queuedDraft}
          defaultExchange={defaultExchange}
          defaultUnderlying={defaultUnderlying}
          getLifecycleSignal={getLifecycleSignal}
          isActiveRef={isActiveAndMountedRef}
          onAcceptQueuedDraft={() => {
            if (!queuedDraft) return;
            const nextDraft = queuedDraft;
            setQueuedDraft(null);
            setPositionModalState({
              open: true,
              editing: null,
              draft: nextDraft,
              conflictNotice: null
            });
          }}
          onDismissQueuedDraft={() => setQueuedDraft(null)}
          onClose={() => {
            setQueuedDraft(null);
            setPositionModalState({ open: false, editing: null, draft: null, conflictNotice: null });
          }}
          onSaved={() => {
            const wasEdit = Boolean(positionModalState.editing);
            setQueuedDraft(null);
            setPositionModalState({ open: false, editing: null, draft: null, conflictNotice: null });
            setActionBanner({ type: "success", text: wasEdit ? "持仓与提醒阈值已更新。" : "持仓已登记至监控台账。" });
            if (isActiveAndMountedRef.current) {
              setPositionStatusFilter("open");
              setPositionsSnapshot(null);
              void loadPositions("open", withValuation);
              void loadStatus();
            }
          }}
          onConflictRefresh={handlePositionConflictRefresh}
        />
      )}

      {closingModalState && (
        <ClosePositionModal
          key={`close-${closingModalState.position.id}-${closingModalState.position.revision}`}
          position={closingModalState.position}
          conflictNotice={closingModalState.conflictNotice}
          getLifecycleSignal={getLifecycleSignal}
          isActiveRef={isActiveAndMountedRef}
          onClose={() => setClosingModalState(null)}
          onClosed={() => {
            const sym = closingModalState.position.symbol;
            setClosingModalState(null);
            setActionBanner({ type: "success", text: `持仓 ${sym} 已完成整笔平仓。` });
            if (isActiveAndMountedRef.current) {
              void loadPositions(positionStatusFilter, withValuation);
              void loadStatus();
            }
          }}
          onConflictRefresh={handleCloseConflictRefresh}
        />
      )}
    </div>
  );
}
