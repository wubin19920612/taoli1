import type {
  AdlLevel,
  CardRiskLevel,
  CardState,
  CardToggleField,
  LiqLevel,
  PremiumSource,
  WebAstroCard,
} from "../../api/astroCards";

export function formatPct(val: number | null | undefined, digits = 2, signed = false): string {
  if (val === null || val === undefined || !Number.isFinite(val)) return "—";
  const sign = signed && val > 0 ? "+" : "";
  return `${sign}${val.toFixed(digits)}%`;
}

export function formatUsdt(val: number | null | undefined, digits = 1): string {
  if (val === null || val === undefined || !Number.isFinite(val)) return "—";
  return `${val.toLocaleString(undefined, {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  })} U`;
}

export function formatCompactNum(val: number | null | undefined, maxDigits = 4): string {
  if (val === null || val === undefined || !Number.isFinite(val)) return "—";
  return Number(val.toFixed(maxDigits)).toString();
}

export function formatCountdown(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds)) return "—";
  const clamped = Math.max(0, Math.floor(seconds));
  const h = Math.floor(clamped / 3600);
  const m = Math.floor((clamped % 3600) / 60);
  const s = clamped % 60;
  if (h > 0) {
    return `${h}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
  }
  return `${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
}

export function stateTagMeta(state: CardState): { label: string; color: string } {
  switch (state) {
    case "running":
      return { label: "运行可开", color: "green" };
    case "open_disabled":
      return { label: "已禁开/仅平", color: "blue" };
    case "close_disabled":
      return { label: "已禁平", color: "orange" };
    default:
      return { label: "已暂停", color: "default" };
  }
}

export function riskLevelMeta(level: CardRiskLevel): { label: string; color: string } {
  switch (level) {
    case "L0":
      return { label: "L0 刹车", color: "cyan" };
    case "L1":
      return { label: "L1 常规", color: "blue" };
    case "L2":
      return { label: "L2 运行态", color: "gold" };
    case "L3":
      return { label: "L3 高危实盘", color: "red" };
  }
}

export function liqLevelColor(level: LiqLevel): string | undefined {
  switch (level) {
    case "breached":
    case "danger":
      return "red";
    case "warn":
      return "orange";
    case "safe":
      return "green";
    default:
      return undefined;
  }
}

export function adlLevelMeta(level: AdlLevel): { label: string; color: string } {
  switch (level) {
    case "BLOCKED":
      return { label: "极高", color: "red" };
    case "HIGH":
      return { label: "高", color: "volcano" };
    case "MEDIUM":
      return { label: "中", color: "gold" };
    case "LOW":
      return { label: "低", color: "green" };
    default:
      return { label: "—", color: "default" };
  }
}

export function premiumSourceLabel(src: PremiumSource): string {
  switch (src) {
    case "native":
      return "交易所原生溢价";
    case "mark_index_calc":
      return "标价/指价推算";
    case "spot_zero":
      return "现货腿(0)";
    default:
      return "行情缺失";
  }
}

export function isL0Toggle(card: WebAstroCard, field: CardToggleField, nextValue: boolean): boolean {
  if (field === "disableOpen" && !card.disable_open && nextValue) return true;
  if (field === "status" && card.status && !nextValue && !card.holding) return true;
  return false;
}

export function toggleFieldLabel(field: CardToggleField): string {
  switch (field) {
    case "status":
      return "总开关(启用卡片)";
    case "disableOpen":
      return "禁止开仓";
    case "disableClose":
      return "禁止平仓";
  }
}

/** Triage 判定卡片变更是否可能影响 conflict_preview 动作分类（暂停空仓 vs 运行/持仓） */
export function cardConflictBucket(card: WebAstroCard): "paused_empty" | "active_or_holding" {
  if (!card.status && card.disable_open && !card.holding) {
    return "paused_empty";
  }
  return "active_or_holding";
}
