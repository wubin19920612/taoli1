import { Alert, Button, Checkbox, Descriptions, Form, InputNumber, Modal, Radio, Space, Switch, Typography } from "antd";
import type { FormInstance } from "antd";
import { useCallback, useState } from "react";
import type { AstroFuturesCardType, MarketType } from "../../api/types";
import type { AstroActionResult, AstroCardCreateRequest, AstroCardVariant, AstroPairPlan, ArbMvpStatus, CardTarget, InstrumentSpreadComparison } from "../../api/types";
import { AstroCardVariantSelector, selectedAstroRoutes, supportsAstroCardVariant } from "../AstroCardVariantSelector";
export type AstroSizingFormValues = Required<Pick<AstroCardCreateRequest,
  "max_trade_usdt" | "leverage" | "min_notional" | "max_notional" | "open_enabled" | "card_variant" | "save_as_default">>;

export function previewFuturesType(plan: AstroPairPlan | null, target: CardTarget): AstroFuturesCardType | undefined {
  const type = plan?.pair?.type;
  if (target !== "astro" || type === "SF" || type === "FS") return undefined;
  if (type === "FR" || type === "FF") return type;
  return plan?.futures_card_type ?? undefined;
}

const rateMultiplyUnits = new Map([
  ["T", 1e12], ["B", 1e9], ["M", 1e6], ["K", 1e3],
  ["1/K", 1e-3], ["1/M", 1e-6], ["1/B", 1e-9], ["1/T", 1e-12]
]);

function positiveDecimal(value: unknown): number | null {
  if (typeof value !== "number" &&
      (typeof value !== "string" || !/^[+-]?(?:\d+\.?\d*|\.\d+)(?:e[+-]?\d+)?$/i.test(value.trim()))) return null;
  const parsed = Number(value);
  return Number.isFinite(parsed) && parsed > 0 ? parsed : null;
}

function parseRateMultiply(value: unknown): number | null {
  if (value == null || value === "") return 1;
  if (typeof value === "string") {
    const unit = rateMultiplyUnits.get(value.trim().toUpperCase());
    if (unit !== undefined) return unit;
  }
  return positiveDecimal(value);
}

export function formatAstroThreshold(pair: AstroPairPlan["pair"], field: "openPosition" | "closePosition") {
  const raw = pair?.[field];
  const display = String(raw ?? "-");
  if (pair?.type !== "FR") return display;
  const reference = positiveDecimal(pair.regressionValue);
  const ratio = positiveDecimal(raw);
  const multiplier = parseRateMultiply(pair.rateMultiply);
  if (reference === null || ratio === null || multiplier === null) return display;
  const scaled = ratio * multiplier;
  if (!Number.isFinite(scaled) || scaled <= 0) return display;
  const size = Math.max(reference, scaled);
  const pct = 200 * ((reference - scaled) / size) / (reference / size + scaled / size);
  return `${display}（≈ ${signedPct(pct, 2)}）`;
}

export type FuturesPreviewSelection = { type: AstroFuturesCardType; canUseFf: boolean };

export function FuturesCardSelector({ plan, target, pendingSelection, disabled, onChange }: {
  plan: AstroPairPlan | null; target: CardTarget; pendingSelection?: FuturesPreviewSelection | null;
  disabled: boolean; onChange: (type: AstroFuturesCardType) => void;
}) {
  if (target !== "astro" || plan?.pair?.type === "SF" || plan?.pair?.type === "FS") return null;
  const previewedType = previewFuturesType(plan, target);
  const type = previewedType ?? pendingSelection?.type;
  if (!type) return null;
  const canUseFf = plan ? plan.can_use_ff === true : pendingSelection?.canUseFf === true;
  return <div>合约卡型{" "}
    <Radio.Group aria-label="合约卡型" value={type} disabled={disabled} onChange={e => onChange(e.target.value)}>
      <Radio value="FR">FR（推荐）</Radio>
      <Radio value="FF" disabled={disabled || !canUseFf}>FF</Radio>
    </Radio.Group>
    {previewedType === "FR" && plan?.can_use_ff === false &&
      <Typography.Text type="secondary">两腿基础币或价格倍率不同，仅支持 FR</Typography.Text>}
    {pendingSelection && !disabled && (type === "FR" || canUseFf) &&
      <Button size="small" onClick={() => onChange(type)}>重试预览</Button>}
  </div>;
}

