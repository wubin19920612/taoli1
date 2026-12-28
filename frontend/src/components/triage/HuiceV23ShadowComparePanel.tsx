import {
  CaretDownOutlined,
  CaretRightOutlined,
  CheckCircleOutlined,
  ExperimentOutlined,
  PlusCircleOutlined,
  StopOutlined,
  ThunderboltOutlined
} from "@ant-design/icons";
import { Button, Empty, Segmented, Space, Tag, Tooltip, Typography } from "antd";
import { useMemo, useState, type ReactNode } from "react";
import type {
  HuiceV23AddedRow,
  HuiceV23BlockedRow,
  HuiceV23EvalDetail,
  HuiceV23MatchedRow,
  HuiceV23RouteMeta,
  HuiceV23ShadowComparison,
  TriageDossierQuery
} from "../../api/triage";
import {
  formatAstroFunding,
  formatAstroFundingCapDetail,
  formatAstroFundingCapInline,
  formatAstroPremium,
  formatFundingIntervalLabel,
  isNearFundingCap
} from "../astro/AstroCardFormatters";
import "./HuiceV23ShadowComparePanel.css";

type CompareTab = "blocked" | "matched" | "added";

interface Props {
  shadow: HuiceV23ShadowComparison;
  onSelectRoute: (query: TriageDossierQuery) => void;
  variant?: "banner" | "sidebar";
  searchKeyword?: string;
  selectedRouteKey?: string | null;
}

const SUB_TRACK_TAG_COLOR: Record<string, string> = {
  SAME_EXCHANGE_USDC_PULSE: "purple",
  SAME_EXCHANGE_USDC_CARRY: "magenta",
  CROSS_USDC_ZERO_FX: "geekblue",
  DEX_ZERO_FEE_PULSE: "cyan",
  UNPRICED_LOCKED_TWAP: "gold",
  CORE45_RECALL: "volcano",
  MODE2_CONFLUENCE: "green",
  MODE3_INTERMEDIATE_HARVEST: "lime",
  MODE1_PULSE: "blue"
};

const SUB_TRACK_SHORT_LABEL: Record<string, string> = {
  MODE1_PULSE: "价差脉冲",
  MODE2_CONFLUENCE: "价差+吃息",
  MODE3_INTERMEDIATE_HARVEST: "切频收息",
  CORE45_RECALL: "Core45召回",
  SAME_EXCHANGE_USDC_PULSE: "同所UTA脉冲",
  SAME_EXCHANGE_USDC_CARRY: "同所UTA吃息",
  CROSS_USDC_ZERO_FX: "跨所双USDC",
  DEX_ZERO_FEE_PULSE: "0费DEX",
  UNPRICED_LOCKED_TWAP: "拍前锁息"
};

const SUB_TRACK_TOOLTIP: Record<string, string> = {
  MODE1_PULSE: "价差脉冲（MODE1_PULSE）：两所价格短时拉偏，主赚价差快速回归，不依赖长期扛资费。",
  MODE2_CONFLUENCE: "价差+吃息共振（MODE2_CONFLUENCE）：开仓价差与顺风资费同时有利，既吃回归也吃持仓资费。",
  MODE3_INTERMEDIATE_HARVEST: "切频收息（MODE3_INTERMEDIATE_HARVEST）：两腿结算周期错配（如 1h 对 4h/8h），利用高频腿多拍收息。",
  CORE45_RECALL: "Core45 洁净召回（CORE45_RECALL）：无黑名单/毒单/负息瑕疵且开仓价差 ≥ 0.80%，按真实单边挂单成本核算净收益 ≥ +0.45% 召回进 J 级。",
  SAME_EXCHANGE_USDC_PULSE: "同所 UTA 双稳币脉冲：同一交易所内 USDT 与 USDC/PERP 合约价差拉偏，共享保证金、零跨所强平风险、0 换汇费。",
  SAME_EXCHANGE_USDC_CARRY: "同所 UTA 双稳币吃息：同一交易所内 USDT 与 USDC/PERP 存在 ≥15bp/8h 高净资费差，双边挂单进场、零跨所强平。",
  CROSS_USDC_ZERO_FX: "跨所双 USDC 零换汇：双腿均为 USDC 永续（或王牌 RESOLVPERP），免跨稳定币换汇损耗。",
  DEX_ZERO_FEE_PULSE: "Lighter 0-Fee / 跨 DEX 脉冲：利用 Lighter 零手续费优势反挂一线所 Maker，盘口紧即可吃短平快价差。",
  UNPRICED_LOCKED_TWAP: "拍前锁息（UNPRICED_LOCKED_TWAP）：在 1h/4h 结算前 12~45 分钟锁定高确定性溢价资费，吃首拍确定性高息。"
};

const REJECT_CODE_TOOLTIP: Record<string, string> = {
  V23_BLACKLIST_DELIST: "下架/黑名单硬拦：标的命中退市公告、冲突合约或 Tier-D 禁用黑名单，严禁开新仓。",
  V23_TRADFI_CLOSED: "TradFi/亚太休市：股票/大宗永续处于对应交易所休市时段。",
  V23_RESET_BLACKOUT: "整点防踩踏：处于整点 :58~:01 结算窗口，盘口易瞬间抽干与插针。",
  V23_WIDE_BBO: "盘口过宽：较宽一侧的买一卖一点差 > 45bp，吃单滑点损耗过大。",
  V23_LOW_LIQ: "流动性不足：较薄一侧 24h 成交额 < 20 万 U，容易被大单砸穿或难以平仓。",
  V23_TOXIC_VEL: "1m 毒单急拉：最近 1 分钟价差剧烈异动，挂单易遭遇逆向选择（被毒单打穿）。",
  V23_COLLAR_OR_INDEX: "毒指数/HIP-3 撞板：跨所指数严重撕裂或 HIP-3 原生溢价触发 -4.85% 涨跌停封锁。",
  V23_ANCHOR_DRIFT: "基线 P50 漂移：非顺风吃息标的 24h 中位价差 |P50| > 0.45%，说明高价差是常态基差而非短时回归脉冲。",
  V23_VSTAR_LOW: "预期净收益 V* 不足：扣除往返手续费、滑点与基线 P50 后，v2.3 核算的净收益低于进场观察线（+0.55%）。",
  V23_STALE_OR_MISSING: "行情缺失或过期：该路线至少一侧缺少实时报价，或真 USDC 合约缺少有效实时汇率折算。",
  V23_DIVIDEND_WINDOW: "派息窗口硬拦：全网任一所在有效窗口（公告起至除息日+24h，无明确除息日默认公告后7天）发布了该标的派息/分红/合股拆股公告。因 Bybit/HL:xyz 不补息而 BN/BG/OKX 补息，表面正价差与负资费实为除息定价。",
  V23_DIVIDEND_PREPRICE_SUSPECT: "疑似派息抢跑拦截：虽无明确派息公告，但该 TradFi 股票/ETF 满足「不补息腿深贴水 ≤ -1.5% + 跨所溢价劈叉 ≥ 1.8% + 资费打顶或近 48h 调参异动」，高度疑似除息前抢跑定价。"
};

const EXCHANGE_SHORT: Record<string, string> = {
  binance: "BN",
  okx: "OKX",
  bybit: "BY",
  bitget: "BG",
  gate: "Gate",
  hyperliquid: "HL",
  aster: "Aster",
  lighter: "LT"
};

function getTierTooltip(tier: string, isMatched: boolean): string {
  const t = (tier || "").toUpperCase();
  const prefix = isMatched ? "新旧双命中 · " : "";
  if (t === "S") {
    return `${prefix}S 级强信号：v2.3 预期净收益 V* ≥ +1.05%（或新轨强档），肉最厚、无硬瑕疵，优先考虑建卡。`;
  }
  if (t === "J") {
    return `${prefix}J 级待人判：v2.3 预期净收益 V* 在 +0.80%~+1.05%（或 Core45 洁净召回 / 新轨标准档），建议结合右侧盘口与资费人工复核拍板。`;
  }
  if (t === "O") {
    return `${prefix}O 级观察：v2.3 预期净收益 V* 在 +0.55%~+0.80%（同所 UTA 为 +0.30%+ 观察档），利润偏薄，可先关注等价差拉开。`;
  }
  return `${prefix}v2.3 评估级别：${t || "未知"}`;
}

function getExecModePlain(execMode?: string, makerEx?: string | null): string {
  const m = (execMode || "").toUpperCase();
  const mkShort = makerEx ? EXCHANGE_SHORT[makerEx.toLowerCase()] ?? makerEx : "";
  if (m === "MT_BUY") return mkShort ? `挂买吃卖(${mkShort}挂)` : "挂买吃卖";
  if (m === "MT_SELL") return mkShort ? `吃买挂卖(${mkShort}挂)` : "吃买挂卖";
  if (m === "MM_UTA") return "双边挂单";
  if (m === "TT") return "双边吃单";
  return m || "挂吃结合";
}

function getHorizonPlain(hStar?: string): string {
  if (!hStar) return "";
  if (hStar === "15m") return "快进15m";
  if (hStar === "1h") return "短持1h";
  if (hStar === "4h") return "持4h";
  if (hStar === "8h") return "持8h";
  return `持${hStar}`;
}

function fmtTranchePlain(weights?: number[]): string {
  if (!Array.isArray(weights) || weights.length === 0) return "";
  if (weights.length === 1) return "单批";
  if (weights.length === 2) return "两批";
  return `${weights.length}批`;
}

function finiteNum(v: unknown): number | null {
  return typeof v === "number" && Number.isFinite(v) ? v : null;
}

