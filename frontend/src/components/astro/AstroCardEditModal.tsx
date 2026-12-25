import { Alert, Button, Col, InputNumber, Modal, Row, Space, Switch, Tag, Typography, theme } from "antd";
import { useEffect, useRef, useState } from "react";

import {
  previewWebAstroCard,
  type ConditionInput,
  type WebAstroCard,
  type WebAstroCardCommitResponse,
  type WebAstroCardParamChangesInput,
  type WebAstroCardPreviewResponse,
  type WebAstroSwitchStatus,
} from "../../api/astroCards";
import type { RecommendedAstroParams } from "../../api/triage";
import { AstroCardConfirmModal } from "./AstroCardConfirmModal";
import { formatPct } from "./AstroCardFormatters";

interface AstroCardEditModalProps {
  open: boolean;
  card: WebAstroCard | null;
  liveCard?: WebAstroCard | null;
  switchStatus: WebAstroSwitchStatus | null;
  referenceParams?: RecommendedAstroParams | null;
  initialPatch?: Partial<WebAstroCardParamChangesInput> | null;
  onCancel: () => void;
  onCommitted: (res: WebAstroCardCommitResponse) => void;
  onCardSynced?: (card: WebAstroCard) => void;
}

export function AstroCardEditModal({
  open,
  card,
  liveCard,
  switchStatus,
  referenceParams,
  initialPatch,
  onCancel,
  onCommitted,
  onCardSynced,
}: AstroCardEditModalProps) {
  const { token } = theme.useToken();
  const [openAuto, setOpenAuto] = useState(true);
  const [openPct, setOpenPct] = useState<number | null>(null);
  const [closeAuto, setCloseAuto] = useState(true);
  const [closePct, setClosePct] = useState<number | null>(null);
  const [maxTradeUsdt, setMaxTradeUsdt] = useState<number | null>(null);
  const [minNotional, setMinNotional] = useState<number | null>(null);
  const [maxNotional, setMaxNotional] = useState<number | null>(null);
  const [leverage, setLeverage] = useState<number | null>(null);

  const [previewLoading, setPreviewLoading] = useState(false);
  const [localError, setLocalError] = useState<string | null>(null);
  const [previewRes, setPreviewRes] = useState<WebAstroCardPreviewResponse | null>(null);
  const [pendingChanges, setPendingChanges] = useState<WebAstroCardParamChangesInput | undefined>(undefined);
  const [confirmOpen, setConfirmOpen] = useState(false);

  const baseSnapshotRef = useRef<{ fp: string; holding: boolean } | null>(null);
  const baseCardRef = useRef<WebAstroCard | null>(null);

  const loadFromCard = (src: WebAstroCard, patch?: Partial<WebAstroCardParamChangesInput> | null) => {
    const nextOpen =
      patch?.open_condition_pct !== undefined
        ? patch.open_condition_pct
        : src.open_auto
          ? src.open_condition_pct
          : "Infinity";
    setOpenAuto(nextOpen !== "Infinity" && nextOpen !== "-Infinity");
    setOpenPct(typeof nextOpen === "number" ? nextOpen : src.open_condition_pct);

    const nextClose =
      patch?.close_condition_pct !== undefined
        ? patch.close_condition_pct
        : src.close_auto
          ? src.close_condition_pct
          : "Infinity";
    setCloseAuto(nextClose !== "Infinity" && nextClose !== "-Infinity");
    setClosePct(typeof nextClose === "number" ? nextClose : src.close_condition_pct);

    setMaxTradeUsdt(patch?.max_trade_usdt ?? src.max_trade_usdt);
    setMinNotional(patch?.min_notional ?? src.min_notional);
    setMaxNotional(patch?.max_notional ?? src.max_notional);
    setLeverage(patch?.leverage ?? src.leverage);
    baseSnapshotRef.current = { fp: src.config_fingerprint, holding: src.holding };
    baseCardRef.current = src;
    setLocalError(null);
  };

  useEffect(() => {
    if (open && card) {
      loadFromCard(card, initialPatch);
      setPreviewRes(null);
      setConfirmOpen(false);
    }
  }, [open, card?.id, initialPatch]);

  if (!card) return null;

  const latest = liveCard && liveCard.id === card.id ? liveCard : card;
  const remoteDrifted =
    baseSnapshotRef.current !== null &&
    (latest.config_fingerprint !== baseSnapshotRef.current.fp ||
      latest.holding !== baseSnapshotRef.current.holding);

  const maxLev = switchStatus?.max_leverage ?? 10;
  const canWrite = Boolean(switchStatus?.effective);
  const isDryRun = Boolean(switchStatus?.dry_run_only);
  const hasStepOpen = Boolean(card.has_step_open || latest.has_step_open);
  const hasStepClose = Boolean(card.has_step_close || latest.has_step_close);

  const buildChanges = (): WebAstroCardParamChangesInput | null => {
    const refCard = baseCardRef.current ?? card;
    const next: WebAstroCardParamChangesInput = {};
    let targetOpen: ConditionInput | null = null;
    if (!hasStepOpen) {
      // 开仓条件（仅非梯度卡允许改写，防止误覆盖 Astro 占位值 0/10/Infinity）
      const origOpen: ConditionInput | null = refCard.open_auto ? refCard.open_condition_pct : "Infinity";
      targetOpen = openAuto ? openPct : "Infinity";
      if (targetOpen === null) {
        setLocalError("请填写开仓条件百分比，或切换为「不自动」");
        return null;
      }
      if (targetOpen !== origOpen) {
        next.open_condition_pct = targetOpen;
      }
    }

    let targetClose: ConditionInput | null = null;
    if (!hasStepClose) {
      // 清仓条件（仅非梯度卡允许改写）
      const origClose: ConditionInput | null = refCard.close_auto ? refCard.close_condition_pct : "Infinity";
      targetClose = closeAuto ? closePct : "Infinity";
      if (targetClose === null) {
        setLocalError("请填写清仓条件百分比，或切换为「不自动」");
        return null;
      }
      if (targetClose !== origClose) {
        next.close_condition_pct = targetClose;
      }
    }

    if (maxTradeUsdt !== null && maxTradeUsdt !== refCard.max_trade_usdt) {
      next.max_trade_usdt = maxTradeUsdt;
    }
    if (minNotional !== null && minNotional !== refCard.min_notional) {
      next.min_notional = minNotional;
    }
    if (maxNotional !== null && maxNotional !== refCard.max_notional) {
      next.max_notional = maxNotional;
    }
    if (leverage !== null && leverage !== refCard.leverage) {
      next.leverage = leverage;
    }

    if (Object.keys(next).length === 0) {
      setLocalError("尚未修改任何参数");
      return null;
    }
    const effectiveOpenForCheck: ConditionInput | null = hasStepOpen
      ? (refCard.open_condition_pct ?? null)
      : targetOpen;
    const effectiveCloseForCheck: ConditionInput | null = hasStepClose
      ? (refCard.close_condition_pct ?? null)
      : targetClose;
    if (
      typeof effectiveOpenForCheck === "number" &&
      typeof effectiveCloseForCheck === "number" &&
      effectiveOpenForCheck <= effectiveCloseForCheck
    ) {
      setLocalError("开仓条件必须大于清仓条件");
      return null;
    }
    if (minNotional !== null && maxNotional !== null && minNotional > maxNotional) {
      setLocalError("单笔最小下单额(U) 不能大于单笔最大下单额(U)");
      return null;
    }
    if (minNotional !== null && maxTradeUsdt !== null && minNotional > maxTradeUsdt) {
      setLocalError("单笔最小下单额(U) 不能大于总仓位上限(U)");
      return null;
    }
    return next;
  };

  const handlePreview = async () => {
    if (!card.id) return;
    setLocalError(null);
    const changes = buildChanges();
    if (!changes) return;
    setPreviewLoading(true);
    try {
      const res = await previewWebAstroCard(card.id, { kind: "params", changes });
      if (!res.changed) {
        setLocalError("服务端计算差异为空（与远端现值一致）");
        return;
      }
      setPendingChanges(changes);
      setPreviewRes(res);
      setConfirmOpen(true);
    } catch (err: unknown) {
      setLocalError(err instanceof Error ? err.message : "预览失败");
    } finally {
      setPreviewLoading(false);
    }
  };

  return (
    <>
      <Modal
        open={open}
        onCancel={onCancel}
        width={680}
        destroyOnClose
        title={
          <Space size={8} wrap>
            <span>编辑参数 · {card.name}</span>
            <Tag>{card.type}</Tag>
            <Tag color={card.route_variant === "gc" ? "purple" : "default"}>
              {card.route_variant === "gc" ? "GC 跨所共享" : "原生路由"}
            </Tag>
            {card.holding ? <Tag color="orange">持仓 {card.notional_usdt} U</Tag> : null}
          </Space>
        }
        footer={
          <Space>
            <Button onClick={onCancel}>关闭</Button>
            <Button
              type="primary"
              loading={previewLoading}
              disabled={!canWrite && !isDryRun}
              onClick={() => void handlePreview()}
            >
              {isDryRun && !canWrite ? "演练预览差异 (Dry-Run)" : "预览差异并确认"}
            </Button>
          </Space>
        }
      >
        <Space direction="vertical" size={12} style={{ width: "100%" }}>
          {remoteDrifted ? (
            <Alert
              type="warning"
              showIcon
              message="远端卡片参数或持仓状态已变化（为防丢失未自动覆盖表单）"
              action={
                <Button size="small" onClick={() => loadFromCard(latest)}>
                  加载最新值
                </Button>
              }
            />
          ) : null}

          {!canWrite ? (
            <Alert
              type={isDryRun ? "info" : "warning"}
              showIcon
              message={switchStatus?.reason || "网页改卡当前处于只读态"}
            />
          ) : null}

          {hasStepOpen || hasStepClose ? (
            <Alert
              type="info"
              showIcon
              data-testid="astro-edit-step-warning"
              message="当前卡片已启用 Astro 梯度开清，基础阈值由梯度接管，请前往 Astro 后台调整梯档"
              description={`已锁定：${[hasStepOpen ? "开仓条件" : "", hasStepClose ? "清仓条件" : ""].filter(Boolean).join(" / ")}（保留原始配置不覆盖，其余限额/杠杆仍可安全微调）。`}
            />
          ) : null}

          {referenceParams ? (
            <div
              style={{
                padding: "8px 12px",
                borderRadius: token.borderRadius,
                border: `1px dashed ${token.colorPrimaryBorder}`,
                background: token.colorInfoBg,
                fontSize: 12,
              }}
            >
              <Typography.Text strong>一屏研判推荐参数只读对比（不自动填入目标值）：</Typography.Text>
              <div style={{ marginTop: 4 }}>
                推荐开仓 <strong>{formatPct(referenceParams.open_spread_pct)}</strong> ｜ 推荐清仓{" "}
                <strong>
                  {referenceParams.disable_close ? "禁清" : formatPct(referenceParams.close_spread_pct)}
                </strong>{" "}
                ｜ 总上限 <strong>{referenceParams.max_trade_usdt} U</strong> ｜ 单笔{" "}
                <strong>
                  {referenceParams.min_notional}~{referenceParams.max_notional} U
                </strong>{" "}
                ｜ 杠杆 <strong>{referenceParams.leverage}x</strong>
              </div>
            </div>
          ) : null}

          <Row gutter={[12, 12]}>
            <Col span={12}>
              <Space direction="vertical" size={4} style={{ width: "100%" }}>
                <Space style={{ justifyContent: "space-between", width: "100%" }}>
                  <Space size={4}>
                    <Typography.Text strong>开仓条件 (%)</Typography.Text>
                    {hasStepOpen ? <Tag color="blue" style={{ margin: 0, fontSize: 10 }}>梯</Tag> : null}
                  </Space>
                  <Space size={4}>
                    <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                      自动开仓
                    </Typography.Text>
                    <Switch
                      size="small"
                      checked={openAuto}
                      disabled={hasStepOpen}
                      onChange={(checked) => {
                        setOpenAuto(checked);
                        if (checked && openPct === null) setOpenPct(1.0);
                      }}
                    />
                  </Space>
                </Space>
                {openAuto ? (
                  <InputNumber
                    style={{ width: "100%" }}
                    min={-50}
                    max={50}
                    step={0.05}
                    precision={4}
                    addonAfter="%"
                    disabled={hasStepOpen}
                    value={openPct}
                    onChange={(v) => setOpenPct(typeof v === "number" ? v : null)}
                  />
                ) : (
                  <Tag color="default">不自动开仓（写回 Infinity）</Tag>
                )}
                <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                  当前实开：{formatPct(latest.open_spread_now)}
                  {latest.ratio_mode ? ` · 比值卡基准 ${latest.regression_value ?? "—"} / 倍率 ${latest.rate_multiply ?? "1"}` : ""}
                </Typography.Text>
              </Space>
            </Col>

            <Col span={12}>
              <Space direction="vertical" size={4} style={{ width: "100%" }}>
                <Space style={{ justifyContent: "space-between", width: "100%" }}>
                  <Space size={4}>
                    <Typography.Text strong>清仓条件 (%)</Typography.Text>
                    {hasStepClose ? <Tag color="blue" style={{ margin: 0, fontSize: 10 }}>梯</Tag> : null}
                  </Space>
                  <Space size={4}>
                    <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                      自动清仓
                    </Typography.Text>
                    <Switch
                      size="small"
                      checked={closeAuto}
                      disabled={hasStepClose}
                      onChange={(checked) => {
                        setCloseAuto(checked);
                        if (checked && closePct === null) setClosePct(0.1);
                      }}
                    />
                  </Space>
                </Space>
                {closeAuto ? (
                  <InputNumber
                    style={{ width: "100%" }}
                    min={-50}
                    max={50}
                    step={0.05}
                    precision={4}
                    addonAfter="%"
                    disabled={hasStepClose}
                    value={closePct}
                    onChange={(v) => setClosePct(typeof v === "number" ? v : null)}
                  />
                ) : (
                  <Tag color="orange">不自动清仓（写回 Infinity）</Tag>
                )}
                <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                  当前实清：{formatPct(latest.close_spread_now)}
                </Typography.Text>
              </Space>
            </Col>

            <Col span={12}>
              <Space direction="vertical" size={4} style={{ width: "100%" }}>
                <Typography.Text strong>总仓位上限 (maxTradeUSDT)</Typography.Text>
                <InputNumber
                  style={{ width: "100%" }}
                  min={0.01}
                  step={50}
                  addonAfter="U"
                  value={maxTradeUsdt}
                  onChange={(v) => setMaxTradeUsdt(typeof v === "number" ? v : null)}
                />
              </Space>
            </Col>

            <Col span={12}>
              <Space direction="vertical" size={4} style={{ width: "100%" }}>
                <Typography.Text strong>杠杆倍数 (1 ~ {maxLev}x)</Typography.Text>
                <InputNumber
                  style={{ width: "100%" }}
                  min={1}
                  max={maxLev}
                  step={1}
                  precision={0}
                  addonAfter="x"
                  value={leverage}
                  onChange={(v) => setLeverage(typeof v === "number" ? v : null)}
                />
              </Space>
            </Col>

            <Col span={12}>
              <Space direction="vertical" size={4} style={{ width: "100%" }}>
                <Typography.Text strong>单笔最小下单额 (minNotional)</Typography.Text>
                <InputNumber
                  style={{ width: "100%" }}
                  min={0.01}
                  step={10}
                  addonAfter="U"
                  value={minNotional}
                  onChange={(v) => setMinNotional(typeof v === "number" ? v : null)}
                />
              </Space>
            </Col>

            <Col span={12}>
              <Space direction="vertical" size={4} style={{ width: "100%" }}>
                <Typography.Text strong>单笔最大下单额 (maxNotional)</Typography.Text>
                <InputNumber
                  style={{ width: "100%" }}
                  min={0.01}
                  step={50}
                  addonAfter="U"
                  value={maxNotional}
                  onChange={(v) => setMaxNotional(typeof v === "number" ? v : null)}
                />
              </Space>
            </Col>
          </Row>

          {maxNotional !== null && maxTradeUsdt !== null && maxNotional > maxTradeUsdt ? (
            <Alert
              type="info"
              showIcon
              message="提示：单笔最大下单额大于总仓位上限属 Astro 常态，执行时将按剩余可用额度截断。"
            />
          ) : null}

          {localError ? <Alert type="error" showIcon message={localError} /> : null}
        </Space>
      </Modal>

      <AstroCardConfirmModal
        open={confirmOpen}
        preview={previewRes}
        changes={pendingChanges}
        onCancel={() => setConfirmOpen(false)}
        onPreviewReplaced={(next) => setPreviewRes(next)}
        onCardSynced={onCardSynced}
        onSuccess={(res) => {
          setConfirmOpen(false);
          onCommitted(res);
        }}
      />
    </>
  );
}