export function useAstroSubmitResult() {
  const [result, storeResult] = useState<AstroActionResult | null>(null);
  const [confirmed, setConfirmed] = useState(false);
  const required = result?.action === "confirm_paused_ff_override";
  const setResult = useCallback((next: AstroActionResult | null) => {
    storeResult(next);
    setConfirmed(false);
  }, []);
  return {
    result, required, confirmed: required && confirmed, setConfirmed, setResult
  };
}

export function PausedCardConfirmation({ submission, disabled }: {
  submission: ReturnType<typeof useAstroSubmitResult>; disabled: boolean;
}) {
  if (!submission.required) return null;
  return <Checkbox checked={submission.confirmed} disabled={disabled} onChange={e => submission.setConfirmed(e.target.checked)}>
    确认在同路线暂停空仓旧卡旁创建暂停禁开的新卡（启用前请先在 Astro 核查并删除旧卡）
  </Checkbox>;
}
export type AstroSpreadDisplay = Pick<InstrumentSpreadComparison, "buy_exchange" | "buy_market_type" | "buy_ask" | "sell_exchange" | "sell_market_type" | "sell_bid" | "opportunity_type">;
interface Props {
  astroSpread: AstroSpreadDisplay | null; astroSymbol: string; astroReversed: boolean;
  astroPlan: AstroPairPlan | null; astroPreviewLoading: boolean; astroPreviewError: string;
  futuresPreviewSelection?: FuturesPreviewSelection | null;
  astroSubmitLoading: boolean; submission: ReturnType<typeof useAstroSubmitResult>; astroSubmitError: string;
  changeFuturesCardType: (type: AstroFuturesCardType) => void;
  astroSizingForm: FormInstance<AstroSizingFormValues>; cardTarget: CardTarget; arbStatus: ArbMvpStatus | null;
  readyPreviewTarget: CardTarget | null; selectedCardVariant: AstroCardVariant;
  closeAstroPreview: () => void; submitAstroCard: () => void; changeCardTarget: (target: CardTarget) => void;
  astroOnly?: boolean;
  templateThresholds?: { open: number; close: number };
}
const exchangeLabels: Record<string, string> = {
  aster: "Aster",
  binance: "Binance",
  bitget: "Bitget",
  bybit: "Bybit",
  gate: "Gate",
  hyperliquid: "Hyperliquid",
  lighter: "Lighter",
  "rh-lighter": "RH Lighter",
  arcus: "Arcus",
  okx: "OKX"
};
function price(value: number | null | undefined): string {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    return "-";
  }
  const abs = Math.abs(value);
  if (abs >= 10_000) return value.toLocaleString("en-US", { maximumFractionDigits: 2 });
  if (abs >= 100) return value.toFixed(3).replace(/0+$/, "").replace(/\.$/, "");
  if (abs >= 1) return value.toFixed(5).replace(/0+$/, "").replace(/\.$/, "");
  return value.toPrecision(6);
}

function signedPct(value: number | null | undefined, digits = 3): string {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    return "-";
  }
  return `${value >= 0 ? "+" : ""}${value.toFixed(digits)}%`;
}

function marketTypeLabel(value: MarketType): string {
  return value === "spot" ? "现货" : "永续";
}