function fmtCompactUsd(v: number | null | undefined): string {
  const n = finiteNum(v);
  if (n === null) return "—";
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)}k`;
  return `${n.toFixed(0)}`;
}

function fmtCompactPremDiff(v: number | null | undefined): string {
  const n = finiteNum(v);
  if (n === null) return "--";
  if (Math.abs(n) < 0.005) return "0";
  return `${n > 0 ? "+" : ""}${n.toFixed(2)}`;
}

function formatVenueChip(
  exchange: string,
  marketType: string,
  hlDex: string | null | undefined,
  quote: string | null | undefined,
  rawSymbol: string | null | undefined,
  sameExchangeSameDexPerp: boolean,
  mixedMarket: boolean
): string {
  const exLow = (exchange || "").trim().toLowerCase();
  const base = EXCHANGE_SHORT[exLow] ?? (exchange || "").trim().toUpperCase();
  const dexLow = (hlDex || "").trim().toLowerCase();
  const dexTag = exLow === "hyperliquid" && dexLow && dexLow !== "main" ? `:${dexLow}` : "";
  const isSpot = (marketType || "").trim().toLowerCase() === "spot";
  if (sameExchangeSameDexPerp && !isSpot && !mixedMarket) {
    const rawUp = (rawSymbol || "").trim().toUpperCase();
    const qUp = (quote || "").trim().toUpperCase();
    const inferredQuote =
      rawUp.endsWith("PERP")
        ? "PERP"
        : qUp || (rawUp.endsWith("USDC") ? "USDC" : rawUp.endsWith("USDT") ? "USDT" : "");
    return inferredQuote ? `${base}${dexTag}:${inferredQuote}` : `${base}${dexTag}`;
  }
  const mtSuffix = isSpot ? "现" : mixedMarket ? "永" : "";
  return `${base}${dexTag}${mtSuffix}`;
}

function renderFundingLegCell(
  rate: number | null | undefined,
  iv: number | null | undefined,
  cap: number | null | undefined,
  floor: number | null | undefined,
  isSpot: boolean
): ReactNode {
  if (isSpot) {
    return <span className="hv23-2a-muted">--</span>;
  }
  const ivLabel = formatFundingIntervalLabel(iv ?? null);
  const ivNum = typeof iv === "number" && Number.isFinite(iv) ? Math.round(iv) : null;
  const ivCls = ivNum === 1 ? "hv23-2a-iv-1h" : ivNum === 4 ? "hv23-2a-iv-4h" : "hv23-2a-iv-8h";
  const capInline = formatAstroFundingCapInline(rate ?? null, cap ?? null, floor ?? null, false);
  const nearCap = isNearFundingCap(rate ?? null, cap ?? null, floor ?? null, false);
  return (
    <>
      <span>{formatAstroFunding(rate ?? null)}</span>
      <span className="hv23-2a-muted">/</span>
      <span className={ivCls}>{ivLabel}</span>
      <span className="hv23-2a-muted">/</span>
      <span className={nearCap ? "hv23-2a-cap-hit" : "hv23-2a-muted"}>{capInline}</span>
    </>
  );
}

function renderCompactMarketBox(
  route: HuiceV23RouteMeta,
  v23: HuiceV23EvalDetail,
  fallbackOpenPct?: number | null
): ReactNode {
  const buyIsSpot = String(route.buy_market_type || "future").toLowerCase() === "spot";
  const sellIsSpot = String(route.sell_market_type || "future").toLowerCase() === "spot";
  const mixedMarket = buyIsSpot !== sellIsSpot;
  const sameEx = (route.buy_exchange || "").trim().toLowerCase() === (route.sell_exchange || "").trim().toLowerCase();
  const buyDexNorm = (route.buy_hl_dex || "main").trim().toLowerCase();
  const sellDexNorm = (route.sell_hl_dex || "main").trim().toLowerCase();
  const sameExchangeSameDexPerp = sameEx && !mixedMarket && buyDexNorm === sellDexNorm;

  const buyChip = formatVenueChip(
    route.buy_exchange,
    String(route.buy_market_type || "future"),
    route.buy_hl_dex,
    route.buy_quote,
    route.buy_raw_symbol,
    sameExchangeSameDexPerp,
    mixedMarket
  );
  const sellChip = formatVenueChip(
    route.sell_exchange,
    String(route.sell_market_type || "future"),
    route.sell_hl_dex,
    route.sell_quote,
    route.sell_raw_symbol,
    sameExchangeSameDexPerp,
    mixedMarket
  );

  const openVal = finiteNum(v23.open_spread_pct) ?? finiteNum(fallbackOpenPct);
  const closeVal = finiteNum(v23.close_spread_pct);

  const buyPrem = buyIsSpot ? null : finiteNum(v23.buy_premium_pct);
  const sellPrem = sellIsSpot ? null : finiteNum(v23.sell_premium_pct);
  const premDiff =
    buyIsSpot || sellIsSpot
      ? null
      : (finiteNum(v23.premium_diff_pct) ?? (buyPrem !== null && sellPrem !== null ? sellPrem - buyPrem : null));

  const buyRate = buyIsSpot ? null : finiteNum(v23.buy_funding_rate_pct);
  const sellRate = sellIsSpot ? null : finiteNum(v23.sell_funding_rate_pct);
  const buyIv = buyIsSpot ? null : finiteNum(v23.buy_funding_interval_hours);
  const sellIv = sellIsSpot ? null : finiteNum(v23.sell_funding_interval_hours);
  const buyCap = buyIsSpot ? null : finiteNum(v23.buy_funding_cap_pct);
  const buyFloor = buyIsSpot ? null : finiteNum(v23.buy_funding_floor_pct);
  const sellCap = sellIsSpot ? null : finiteNum(v23.sell_funding_cap_pct);
  const sellFloor = sellIsSpot ? null : finiteNum(v23.sell_funding_floor_pct);
  const fundingDiff =
    finiteNum(v23.funding_diff_pct) ??
    ((buyIsSpot || buyRate !== null) && (sellIsSpot || sellRate !== null)
      ? (sellIsSpot ? 0 : sellRate!) - (buyIsSpot ? 0 : buyRate!)
      : null);

  const fundingDiffRounded = fundingDiff !== null ? Number(fundingDiff.toFixed(4)) : null;
  const fundingDiffCls =
    fundingDiffRounded === null
      ? "hv23-2a-muted"
      : fundingDiffRounded > 0
        ? "hv23-2a-pos"
        : fundingDiffRounded < 0
          ? "hv23-2a-neg"
          : "hv23-2a-muted";

  const hasLegGridData =
    buyPrem !== null ||
    sellPrem !== null ||
    buyRate !== null ||
    sellRate !== null ||
    fundingDiff !== null;

  const buyCapDetail = formatAstroFundingCapDetail(buyCap, buyFloor, buyIsSpot);
  const sellCapDetail = formatAstroFundingCapDetail(sellCap, sellFloor, sellIsSpot);

  return (
    <>
      <div className="hv23-2a-route-row">
        <Tooltip
          mouseEnterDelay={0.15}
          title={`买多 ${route.buy_exchange}${route.buy_raw_symbol ? ` (${route.buy_raw_symbol})` : ""}${buyIsSpot ? " 现货" : " 永续"} → 卖空 ${route.sell_exchange}${route.sell_raw_symbol ? ` (${route.sell_raw_symbol})` : ""}${sellIsSpot ? " 现货" : " 永续"}`}
        >
          <div className="hv23-2a-route-chips">
            <span className={`hv23-2a-ex${buyIsSpot ? " is-spot" : ""}`}>{buyChip}</span>
            <span className="hv23-2a-muted">→</span>
            <span className={`hv23-2a-ex${sellIsSpot ? " is-spot" : ""}`}>{sellChip}</span>
          </div>
        </Tooltip>
        <Tooltip
          mouseEnterDelay={0.15}
          title="实时开仓价差 / 平仓价差（左开右平；开仓价差越大越有利，两者差值反映双腿盘口宽度）"
        >
          <div className="hv23-2a-spread hv23-mono">
            {fmtSignedPct(openVal)} <span className="hv23-2a-muted">/</span> {fmtSignedPct(closeVal)}
          </div>
        </Tooltip>
      </div>

      {hasLegGridData ? (
        <div className="hv23-2a-grid hv23-mono" data-testid="hv23-leg-grid">
          <Tooltip mouseEnterDelay={0.15} title="合约价相对现货指数的升贴水（负=贴水，正=溢价）">
            <span className="hv23-2a-muted hv23-tip-tag">溢价</span>
          </Tooltip>
          <Tooltip mouseEnterDelay={0.15} title="两腿实时溢价差（卖腿溢价 − 买腿溢价，现货腿不计）">
            <span className="hv23-2a-muted hv23-2a-nowrap hv23-tip-tag">{fmtCompactPremDiff(premDiff)}</span>
          </Tooltip>
          <Tooltip mouseEnterDelay={0.15} title={`买腿 ${route.buy_exchange} 实时溢价`}>
            <span className="hv23-2a-cell-r hv23-2a-nowrap">
              {buyIsSpot ? <span className="hv23-2a-muted">--</span> : formatAstroPremium(buyPrem)}
            </span>
          </Tooltip>
          <span className="hv23-2a-pipe">|</span>
          <Tooltip mouseEnterDelay={0.15} title={`卖腿 ${route.sell_exchange} 实时溢价`}>
            <span className="hv23-2a-cell-r hv23-2a-nowrap">
              {sellIsSpot ? <span className="hv23-2a-muted">--</span> : formatAstroPremium(sellPrem)}
            </span>
          </Tooltip>

          <Tooltip mouseEnterDelay={0.15} title="当前资金费率 / 结算周期(红1h·蓝4h) / 费率上限%">
            <span className="hv23-2a-muted hv23-tip-tag">费率</span>
          </Tooltip>
          <Tooltip
            mouseEnterDelay={0.15}
            title={`单期费率差（卖 − 买；正绿=顺风收息，负红=逆风付息）｜ 买腿 ${buyCapDetail} ｜ 卖腿 ${sellCapDetail}`}
          >
            <span className={`hv23-2a-nowrap hv23-tip-tag ${fundingDiffCls}`}>
              {formatAstroFunding(fundingDiff, true)}
            </span>
          </Tooltip>
          <Tooltip mouseEnterDelay={0.15} title={`买腿 ${route.buy_exchange}（买多：负费率收息、正费率付息）｜ ${buyCapDetail}`}>
            <span className="hv23-2a-cell-r hv23-2a-nowrap">
              {renderFundingLegCell(buyRate, buyIv, buyCap, buyFloor, buyIsSpot)}
            </span>
          </Tooltip>
          <span className="hv23-2a-pipe">|</span>
          <Tooltip mouseEnterDelay={0.15} title={`卖腿 ${route.sell_exchange}（卖空：正费率收息、负费率付息）｜ ${sellCapDetail}`}>
            <span className="hv23-2a-cell-r hv23-2a-nowrap">
              {renderFundingLegCell(sellRate, sellIv, sellCap, sellFloor, sellIsSpot)}
            </span>
          </Tooltip>
        </div>
      ) : null}
    </>
  );
}

function getOffhoursTooltip(v23: HuiceV23EvalDetail): string {
  const sw = (v23.soft_warnings ?? []).find((w) => w.code === "V23_TRADFI_OFFHOURS");
  if (sw?.detail) return `${sw.detail}。日内可做盘口价差回归，但慎扛隔夜与开盘跳空。`;
  return `TradFi / 股票/大宗永续当前处于盘外休市窗${v23.tradfi_session_reason ? `（${v23.tradfi_session_reason}）` : ""}。日内可做价差回归，但需留意盘外指数同源性与开盘跳空，慎扛隔夜。`;
}

function getResetBlackoutTooltip(v23: HuiceV23EvalDetail): string {
  const sw = (v23.soft_warnings ?? []).find((w) => w.code === "V23_RESET_BLACKOUT");
  if (sw?.detail) return sw.detail;
  return `整点 :58~:01 结算防踩踏提醒${v23.reset_blackout_reason ? `（${v23.reset_blackout_reason}）` : ""}：整点前后盘口易抽干与插针，建议避开市价追单或改用 Maker 挂单。`;
}

function getRejectTooltip(
  code: string | undefined,
  label: string,
  rejects?: Array<{ code: string; label: string; detail: string }>
): string {
  const matched = (rejects ?? []).find((r) => (code && r.code === code) || r.label === label);
  const base = (code && REJECT_CODE_TOOLTIP[code]) || (matched?.code && REJECT_CODE_TOOLTIP[matched.code]) || "";
  if (base && matched?.detail) return `${base} ｜ 本标的实算：${matched.detail}`;
  return matched?.detail || base || label;
}

function getSubTrackLabel(subTrack?: string, fallbackBadge?: string): string {
  if (subTrack && SUB_TRACK_SHORT_LABEL[subTrack]) return SUB_TRACK_SHORT_LABEL[subTrack];
  return (fallbackBadge || subTrack || "脉冲").replace(/^\[v2\.3\s*/, "").replace(/\]$/, "");
}

function getSubTrackTooltip(subTrack?: string, fallbackBadge?: string): string {
  if (subTrack && SUB_TRACK_TOOLTIP[subTrack]) return SUB_TRACK_TOOLTIP[subTrack];
  return `${fallbackBadge || subTrack || "v2.3 子轨"}：Huice v2.3 策略子轨分类。`;
}

function buildTechnicalTooltip(v23: HuiceV23EvalDetail): string {
  const parts: string[] = [];
  if (v23.preset_card_id) parts.push(`预设卡 ${v23.preset_card_id}`);
  if (v23.h_star) parts.push(`目标视界 H*=${v23.h_star}${v23.hold_min ? `(${v23.hold_min}m)` : ""}`);
  if (v23.exec_mode) {
    parts.push(`路由 ${v23.exec_mode}${v23.maker_exchange ? ` (Maker=${v23.maker_exchange})` : ""}`);
  }
  if (v23.leverage_int !== undefined) {
    parts.push(
      `杠杆 int ${v23.leverage_int}x${v23.effective_leverage !== undefined ? ` (等效 ${v23.effective_leverage}x)` : ""}`
    );
  }
  if (Array.isArray(v23.tranche_weights) && v23.tranche_weights.length > 0) {
    parts.push(`分批权重 ${fmtWeights(v23.tranche_weights)} · stepClose=[]`);
  }
  const effCost = finiteNum(v23.eff_cost_pct);
  if (effCost !== null) {
    parts.push(`预估往返成本 ${effCost.toFixed(2)}%`);
  }
  return parts.join(" ｜ ") || "Huice v2.3 推荐参数";
}

function fmtSignedPct(val: number | null | undefined, digits = 2): string {
  if (typeof val !== "number" || !Number.isFinite(val)) return "—";
  return `${val >= 0 ? "+" : ""}${val.toFixed(digits)}%`;
}

function fmtSignedBp(val: number | null | undefined, digits = 1): string {
  if (typeof val !== "number" || !Number.isFinite(val)) return "—";
  return `${val >= 0 ? "+" : ""}${val.toFixed(digits)}bp`;
}

function fmtWeights(weights?: number[]): string {
  if (!Array.isArray(weights) || weights.length === 0) return "—";
  return `[${weights.map((w) => Math.round(w * 100)).join("/")}%]`;
}

function fmtRouteLabel(route: HuiceV23RouteMeta): string {
  const bQuote = route.buy_quote && route.buy_quote !== "USDT" ? `(${route.buy_quote})` : "";
  const sQuote = route.sell_quote && route.sell_quote !== "USDT" ? `(${route.sell_quote})` : "";
  const bMt = route.buy_market_type === "spot" ? "现货" : "";
  const sMt = route.sell_market_type === "spot" ? "现货" : "";
  const bDex = route.buy_hl_dex && route.buy_hl_dex !== "main" ? `:${route.buy_hl_dex}` : "";
  const sDex = route.sell_hl_dex && route.sell_hl_dex !== "main" ? `:${route.sell_hl_dex}` : "";
  return `${route.buy_exchange}${bDex}${bMt}${bQuote} → ${route.sell_exchange}${sDex}${sMt}${sQuote}`;
}

function toDossierQuery(
  route: HuiceV23RouteMeta,
  symbol: string,
  pairType: string,
  strategyType: string,
  triggerMode?: string
): TriageDossierQuery {
  return {
    symbol: route.symbol || symbol,
    pair_type: route.pair_type || pairType || "FF",
    buy_exchange: route.buy_exchange,
    buy_market_type: String(route.buy_market_type || "future"),
    sell_exchange: route.sell_exchange,
    sell_market_type: String(route.sell_market_type || "future"),
    buy_raw_symbol: route.buy_raw_symbol || undefined,
    sell_raw_symbol: route.sell_raw_symbol || undefined,
    buy_hl_dex: route.buy_hl_dex || undefined,
    sell_hl_dex: route.sell_hl_dex || undefined,
    strategy_type: strategyType,
    trigger_mode: triggerMode
  };
}

export function HuiceV23ShadowComparePanel({
  shadow,
  onSelectRoute,
  variant = "banner",
  searchKeyword = "",
  selectedRouteKey = null
}: Props) {
  const [expanded, setExpanded] = useState(true);
  const [userTab, setUserTab] = useState<CompareTab | null>(null);
  const [trackFilter, setTrackFilter] = useState<string>("ALL");

  const isSidebar = variant === "sidebar";
  const summary = shadow.summary;
  const kw = searchKeyword.trim().toLowerCase();

  const matchesKeyword = (
    symbol: string,
    route: HuiceV23RouteMeta,
    extraTokens: Array<string | undefined | null>
  ): boolean => {
    if (!kw) return true;
    const hay = [
      symbol,
      route.buy_exchange,
      route.sell_exchange,
      route.buy_raw_symbol,
      route.sell_raw_symbol,
      ...extraTokens
    ]
      .filter(Boolean)
      .join(" ")
      .toLowerCase();
    return hay.includes(kw);
  };

  const blocked = useMemo(
    () =>
      (shadow.legacy_only_blocked ?? []).filter((r) =>
        matchesKeyword(r.symbol, r.route, [...(r.reject_badges ?? []), ...(r.reject_codes ?? [])])
      ),
    [shadow.legacy_only_blocked, kw]
  );
  const matched = useMemo(
    () =>
      (shadow.both_matched ?? []).filter((r) =>
        matchesKeyword(r.symbol, r.route, [r.v23.sub_track, r.v23.sub_track_badge, r.v23.preset_card_id])
      ),
    [shadow.both_matched, kw]
  );
  const added = useMemo(
    () =>
      (shadow.v23_only_added ?? []).filter((r) =>
        matchesKeyword(r.symbol, r.route, [r.v23.sub_track, r.v23.sub_track_badge, r.v23.preset_card_id])
      ),
    [shadow.v23_only_added, kw]
  );

  const isRowSelected = (routeKey: string, route: HuiceV23RouteMeta): boolean => {
    if (!selectedRouteKey) return false;
    if (routeKey === selectedRouteKey) return true;
    // 仅当 selectedRouteKey 是不含 raw_symbol 的 7 元回退键时按市场类型+DEX 兜底，避免同所双稳币/子 DEX 误多选高亮
    if (selectedRouteKey.includes("->")) return false;
    const bEx = (route.buy_exchange || "").trim().toLowerCase();
    const sEx = (route.sell_exchange || "").trim().toLowerCase();
    const bDex = bEx === "hyperliquid" ? (route.buy_hl_dex || "main").trim().toLowerCase() : "";
    const sDex = sEx === "hyperliquid" ? (route.sell_hl_dex || "main").trim().toLowerCase() : "";
    const scoped = `${(route.symbol || "").trim().toUpperCase()}|${bEx}|${String(route.buy_market_type || "future").toLowerCase()}|${bDex}|${sEx}|${String(route.sell_market_type || "future").toLowerCase()}|${sDex}`;
    return scoped === selectedRouteKey;
  };

  // 若用户未手动切页，自动落到首个非空对照桶，避免首屏空白
  const activeTab: CompareTab = useMemo(() => {
    if (userTab) return userTab;
    if (blocked.length > 0) return "blocked";
    if (matched.length > 0) return "matched";
    if (added.length > 0) return "added";
    return "added";
  }, [userTab, blocked.length, matched.length, added.length]);

  const availableTracks = useMemo(() => {
    const counts = new Map<string, { badge: string; count: number }>();
    for (const row of added) {
      const key = row.v23.sub_track || "MODE1_PULSE";
      const badge = row.v23.sub_track_badge || key;
      const cur = counts.get(key);
      counts.set(key, { badge, count: (cur?.count ?? 0) + 1 });
    }
    return Array.from(counts.entries());
  }, [added]);

  const effectiveTrackFilter = useMemo(() => {
    if (trackFilter === "ALL") return "ALL";
    return availableTracks.some(([key]) => key === trackFilter) ? trackFilter : "ALL";
  }, [trackFilter, availableTracks]);

  const filteredAdded = useMemo(() => {
    if (effectiveTrackFilter === "ALL") return added;
    return added.filter((row) => (row.v23.sub_track || "MODE1_PULSE") === effectiveTrackFilter);
  }, [added, effectiveTrackFilter]);

  const isModeActive = shadow.mode === "active";

  const renderBlockedCard = (row: HuiceV23BlockedRow) => {
    const query = toDossierQuery(
      row.route,
      row.symbol,
      row.pair_type,
      row.legacy.strategy_type,
      row.legacy.trigger_mode
    );
    const selected = isRowSelected(row.route_key, row.route);
    if (isSidebar) {
      const carry8hBp = finiteNum(row.v23.carry_8h_bp);
      const carry8hPct = carry8hBp !== null ? carry8hBp / 100 : null;
      const minVol = finiteNum(row.v23.min_vol_24h_usdt);
      const maxBbo = finiteNum(row.v23.max_bbo_bp);
      const firstDetail = (row.v23.rejects ?? []).map((r) => r.detail).join("；");
      return (
        <button
          key={row.route_key}
          type="button"
          className={`hv23-card is-blocked is-sidebar-card${selected ? " is-selected" : ""}`}
          data-testid="hv23-blocked-card"
          onClick={() => onSelectRoute(query)}
        >
          <div className="hv23-sb-body">
            <div className="hv23-sb-row">
              <div className="hv23-sb-left">
                <strong className="hv23-sym">{row.symbol.replace(/USDT$/i, "")}</strong>
                <Tooltip
                  mouseEnterDelay={0.15}
                  title={`旧引擎将其归入「${row.legacy.legacy_queue === "actionable" ? "待判" : "观察"}」队列（${row.legacy.tier} 级，V* ${fmtSignedPct(row.legacy.v_star)}），但未通过 v2.3 规则筛选。`}
                >
                  <span className="hv23-sb-pill is-legacy hv23-tip-tag">
                    旧·{row.legacy.legacy_queue === "actionable" ? "待判" : "观察"}
                  </span>
                </Tooltip>
                {row.v23.tradfi_offhours ? (
                  <Tooltip mouseEnterDelay={0.15} title={getOffhoursTooltip(row.v23)}>
                    <Tag color="warning" className="hv23-tip-tag" style={{ marginInlineEnd: 0 }}>
                      盘外休市
                    </Tag>
                  </Tooltip>
                ) : null}
                {row.v23.reset_blackout ? (
                  <Tooltip mouseEnterDelay={0.15} title={getResetBlackoutTooltip(row.v23)}>
                    <Tag color="warning" className="hv23-tip-tag" style={{ marginInlineEnd: 0 }}>
                      整点防踩踏
                    </Tag>
                  </Tooltip>
                ) : null}
                {row.reject_badges.map((badge, idx) => (
                  <Tooltip
                    key={`${row.route_key}-rj-${idx}`}
                    mouseEnterDelay={0.15}
                    title={getRejectTooltip(row.reject_codes?.[idx], badge, row.v23.rejects)}
                  >
                    <Tag color="red" icon={<StopOutlined />} className="hv23-tip-tag" style={{ marginInlineEnd: 0 }}>
                      {badge}
                    </Tag>
                  </Tooltip>
                ))}
              </div>
            </div>

            {renderCompactMarketBox(row.route, row.v23, row.legacy.open_spread_pct)}

            <div className="hv23-sb-metrics hv23-mono">
              <Tooltip mouseEnterDelay={0.15} title="v2.3 按真实手续费、滑点与 P50 基线重算后的预期净收益">
                <span className="hv23-tip-tag">
                  V* <strong>{fmtSignedPct(row.v23.v_star)}</strong>
                </span>
              </Tooltip>
              {carry8hPct !== null ? (
                <Tooltip mouseEnterDelay={0.15} title="按实时溢价预测的未来 8 小时净资费（正=收息，负=付息）">
                  <span className="hv23-tip-tag">
                    · 8h息{" "}
                    <strong className={carry8hPct >= 0 ? "hv23-2a-pos" : "hv23-2a-neg"}>
                      {fmtSignedPct(carry8hPct)}
                    </strong>
                  </span>
                </Tooltip>
              ) : null}
              {minVol !== null ? (
                <Tooltip mouseEnterDelay={0.15} title="双腿中较薄一侧的 24 小时成交额">
                  <span className="hv23-tip-tag">· 额 {fmtCompactUsd(minVol)}</span>
                </Tooltip>
              ) : null}
              {maxBbo !== null ? (
                <Tooltip mouseEnterDelay={0.15} title="双腿中较宽一侧的买一卖一盘口点差 (bp)">
                  <span className="hv23-tip-tag">· 宽 {maxBbo.toFixed(1)}bp</span>
                </Tooltip>
              ) : null}
            </div>
          </div>

          <Tooltip
            mouseEnterDelay={0.15}
            title={firstDetail ? `${firstDetail} ｜ ${buildTechnicalTooltip(row.v23)}` : buildTechnicalTooltip(row.v23)}
          >
            <div className="hv23-sb-verdict is-blocked hv23-clamp-2">
              ⛔ 旧 {row.legacy.tier}({fmtSignedPct(row.legacy.v_star)}) → 新 {fmtSignedPct(row.v23.v_star)}
              {firstDetail ? ` · ${firstDetail}` : ""}
            </div>
          </Tooltip>
        </button>
      );
    }
    return (
    <div key={row.route_key} className="hv23-card is-blocked" data-testid="hv23-blocked-card">
      <div className="hv23-card-top">
        <div className="hv23-card-title">
          <strong className="hv23-sym">{row.symbol}</strong>
          <Tooltip mouseEnterDelay={0.15} title={row.pair_type === "SF" ? "现货买多 + 永续卖空（现合套利）" : "双边永续合约跨所套利（合合套利）"}>
            <Tag color="default" className="hv23-tip-tag">{row.pair_type}</Tag>
          </Tooltip>
          <Tooltip mouseEnterDelay={0.15} title={`旧引擎归入「${row.legacy.legacy_queue === "actionable" ? "待判" : "观察"}」队列，但未通过 v2.3 规则。`}>
            <Tag color="blue" className="hv23-tip-tag">legacy 旧推 · {row.legacy.legacy_queue === "actionable" ? "待判" : "观察"}</Tag>
          </Tooltip>
          <span className="hv23-route">{fmtRouteLabel(row.route)}</span>
        </div>
        <Button
          size="small"
          type="link"
          onClick={() => onSelectRoute(query)}
        >
          打开研判
        </Button>
      </div>

      <div className="hv23-reject-row">
        <span className="hv23-label-danger">v2.3 拦截拒因：</span>
        {row.reject_badges.map((badge, idx) => (
          <Tooltip
            key={`${row.route_key}-rj-${idx}`}
            mouseEnterDelay={0.15}
            title={getRejectTooltip(row.reject_codes?.[idx], badge, row.v23.rejects)}
          >
            <Tag color="red" icon={<StopOutlined />} className="hv23-tip-tag">
              {badge}
            </Tag>
          </Tooltip>
        ))}
      </div>

      <div className="hv23-meta-line">
        <span>
          旧引擎：<strong>{row.legacy.tier}</strong> · V*{" "}
          <span className="hv23-mono">{fmtSignedPct(row.legacy.v_star)}</span> · 开仓{" "}
          <span className="hv23-mono">{fmtSignedPct(row.legacy.open_spread_pct)}</span>
        </span>
        <span>
          v2.3 实算：V* <span className="hv23-mono">{fmtSignedPct(row.v23.v_star)}</span>
          {row.v23.max_bbo_bp !== undefined ? ` · BBO ${row.v23.max_bbo_bp.toFixed(1)}bp` : ""}
          {row.v23.h_star ? ` · H*=${row.v23.h_star}` : ""}
        </span>
      </div>

      {row.v23.rejects && row.v23.rejects.length > 0 ? (
        <div className="hv23-detail-note">
          {row.v23.rejects.map((r) => r.detail).join("；")}
        </div>
      ) : null}
    </div>
    );
  };

  const renderMatchedCard = (row: HuiceV23MatchedRow) => {
    const vDelta = row.deltas.v_star_delta_pct;
    const query = toDossierQuery(
      row.route,
      row.symbol,
      row.pair_type,
      row.legacy.strategy_type,
      row.v23.trigger_mode
    );
    const selected = isRowSelected(row.route_key, row.route);
    if (isSidebar) {
      const carry8hBp = finiteNum(row.v23.carry_8h_bp);
      const carry8hPct = carry8hBp !== null ? carry8hBp / 100 : null;
      const minVol = finiteNum(row.v23.min_vol_24h_usdt);
      const maxBbo = finiteNum(row.v23.max_bbo_bp);
      const execPlain = getExecModePlain(row.v23.exec_mode, row.v23.maker_exchange);
      const holdPlain = getHorizonPlain(row.v23.h_star);
      const tranchePlain = fmtTranchePlain(row.v23.tranche_weights);
      const levPlain = `${row.v23.leverage_int ?? 2}x${tranchePlain}`;
      return (
        <button
          key={row.route_key}
          type="button"
          className={`hv23-card is-matched is-sidebar-card${selected ? " is-selected" : ""}`}
          data-testid="hv23-matched-card"
          onClick={() => onSelectRoute(query)}
        >
          <div className="hv23-sb-body">
            <div className="hv23-sb-row">
              <div className="hv23-sb-left">
                <strong className="hv23-sym">{row.symbol.replace(/USDT$/i, "")}</strong>
                <Tooltip mouseEnterDelay={0.15} title={getTierTooltip(row.v23.tier, true)}>
                  <Tag
                    color={row.v23.tier === "O" ? "orange" : "green"}
                    className="hv23-tip-tag"
                    style={{ marginInlineEnd: 0 }}
                  >
                    双中·{row.v23.tier === "O" ? "O观察" : row.v23.tier}
                  </Tag>
                </Tooltip>
                {row.v23.sub_track || row.v23.sub_track_badge ? (
                  <Tooltip mouseEnterDelay={0.15} title={getSubTrackTooltip(row.v23.sub_track, row.v23.sub_track_badge)}>
                    <Tag
                      color={SUB_TRACK_TAG_COLOR[row.v23.sub_track || ""] || "blue"}
                      className="hv23-tip-tag"
                      style={{ marginInlineEnd: 0 }}
                    >
                      {getSubTrackLabel(row.v23.sub_track, row.v23.sub_track_badge)}
                    </Tag>
                  </Tooltip>
                ) : null}
                {row.v23.tradfi_offhours ? (
                  <Tooltip mouseEnterDelay={0.15} title={getOffhoursTooltip(row.v23)}>
                    <Tag color="warning" className="hv23-tip-tag" style={{ marginInlineEnd: 0 }}>
                      盘外休市
                    </Tag>
                  </Tooltip>
                ) : null}
                {row.v23.reset_blackout ? (
                  <Tooltip mouseEnterDelay={0.15} title={getResetBlackoutTooltip(row.v23)}>
                    <Tag color="warning" className="hv23-tip-tag" style={{ marginInlineEnd: 0 }}>
                      整点防踩踏
                    </Tag>
                  </Tooltip>
                ) : null}
              </div>
            </div>

            {renderCompactMarketBox(row.route, row.v23, row.legacy.open_spread_pct)}

            <div className="hv23-sb-metrics hv23-mono">
              <Tooltip
                mouseEnterDelay={0.15}
                title={`v2.3 预期净收益 V*（旧引擎 ${fmtSignedPct(row.legacy.v_star)} → v2.3 ${fmtSignedPct(row.v23.v_star)}${vDelta !== null ? `，差值 ${vDelta >= 0 ? "+" : ""}${vDelta.toFixed(2)}%` : ""}）`}
              >
                <span className="hv23-tip-tag">
                  V* <strong>{fmtSignedPct(row.v23.v_star)}</strong>
                </span>
              </Tooltip>
              {carry8hPct !== null ? (
                <Tooltip mouseEnterDelay={0.15} title="按实时溢价预测的未来 8 小时净资费（正=收息，负=付息）">
                  <span className="hv23-tip-tag">
                    · 8h息{" "}
                    <strong className={carry8hPct >= 0 ? "hv23-2a-pos" : "hv23-2a-neg"}>
                      {fmtSignedPct(carry8hPct)}
                    </strong>
                  </span>
                </Tooltip>
              ) : null}
              {minVol !== null ? (
                <Tooltip mouseEnterDelay={0.15} title="双腿中较薄一侧的 24 小时成交额">
                  <span className="hv23-tip-tag">· 额 {fmtCompactUsd(minVol)}</span>
                </Tooltip>
              ) : null}
              {maxBbo !== null ? (
                <Tooltip mouseEnterDelay={0.15} title="双腿中较宽一侧的买一卖一盘口点差 (bp)">
                  <span className="hv23-tip-tag">· 宽 {maxBbo.toFixed(1)}bp</span>
                </Tooltip>
              ) : null}
            </div>
          </div>

          <Tooltip
            mouseEnterDelay={0.15}
            title={`旧引擎：${row.legacy.tier} / V* ${fmtSignedPct(row.legacy.v_star)} / ${row.legacy.h_star} / ${row.legacy.exec_mode} / ${row.legacy.leverage ?? "—"}x ｜ 新引擎：${buildTechnicalTooltip(row.v23)}`}
          >
            <div className="hv23-sb-verdict is-matched">
              旧 {row.legacy.tier}({fmtSignedPct(row.legacy.v_star)}) → 新 {row.v23.tier}({fmtSignedPct(row.v23.v_star)})
              {" · "}
              {execPlain}
              {holdPlain ? ` · ${holdPlain}` : ""}
              {` · ${levPlain}`}
            </div>
          </Tooltip>
        </button>
      );
    }
    return (
      <div key={row.route_key} className="hv23-card is-matched" data-testid="hv23-matched-card">
        <div className="hv23-card-top">
          <div className="hv23-card-title">
            <strong className="hv23-sym">{row.symbol}</strong>
            <Tooltip mouseEnterDelay={0.15} title={row.pair_type === "SF" ? "现货买多 + 永续卖空（现合套利）" : "双边永续合约跨所套利（合合套利）"}>
              <Tag color="default" className="hv23-tip-tag">{row.pair_type}</Tag>
            </Tooltip>
            <Tooltip mouseEnterDelay={0.15} title={getTierTooltip(row.v23.tier, true)}>
              <Tag color={row.v23.tier === "O" ? "orange" : "green"} icon={<CheckCircleOutlined />} className="hv23-tip-tag">
                新旧双命中 · {row.v23.tier === "O" ? "O 观察" : row.v23.tier}
              </Tag>
            </Tooltip>
            {row.v23.tradfi_offhours ? (
              <Tooltip mouseEnterDelay={0.15} title={getOffhoursTooltip(row.v23)}>
                <Tag color="warning" className="hv23-tip-tag">盘外休市</Tag>
              </Tooltip>
            ) : null}
            {row.v23.reset_blackout ? (
              <Tooltip mouseEnterDelay={0.15} title={getResetBlackoutTooltip(row.v23)}>
                <Tag color="warning" className="hv23-tip-tag">整点防踩踏</Tag>
              </Tooltip>
            ) : null}
            {row.v23.sub_track_badge ? (
              <Tooltip mouseEnterDelay={0.15} title={getSubTrackTooltip(row.v23.sub_track, row.v23.sub_track_badge)}>
                <Tag color={SUB_TRACK_TAG_COLOR[row.v23.sub_track || ""] || "blue"} className="hv23-tip-tag">
                  {row.v23.sub_track_badge}
                </Tag>
              </Tooltip>
            ) : null}
            <span className="hv23-route">{fmtRouteLabel(row.route)}</span>
          </div>
          <Button
            size="small"
            type="link"
            onClick={() => onSelectRoute(query)}
          >
            打开研判
          </Button>
        </div>

        <div className="hv23-ab-grid">
          <div className="hv23-ab-col is-legacy">
            <div className="hv23-ab-head">旧引擎 ({row.legacy.engine_version} · {row.legacy.params_hash})</div>
            <div className="hv23-ab-kv hv23-mono">
              <span>层级 / V*</span>
              <strong>
                {row.legacy.tier} / {fmtSignedPct(row.legacy.v_star)}
              </strong>
            </div>
            <div className="hv23-ab-kv hv23-mono">
              <span>视界 H*</span>
              <span>{row.legacy.h_star}</span>
            </div>
            <div className="hv23-ab-kv hv23-mono">
              <span>执行路由</span>
              <span>{row.legacy.exec_mode}</span>
            </div>
            <div className="hv23-ab-kv hv23-mono">
              <span>杠杆 / 分阶</span>
              <span>
                {row.legacy.leverage ?? "—"}x / {row.legacy.tranches} 阶
              </span>
            </div>
          </div>

          <div className="hv23-ab-col is-v23">
            <div className="hv23-ab-head">
              Huice v2.3 ({row.v23.preset_card_id || row.v23.sub_track})
            </div>
            <div className="hv23-ab-kv hv23-mono">
              <span>层级 / V*</span>
              <strong>
                {row.v23.tier} / {fmtSignedPct(row.v23.v_star)}
                {vDelta !== null ? (
                  <span className={`hv23-delta ${vDelta >= 0 ? "is-pos" : "is-neg"}`}>
                    {" "}
                    ({vDelta >= 0 ? "+" : ""}
                    {vDelta.toFixed(2)}%)
                  </span>
                ) : null}
              </strong>
            </div>
            <div className="hv23-ab-kv hv23-mono">
              <span>H*(x) 倒计时</span>
              <span>
                {row.v23.h_star || "—"} ({row.v23.hold_min ?? "—"}m · {row.v23.policy_label || row.v23.policy_tier})
              </span>
            </div>
            <div className="hv23-ab-kv hv23-mono">
              <span>MT/TT 路由</span>
              <span>
                {row.v23.exec_mode}
                {row.v23.maker_exchange ? ` (Maker=${row.v23.maker_exchange})` : ""}
              </span>
            </div>
            <div className="hv23-ab-kv hv23-mono">
              <span>杠杆 / 分阶</span>
              <span>
                int {row.v23.leverage_int ?? 2}x (等效 {row.v23.effective_leverage ?? 2}x) ·{" "}
                {fmtWeights(row.v23.tranche_weights)} · stepClose=[]
              </span>
            </div>
          </div>
        </div>
      </div>
    );
  };

  const renderAddedCard = (row: HuiceV23AddedRow) => {
    const query = toDossierQuery(
      row.route,
      row.symbol,
      row.pair_type,
      row.v23.sub_track === "SAME_EXCHANGE_USDC_CARRY" || row.v23.sub_track === "UNPRICED_LOCKED_TWAP"
        ? "FUNDING_CARRY"
        : "SPREAD_REVERSION",
      row.v23.trigger_mode
    );
    const selected = isRowSelected(row.route_key, row.route);
    if (isSidebar) {
      const carry8hBp = finiteNum(row.v23.carry_8h_bp);
      const carry8hPct = carry8hBp !== null ? carry8hBp / 100 : null;
      const minVol = finiteNum(row.v23.min_vol_24h_usdt);
      const maxBbo = finiteNum(row.v23.max_bbo_bp);
      const execPlain = getExecModePlain(row.v23.exec_mode, row.v23.maker_exchange);
      const holdPlain = getHorizonPlain(row.v23.h_star);
      const tranchePlain = fmtTranchePlain(row.v23.tranche_weights);
      const levPlain = `${row.v23.leverage_int ?? 2}x${tranchePlain}`;
      const reasonSummary = (row.v23.reasons ?? []).join(" ｜ ");
      return (
        <button
          key={row.route_key}
          type="button"
          className={`hv23-card is-added is-sidebar-card${selected ? " is-selected" : ""}`}
          data-testid="hv23-added-card"
          onClick={() => onSelectRoute(query)}
        >
          <div className="hv23-sb-body">
            <div className="hv23-sb-row">
              <div className="hv23-sb-left">
                <strong className="hv23-sym">{row.symbol.replace(/USDT$/i, "")}</strong>
                <Tooltip mouseEnterDelay={0.15} title={getTierTooltip(row.v23.tier, false)}>
                  <Tag
                    color={row.v23.tier === "S" ? "green" : row.v23.tier === "J" ? "gold" : "orange"}
                    className="hv23-tip-tag"
                    style={{ marginInlineEnd: 0 }}
                  >
                    {row.v23.tier === "O" ? "O 观察" : `${row.v23.tier} 级`}
                  </Tag>
                </Tooltip>
                {row.v23.sub_track || row.v23.sub_track_badge ? (
                  <Tooltip mouseEnterDelay={0.15} title={getSubTrackTooltip(row.v23.sub_track, row.v23.sub_track_badge)}>
                    <Tag
                      color={SUB_TRACK_TAG_COLOR[row.v23.sub_track || ""] || "purple"}
                      className="hv23-tip-tag"
                      style={{ marginInlineEnd: 0 }}
                    >
                      {getSubTrackLabel(row.v23.sub_track, row.v23.sub_track_badge)}
                    </Tag>
                  </Tooltip>
                ) : null}
                {row.v23.tradfi_offhours ? (
                  <Tooltip mouseEnterDelay={0.15} title={getOffhoursTooltip(row.v23)}>
                    <Tag color="warning" className="hv23-tip-tag" style={{ marginInlineEnd: 0 }}>
                      盘外休市
                    </Tag>
                  </Tooltip>
                ) : null}
                {row.v23.reset_blackout ? (
                  <Tooltip mouseEnterDelay={0.15} title={getResetBlackoutTooltip(row.v23)}>
                    <Tag color="warning" className="hv23-tip-tag" style={{ marginInlineEnd: 0 }}>
                      整点防踩踏
                    </Tag>
                  </Tooltip>
                ) : null}
              </div>
              <Tooltip mouseEnterDelay={0.15} title="旧队列未推、由 Huice v2.3 专项轨道（同所 UTA / 0-Fee DEX / 跨所双 USDC / 拍前锁息 / Core45 召回等）新挖掘出的机会。">
                <span className="hv23-sb-pill is-added hv23-tip-tag">{row.shadow_badge || "[v2.3 新增]"}</span>
              </Tooltip>
            </div>

            {renderCompactMarketBox(row.route, row.v23, null)}

            <div className="hv23-sb-metrics hv23-mono">
              <Tooltip mouseEnterDelay={0.15} title="v2.3 扣除往返手续费与滑点后的预期净收益">
                <span className="hv23-tip-tag">
                  V* <strong>{fmtSignedPct(row.v23.v_star)}</strong>
                </span>
              </Tooltip>
              {carry8hPct !== null ? (
                <Tooltip mouseEnterDelay={0.15} title="预计未来 8 小时净资费（正=收息，负=付息）">
                  <span className="hv23-tip-tag">
                    · 8h息{" "}
                    <strong className={carry8hPct >= 0 ? "hv23-2a-pos" : "hv23-2a-neg"}>
                      {fmtSignedPct(carry8hPct)}
                    </strong>
                  </span>
                </Tooltip>
              ) : null}
              {minVol !== null ? (
                <Tooltip mouseEnterDelay={0.15} title="双腿中较薄一侧的 24 小时成交额">
                  <span className="hv23-tip-tag">· 额 {fmtCompactUsd(minVol)}</span>
                </Tooltip>
              ) : null}
              {maxBbo !== null ? (
                <Tooltip mouseEnterDelay={0.15} title="双腿中较宽一侧的买一卖一盘口点差 (bp)">
                  <span className="hv23-tip-tag">· 宽 {maxBbo.toFixed(1)}bp</span>
                </Tooltip>
              ) : null}
            </div>
          </div>

          <Tooltip
            mouseEnterDelay={0.15}
            title={reasonSummary ? `${reasonSummary} ｜ ${buildTechnicalTooltip(row.v23)}` : buildTechnicalTooltip(row.v23)}
          >
            <div className="hv23-sb-verdict is-added hv23-clamp-2">
              <ThunderboltOutlined style={{ marginRight: 3 }} />
              {execPlain}
              {holdPlain ? ` · ${holdPlain}` : ""}
              {` · ${levPlain}`}
              {reasonSummary ? ` · ${reasonSummary}` : ""}
            </div>
          </Tooltip>
        </button>
      );
    }
    return (
    <div key={row.route_key} className="hv23-card is-added" data-testid="hv23-added-card">
      <div className="hv23-card-top">
        <div className="hv23-card-title">
          <strong className="hv23-sym">{row.symbol}</strong>
          <Tooltip mouseEnterDelay={0.15} title="旧队列未推、由 Huice v2.3 专项轨道新挖掘出的机会。">
            <Tag color="purple" icon={<PlusCircleOutlined />} className="hv23-tip-tag">
              {row.shadow_badge || "[v2.3 影子新增]"}
            </Tag>
          </Tooltip>
          {row.v23.sub_track_badge ? (
            <Tooltip mouseEnterDelay={0.15} title={getSubTrackTooltip(row.v23.sub_track, row.v23.sub_track_badge)}>
              <Tag color={SUB_TRACK_TAG_COLOR[row.v23.sub_track || ""] || "cyan"} className="hv23-tip-tag">
                {row.v23.sub_track_badge}
              </Tag>
            </Tooltip>
          ) : null}
          <Tooltip mouseEnterDelay={0.15} title={getTierTooltip(row.v23.tier, false)}>
            <Tag color={row.v23.tier === "S" ? "green" : row.v23.tier === "J" ? "gold" : "orange"} className="hv23-tip-tag">
              {row.v23.tier === "O" ? "O 观察" : `${row.v23.tier} 级`}
            </Tag>
          </Tooltip>
          {row.v23.tradfi_offhours ? (
            <Tooltip mouseEnterDelay={0.15} title={getOffhoursTooltip(row.v23)}>
              <Tag color="warning" className="hv23-tip-tag">盘外休市</Tag>
            </Tooltip>
          ) : null}
          {row.v23.reset_blackout ? (
            <Tooltip mouseEnterDelay={0.15} title={getResetBlackoutTooltip(row.v23)}>
              <Tag color="warning" className="hv23-tip-tag">整点防踩踏</Tag>
            </Tooltip>
          ) : null}
          <span className="hv23-route">{fmtRouteLabel(row.route)}</span>
        </div>
        <Button
          size="small"
          type="primary"
          ghost
          onClick={() => onSelectRoute(query)}
        >
          打开研判
        </Button>
      </div>

      <div className="hv23-metrics-strip hv23-mono">
        <span>
          V* <strong>{fmtSignedPct(row.v23.v_star)}</strong>
        </span>
        <span>
          开/平 <strong>{fmtSignedPct(row.v23.open_spread_pct)}</strong> /{" "}
          {fmtSignedPct(row.v23.close_spread_pct)}
        </span>
        <span>8h 净息 {fmtSignedBp(row.v23.carry_8h_bp)}</span>
        <span>
          H*(x) <strong>{row.v23.h_star || "—"}</strong> ({row.v23.hold_min ?? "—"}m)
        </span>
        <span>
          路由 <strong>{row.v23.exec_mode || "MT"}</strong>
          {row.v23.maker_exchange ? `·Maker=${row.v23.maker_exchange}` : ""}
        </span>
        <span>
          杠杆 int {row.v23.leverage_int ?? 2}x ({row.v23.effective_leverage ?? 2}x) ·{" "}
          {fmtWeights(row.v23.tranche_weights)}
        </span>
        {row.v23.preset_card_id ? <Tag color="default">{row.v23.preset_card_id}</Tag> : null}
      </div>

      {row.v23.reasons && row.v23.reasons.length > 0 ? (
        <div className="hv23-detail-note">
          <ThunderboltOutlined style={{ marginRight: 4 }} />
          {row.v23.reasons.join(" ｜ ")}
        </div>
      ) : null}
    </div>
    );
  };

  if (isSidebar) {
    return (
      <div
        className={`hv23-sidebar-root${isModeActive ? " is-active-mode" : " is-shadow-mode"}`}
        data-testid="huice-v23-shadow-panel"
      >
        <div className="hv23-sb-meta hv23-mono">
          <Tooltip
            mouseEnterDelay={0.15}
            title={`${isModeActive ? "ACTIVE 接管模式：v2.3 直接驱动主队列" : "SHADOW 影子模式：旧队列照常运行，仅并行对比 v2.3 筛选差异"} ｜ 时段：${summary.session} ｜ 版本：${summary.v23_params_hash} ｜ 拍 #${summary.tick_count}`}
          >
            <span className="hv23-sb-mode-chip hv23-tip-tag">
              {isModeActive ? "ACTIVE" : "SHADOW"} · {summary.session}
            </span>
          </Tooltip>
          <Tooltip
            mouseEnterDelay={0.15}
            title={`v2.3 新解锁的实采合约数：Bybit USDC 永续 (*PERP) ${summary.bybit_perp_count} 个 · Binance USDC 永续 (*USDC) ${summary.binance_usdc_count} 个 · Lighter 0费永续 ${summary.lighter_count} 个`}
          >
            <span className="hv23-sb-cov hv23-tip-tag">
              PERP {summary.bybit_perp_count} · USDC {summary.binance_usdc_count} · LT {summary.lighter_count}
            </span>
          </Tooltip>
        </div>

        {summary.blackout_active ? (
          <Tooltip
            mouseEnterDelay={0.15}
            title={`整点结算防踩踏提醒（${summary.blackout_reason || ":58~:01"}）：此时段仅做软提醒、不拦截标的也不砸低 V*，建议避开整点市价追单。`}
          >
            <div className="hv23-sb-blackout hv23-tip-tag">
              ⚠ 整点防踩踏窗（避开 :58~:01 市价追单）
            </div>
          </Tooltip>
        ) : null}

        <Segmented
          block
          size="small"
          className="hv23-sb-subtabs"
          value={activeTab}
          onChange={(val) => setUserTab(val as CompareTab)}
          options={[
            {
              value: "blocked",
              label: (
                <Tooltip mouseEnterDelay={0.2} title="旧队列推了、但 v2.3 规则拦截或判定 V* 不足的标的">
                  <span className="hv23-tab-item">
                    <span>新拦</span>
                    <span className="hv23-tab-badge is-blocked hv23-mono">{blocked.length}</span>
                  </span>
                </Tooltip>
              )
            },
            {
              value: "matched",
              label: (
                <Tooltip mouseEnterDelay={0.2} title="旧引擎与 v2.3 双双命中的标的（可对比新旧净值与执行建议）">
                  <span className="hv23-tab-item">
                    <span>双中</span>
                    <span className="hv23-tab-badge is-matched hv23-mono">{matched.length}</span>
                  </span>
                </Tooltip>
              )
            },
            {
              value: "added",
              label: (
                <Tooltip mouseEnterDelay={0.2} title="旧队列漏掉、由 v2.3 专项新轨（同所 UTA / 0费 DEX / 跨所双 USDC / 拍前锁息等）新挖出的标的">
                  <span className="hv23-tab-item">
                    <span>新增</span>
                    <span className="hv23-tab-badge is-added hv23-mono">{added.length}</span>
                  </span>
                </Tooltip>
              )
            }
          ]}
        />

        {activeTab === "added" && availableTracks.length > 1 ? (
          <div className="hv23-sb-tracks">
            <Tag.CheckableTag
              checked={effectiveTrackFilter === "ALL"}
              onChange={() => setTrackFilter("ALL")}
            >
              全部({added.length})
            </Tag.CheckableTag>
            {availableTracks.map(([key, info]) => (
              <Tag.CheckableTag
                key={key}
                checked={effectiveTrackFilter === key}
                onChange={() => setTrackFilter(key)}
              >
                {info.badge}({info.count})
              </Tag.CheckableTag>
            ))}
          </div>
        ) : null}

        <div className="hv23-sb-cards">
          {activeTab === "blocked" ? (
            blocked.length > 0 ? (
              blocked.map(renderBlockedCard)
            ) : (
              <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无「旧推·新拦」" />
            )
          ) : activeTab === "matched" ? (
            matched.length > 0 ? (
              matched.map(renderMatchedCard)
            ) : (
              <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无「新旧双命中」" />
            )
          ) : filteredAdded.length > 0 ? (
            filteredAdded.map(renderAddedCard)
          ) : (
            <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无「旧漏·v2.3 新增」" />
          )}
        </div>
      </div>
    );
  }

  return (
    <section
      className={`hv23-compare-panel${isModeActive ? " is-active-mode" : " is-shadow-mode"}`}
      data-testid="huice-v23-shadow-panel"
    >
      <div className="hv23-panel-header">
        <div className="hv23-header-left">
          <button
            type="button"
            className="hv23-collapse-btn"
            onClick={() => setExpanded((v) => !v)}
            aria-expanded={expanded}
          >
            {expanded ? <CaretDownOutlined /> : <CaretRightOutlined />}
          </button>
          <ExperimentOutlined className="hv23-icon" />
          <span className="hv23-title">Huice v2.3 双轨实时对照</span>
          <Tag color={isModeActive ? "green" : "purple"}>
            {isModeActive ? "ACTIVE 接管中" : "SHADOW 影子并行（旧推荐照常）"}
          </Tag>
          <Tooltip
            title={`旧引擎: ${summary.legacy_engine_version} (${summary.legacy_params_hash}) | 新引擎: ${summary.v23_engine_version} (${summary.v23_params_hash}) | Policy SHA256: ${summary.frozen_policy_sha256 || "185ff75fdd7df411"}`}
          >
            <span className="hv23-hash-pill hv23-mono">
              legacy:{summary.legacy_params_hash} vs v2.3:{summary.v23_params_hash}
            </span>
          </Tooltip>
          <Tag color={summary.blackout_active ? "warning" : "default"}>
            {summary.blackout_active
              ? `整点防踩踏 (${summary.blackout_reason})`
              : `${summary.session} · ${summary.settle_tier}`}
          </Tag>
        </div>

        <div className="hv23-header-right hv23-mono">
          <span title="实时采集行情池覆盖统计">
            行情 {summary.markets_seen} · Bybit*PERP {summary.bybit_perp_count} · BN*USDC{" "}
            {summary.binance_usdc_count} · Lighter {summary.lighter_count} · 拍 #{summary.tick_count}
          </span>
          <Button size="small" type="text" onClick={() => setExpanded((v) => !v)}>
            {expanded ? "收起" : "展开"}
          </Button>
        </div>
      </div>

      {expanded ? (
        <div className="hv23-panel-body">
          <div className="hv23-tabs-bar">
            <Segmented
              value={activeTab}
              onChange={(val) => setUserTab(val as CompareTab)}
              options={[
                {
                  value: "blocked",
                  label: (
                    <span className="hv23-tab-item">
                      <span>① 旧推·新拦</span>
                      <span className="hv23-tab-badge is-blocked hv23-mono">{blocked.length}</span>
                    </span>
                  )
                },
                {
                  value: "matched",
                  label: (
                    <span className="hv23-tab-item">
                      <span>② 新旧双命中</span>
                      <span className="hv23-tab-badge is-matched hv23-mono">{matched.length}</span>
                    </span>
                  )
                },
                {
                  value: "added",
                  label: (
                    <span className="hv23-tab-item">
                      <span>③ 旧漏·v2.3 新增</span>
                      <span className="hv23-tab-badge is-added hv23-mono">{added.length}</span>
                    </span>
                  )
                }
              ]}
            />

            {activeTab === "added" && availableTracks.length > 0 ? (
              <Space wrap size={4} className="hv23-track-filters">
                <Tag.CheckableTag
                  checked={effectiveTrackFilter === "ALL"}
                  onChange={() => setTrackFilter("ALL")}
                >
                  全部 ({added.length})
                </Tag.CheckableTag>
                {availableTracks.map(([key, info]) => (
                  <Tag.CheckableTag
                    key={key}
                    checked={effectiveTrackFilter === key}
                    onChange={() => setTrackFilter(key)}
                  >
                    {info.badge} ({info.count})
                  </Tag.CheckableTag>
                ))}
              </Space>
            ) : (
              <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                旧待判 {summary.legacy_actionable_count} · 旧观察 {summary.legacy_watch_count} · v2.3 命中{" "}
                {summary.v23_total_count}
              </Typography.Text>
            )}
          </div>

          <div className="hv23-list-scroll">
            {activeTab === "blocked" ? (
              blocked.length > 0 ? (
                blocked.map(renderBlockedCard)
              ) : (
                <Empty
                  image={Empty.PRESENTED_IMAGE_SIMPLE}
                  description="本拍暂无「旧推·新拦」差异（旧队列推荐均通过 v2.3 门禁或旧队列当前为空）"
                />
              )
            ) : activeTab === "matched" ? (
              matched.length > 0 ? (
                matched.map(renderMatchedCard)
              ) : (
                <Empty
                  image={Empty.PRESENTED_IMAGE_SIMPLE}
                  description="本拍暂无「新旧双命中」重叠标的"
                />
              )
            ) : filteredAdded.length > 0 ? (
              filteredAdded.map(renderAddedCard)
            ) : (
              <Empty
                image={Empty.PRESENTED_IMAGE_SIMPLE}
                description="本拍暂无「旧漏·v2.3 新增」机会（行情采集就绪后每 5s 自动刷新）"
              />
            )}
          </div>
        </div>
      ) : null}
    </section>
  );
}