export function AstroCardCreateModal({ astroSpread, astroSymbol, astroReversed, astroPlan, astroPreviewLoading, astroPreviewError, futuresPreviewSelection, astroSubmitLoading, submission, changeFuturesCardType, astroSubmitError, astroSizingForm, cardTarget, arbStatus, readyPreviewTarget, selectedCardVariant, closeAstroPreview, submitAstroCard, changeCardTarget, astroOnly = false, templateThresholds }: Props) {
 const astroSubmitResult = submission.result;
 return (
      <Modal
        open={astroSpread !== null}
        title={astroReversed ? "反向创建 Astro 卡片" : "创建 Astro 卡片"}
        width={760}
        onCancel={closeAstroPreview}
        closable={!astroSubmitLoading}
        keyboard={!astroSubmitLoading}
        maskClosable={!astroSubmitLoading}
        footer={[
          <Button key="close" disabled={astroSubmitLoading} onClick={closeAstroPreview}>关闭</Button>,
          <Button
            key="submit"
            type="primary"
            loading={astroSubmitLoading}
            disabled={readyPreviewTarget !== cardTarget || astroPreviewLoading || astroSubmitLoading || !astroPlan?.pair || !astroPlan.can_submit
              || (submission.required && !submission.confirmed)
              || (cardTarget === "astro" && !supportsAstroCardVariant(astroPlan.route_variants, selectedCardVariant))}
            onClick={() => void submitAstroCard()}
          >
            确认创建
          </Button>
        ]}
        destroyOnHidden
      >
        {astroSpread && astroSymbol ? (
          <Space direction="vertical" size={12} className="astro-preview-panel">
            <div>
              <Typography.Text>建卡目标</Typography.Text>{" "}
              <Radio.Group value={cardTarget} disabled={astroSubmitLoading} onChange={(event) => void changeCardTarget(event.target.value)}>
                <Radio value="astro">Astro</Radio>
                {!astroOnly ? <Radio value="arb_paper" disabled={!arbStatus?.paper?.configured}>arb-mvp 模拟盘</Radio> : null}
                {!astroOnly ? <Radio value="arb_live" disabled={!arbStatus?.live?.configured}>arb-mvp live</Radio> : null}
              </Radio.Group>
            </div>
            {cardTarget !== "astro" ? <Alert type="info" showIcon message="arb-mvp 卡片建好后是 STOPPED、禁止开仓，需要在 arb-mvp 界面手动开始交易" /> : null}

            <FuturesCardSelector plan={astroPlan} target={cardTarget} pendingSelection={futuresPreviewSelection}
              disabled={astroPreviewLoading || astroSubmitLoading} onChange={changeFuturesCardType} />
            <Descriptions bordered size="small" column={2}>
              <Descriptions.Item label="标的">{astroSymbol}</Descriptions.Item>
              <Descriptions.Item label="卡片名称">{String(astroPlan?.pair?.name ?? "-")}</Descriptions.Item>
              <Descriptions.Item label="卡片类型">{String(astroPlan?.pair?.type ?? astroSpread.opportunity_type ?? "-")}</Descriptions.Item>
              {cardTarget === "astro" ? (<Descriptions.Item label="Astro 路线">
                {selectedAstroRoutes(astroPlan?.route_variants, selectedCardVariant)}
              </Descriptions.Item>) : null}
              <Descriptions.Item label="买入">
                {exchangeLabels[astroSpread.buy_exchange] ?? astroSpread.buy_exchange} · {marketTypeLabel(astroSpread.buy_market_type)} · Ask {price(astroSpread.buy_ask)}
              </Descriptions.Item>
              <Descriptions.Item label="卖出">
                {exchangeLabels[astroSpread.sell_exchange] ?? astroSpread.sell_exchange} · {marketTypeLabel(astroSpread.sell_market_type)} · Bid {price(astroSpread.sell_bid)}
              </Descriptions.Item>
              <Descriptions.Item label="预览可成交差价">{signedPct(astroPlan?.source_open_spread_pct)}</Descriptions.Item>
              {templateThresholds ? <Descriptions.Item label="模板开仓价差">≥ {signedPct(templateThresholds.open, 4)}</Descriptions.Item> : null}
              {templateThresholds ? <Descriptions.Item label="模板平仓价差">≤ {signedPct(templateThresholds.close, 4)}</Descriptions.Item> : null}
              {cardTarget === "astro" && astroPlan?.pair?.type === "FR" && <Descriptions.Item label="回归参考值" span={2}>
                {String(astroPlan.pair.regressionValue ?? "-")}（FR 满足 开仓比率 &lt; 平仓比率）
              </Descriptions.Item>}
              <Descriptions.Item label={cardTarget === "astro" ? "Astro 开仓阈值" : "开仓阈值"}>{cardTarget === "astro" ? formatAstroThreshold(astroPlan?.pair ?? null, "openPosition") : String(astroPlan?.pair?.openSpread ?? "-")}</Descriptions.Item>
              {cardTarget === "astro" ? <Descriptions.Item label="Astro 平仓阈值">{formatAstroThreshold(astroPlan?.pair ?? null, "closePosition")}</Descriptions.Item> : null}
              <Descriptions.Item label="允许提交">{astroPlan?.can_submit ? "是" : "否"}</Descriptions.Item>
            </Descriptions>
            {astroPreviewLoading ? <Alert type="info" showIcon message="正在按最新行情生成卡片预览" /> : null}
            {astroReversed ? (
              <Alert
                type="warning"
                showIcon
                message="当前为反向建卡"
                description={astroPlan?.pair?.type === "FS"
                  ? "将使用 FS 类型买入永续、卖出现货，并主动承受当前可成交价差；请确认现货侧有可卖余额或借币能力。"
                  : "将交换买卖方向并主动承受当前可成交价差；请核对开平仓阈值和资金费率。"}
              />
            ) : null}
            {astroPreviewError ? <Alert type="error" showIcon message={astroPreviewError} /> : null}
            {astroSubmitError ? <Alert type="error" showIcon message={astroSubmitError} /> : null}
            {astroSubmitResult ? (
              <Alert
                type={astroSubmitResult.status === "created" || astroSubmitResult.status === "updated" ? "success" : astroSubmitResult.status === "failed" ? "error" : "warning"}
                showIcon
                message={astroSubmitResult.message}
              />
            ) : null}
            <PausedCardConfirmation submission={submission} disabled={astroSubmitLoading} />
            {astroSubmitResult?.warnings?.length ? (
              <Alert type="warning" showIcon message={astroSubmitResult.warnings.join("；")} />
            ) : null}
            {astroPlan?.blockers.length ? <Alert type="error" showIcon message="当前不能创建" description={astroPlan.blockers.join("；")} /> : null}
            {astroPlan?.warnings.length ? <Alert type="warning" showIcon message={astroPlan.warnings.join("；")} /> : null}
            {cardTarget !== "astro" && astroPlan?.pair ? <pre className="astro-preview-json">{JSON.stringify(astroPlan.pair, null, 2)}</pre> : null}
            {astroPlan?.pair ? (
              <Form form={astroSizingForm} layout="vertical" disabled={astroSubmitLoading} className="astro-sizing-form"
                onValuesChange={changed => { if (changed.card_variant && submission.required) submission.setResult(null); }}>
                <div className="form-grid">
                  <Form.Item label={cardTarget === "astro" ? "单笔金额 USDT" : "最大持仓 (USD)"} name="max_trade_usdt" rules={[{ required: true }]}>
                    <InputNumber min={0.01} step={1} className="wide-input" />
                  </Form.Item>
                  <Form.Item label="杠杆" name="leverage" rules={[{ required: true }]}>
                    <InputNumber min={1} step={1} className="wide-input" />
                  </Form.Item>
                  <Form.Item label="最小名义金额 USDT" name="min_notional" rules={[{ required: true }]}>
                    <InputNumber min={0} step={1} className="wide-input" />
                  </Form.Item>
                  <Form.Item label="最大名义金额 USDT" name="max_notional" rules={[{ required: true }]}>
                    <InputNumber min={0.01} step={1} className="wide-input" />
                  </Form.Item>
                  {cardTarget === "astro" ? (<Form.Item label="创建后允许开仓" name="open_enabled" valuePropName="checked">
                    <Switch checkedChildren="开启" unCheckedChildren="关闭" />
                  </Form.Item>) : null}
                </div>
                {cardTarget === "astro" ? (<Form.Item label="建卡路线" name="card_variant" rules={[{ required: true }]}>
                  <AstroCardVariantSelector routes={astroPlan.route_variants} />
                </Form.Item>) : null}
                <Form.Item name="save_as_default" valuePropName="checked">
                  <Checkbox>保存为全局建卡默认值</Checkbox>
                </Form.Item>
              </Form>
            ) : null}
          </Space>
        ) : null}
      </Modal>
 );
}