interface DossierStripProps {
  blocked?: HuiceV23BlockedRow | null;
  matched?: HuiceV23MatchedRow | null;
  added?: HuiceV23AddedRow | null;
  routeEval?: HuiceV23EvalDetail | null;
}

export function HuiceV23DossierCompareStrip({ blocked, matched, added, routeEval }: DossierStripProps) {
  if (matched) {
    const vDelta = matched.deltas.v_star_delta_pct;
    return (
      <div className="hv23-dossier-strip is-matched" data-testid="hv23-dossier-compare-strip">
        <div className="hv23-ds-head">
          <Tooltip mouseEnterDelay={0.15} title={getTierTooltip(matched.v23.tier, true)}>
            <Tag color={matched.v23.tier === "O" ? "orange" : "green"} icon={<CheckCircleOutlined />} className="hv23-tip-tag" style={{ marginInlineEnd: 0 }}>
              Huice v2.3 双命中对照{matched.v23.tier === "O" ? " · O观察" : ""}
            </Tag>
          </Tooltip>
          {matched.v23.tradfi_offhours ? (
            <Tooltip mouseEnterDelay={0.15} title={getOffhoursTooltip(matched.v23)}>
              <Tag color="warning" className="hv23-tip-tag" style={{ marginInlineEnd: 0 }}>
                盘外休市·慎扛隔夜
              </Tag>
            </Tooltip>
          ) : null}
          {matched.v23.reset_blackout ? (
            <Tooltip mouseEnterDelay={0.15} title={getResetBlackoutTooltip(matched.v23)}>
              <Tag color="warning" className="hv23-tip-tag" style={{ marginInlineEnd: 0 }}>
                整点防踩踏
              </Tag>
            </Tooltip>
          ) : null}
          {matched.v23.sub_track_badge ? (
            <Tooltip mouseEnterDelay={0.15} title={getSubTrackTooltip(matched.v23.sub_track, matched.v23.sub_track_badge)}>
              <Tag
                color={SUB_TRACK_TAG_COLOR[matched.v23.sub_track || ""] || "blue"}
                className="hv23-tip-tag"
                style={{ marginInlineEnd: 0 }}
              >
                {matched.v23.sub_track_badge}
              </Tag>
            </Tooltip>
          ) : null}
          <Tooltip mouseEnterDelay={0.15} title={buildTechnicalTooltip(matched.v23)}>
            <span className="hv23-mono hv23-ds-preset hv23-tip-tag">{matched.v23.preset_card_id || matched.v23.sub_track}</span>
          </Tooltip>
        </div>
        <div className="hv23-ab-grid">
          <div className="hv23-ab-col is-legacy">
            <div className="hv23-ab-head">旧引擎 ({matched.legacy.params_hash})</div>
            <div className="hv23-ab-kv hv23-mono">
              <span>层 / V*</span>
              <strong>{matched.legacy.tier} / {fmtSignedPct(matched.legacy.v_star)}</strong>
            </div>
            <div className="hv23-ab-kv hv23-mono">
              <span>视界 / 路由</span>
              <span>{matched.legacy.h_star} · {getExecModePlain(matched.legacy.exec_mode)} · {matched.legacy.leverage ?? "—"}x/{matched.legacy.tranches}阶</span>
            </div>
          </div>
          <div className="hv23-ab-col is-v23">
            <div className="hv23-ab-head">Huice v2.3 ({matched.v23.params_hash})</div>
            <div className="hv23-ab-kv hv23-mono">
              <span>层 / V*</span>
              <strong>
                {matched.v23.tier} / {fmtSignedPct(matched.v23.v_star)}
                {vDelta !== null ? (
                  <span className={`hv23-delta ${vDelta >= 0 ? "is-pos" : "is-neg"}`}>
                    {" "}({vDelta >= 0 ? "+" : ""}{vDelta.toFixed(2)}%)
                  </span>
                ) : null}
              </strong>
            </div>
            <div className="hv23-ab-kv hv23-mono">
              <span>建议 / 杠杆</span>
              <span>
                {getHorizonPlain(matched.v23.h_star) || "—"}({matched.v23.hold_min ?? "—"}m) · {getExecModePlain(matched.v23.exec_mode, matched.v23.maker_exchange)} · {matched.v23.leverage_int ?? 2}x{fmtTranchePlain(matched.v23.tranche_weights)} {fmtWeights(matched.v23.tranche_weights)} · stepClose=[]
              </span>
            </div>
          </div>
        </div>
      </div>
    );
  }

  if (blocked) {
    return (
      <div className="hv23-dossier-strip is-blocked" data-testid="hv23-dossier-compare-strip">
        <div className="hv23-ds-head">
          <Tooltip mouseEnterDelay={0.15} title="旧引擎推了该标的，但 v2.3 规则未通过（详见右侧红牌拒因）。">
            <Tag color="red" icon={<StopOutlined />} className="hv23-tip-tag" style={{ marginInlineEnd: 0 }}>
              旧推 · v2.3 拦截
            </Tag>
          </Tooltip>
          {blocked.reject_badges.map((b, i) => (
            <Tooltip
              key={`ds-rj-${i}`}
              mouseEnterDelay={0.15}
              title={getRejectTooltip(blocked.reject_codes?.[i], b, blocked.v23.rejects)}
            >
              <Tag color="red" className="hv23-tip-tag" style={{ marginInlineEnd: 0 }}>
                {b}
              </Tag>
            </Tooltip>
          ))}
          <span className="hv23-mono hv23-ds-preset">
            旧 {blocked.legacy.tier} V*{fmtSignedPct(blocked.legacy.v_star)} → v2.3 V*{fmtSignedPct(blocked.v23.v_star)}
          </span>
        </div>
        {blocked.v23.rejects && blocked.v23.rejects.length > 0 ? (
          <div className="hv23-detail-note">{blocked.v23.rejects.map((r) => r.detail).join("；")}</div>
        ) : null}
      </div>
    );
  }

  if (added) {
    return (
      <div className="hv23-dossier-strip is-added" data-testid="hv23-dossier-compare-strip">
        <div className="hv23-ds-head">
          <Tooltip mouseEnterDelay={0.15} title="旧队列未推、由 Huice v2.3 专项新轨挖掘出的增量机会。">
            <Tag color="purple" icon={<PlusCircleOutlined />} className="hv23-tip-tag" style={{ marginInlineEnd: 0 }}>
              {added.shadow_badge || "[v2.3 影子新增]"}
            </Tag>
          </Tooltip>
          {added.v23.tradfi_offhours ? (
            <Tooltip mouseEnterDelay={0.15} title={getOffhoursTooltip(added.v23)}>
              <Tag color="warning" className="hv23-tip-tag" style={{ marginInlineEnd: 0 }}>
                盘外休市·慎扛隔夜
              </Tag>
            </Tooltip>
          ) : null}
          {added.v23.reset_blackout ? (
            <Tooltip mouseEnterDelay={0.15} title={getResetBlackoutTooltip(added.v23)}>
              <Tag color="warning" className="hv23-tip-tag" style={{ marginInlineEnd: 0 }}>
                整点防踩踏
              </Tag>
            </Tooltip>
          ) : null}
          {added.v23.sub_track_badge ? (
            <Tooltip mouseEnterDelay={0.15} title={getSubTrackTooltip(added.v23.sub_track, added.v23.sub_track_badge)}>
              <Tag
                color={SUB_TRACK_TAG_COLOR[added.v23.sub_track || ""] || "cyan"}
                className="hv23-tip-tag"
                style={{ marginInlineEnd: 0 }}
              >
                {added.v23.sub_track_badge}
              </Tag>
            </Tooltip>
          ) : null}
          <Tooltip mouseEnterDelay={0.15} title={buildTechnicalTooltip(added.v23)}>
            <span className="hv23-mono hv23-ds-preset hv23-tip-tag">
              {added.v23.tier} 级 · V* {fmtSignedPct(added.v23.v_star)} · {getHorizonPlain(added.v23.h_star) || "—"}({added.v23.hold_min ?? "—"}m) · {getExecModePlain(added.v23.exec_mode, added.v23.maker_exchange)} · {added.v23.leverage_int ?? 2}x{fmtTranchePlain(added.v23.tranche_weights)} {fmtWeights(added.v23.tranche_weights)}
            </span>
          </Tooltip>
        </div>
        {added.v23.reasons && added.v23.reasons.length > 0 ? (
          <div className="hv23-detail-note">
            <ThunderboltOutlined style={{ marginRight: 4 }} />
            {added.v23.reasons.join(" ｜ ")}
          </div>
        ) : null}
      </div>
    );
  }

  if (routeEval && !routeEval.passed && routeEval.rejects && routeEval.rejects.length > 0) {
    return (
      <div className="hv23-dossier-strip is-blocked" data-testid="hv23-dossier-compare-strip">
        <div className="hv23-ds-head">
          <Tooltip mouseEnterDelay={0.15} title="该路线未通过 Huice v2.3 规则筛选。">
            <Tag color="red" icon={<StopOutlined />} className="hv23-tip-tag" style={{ marginInlineEnd: 0 }}>
              v2.3 评估拦截
            </Tag>
          </Tooltip>
          {routeEval.rejects.map((r, i) => (
            <Tooltip key={`ev-rj-${i}`} mouseEnterDelay={0.15} title={getRejectTooltip(r.code, r.label, routeEval.rejects)}>
              <Tag color="red" className="hv23-tip-tag" style={{ marginInlineEnd: 0 }}>
                {r.label}
              </Tag>
            </Tooltip>
          ))}
        </div>
        <div className="hv23-detail-note">{routeEval.rejects.map((r) => r.detail).join("；")}</div>
      </div>
    );
  }

  return null;
}
