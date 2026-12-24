import { Alert, Button, Checkbox, Input, InputNumber, Modal, Space, Table, Tag, Typography, theme } from "antd";
import type { ColumnsType } from "antd/es/table";
import { useEffect, useMemo, useRef, useState } from "react";

import {
  AstroCardApiError,
  commitWebAstroCard,
  createIdempotencyKey,
  previewWebAstroCard,
  reconcileWebAstroOp,
  type WebAstroCard,
  type WebAstroCardCommitResponse,
  type WebAstroCardParamChangesInput,
  type WebAstroCardPreviewResponse,
  type WebAstroCardSafeCloseInput,
  type WebAstroCardToggleInput,
  type WebAstroDiffItem,
} from "../../api/astroCards";
import { riskLevelMeta } from "./AstroCardFormatters";

interface AstroCardConfirmModalProps {
  open: boolean;
  preview: WebAstroCardPreviewResponse | null;
  toggle?: WebAstroCardToggleInput;
  changes?: WebAstroCardParamChangesInput;
  safeClose?: WebAstroCardSafeCloseInput;
  onCancel: () => void;
  onSuccess: (res: WebAstroCardCommitResponse) => void;
  onCardSynced?: (card: WebAstroCard) => void;
  onPreviewReplaced?: (nextPreview: WebAstroCardPreviewResponse) => void;
  onDeleted?: (cardId: string) => void;
  onUnknownOp?: (cardId: string, opId: string) => void;
  onAfterDeleteRejected?: () => void;
}

export function AstroCardConfirmModal({
  open,
  preview,
  toggle,
  changes,
  safeClose,
  onCancel,
  onSuccess,
  onCardSynced,
  onPreviewReplaced,
  onDeleted,
  onUnknownOp,
  onAfterDeleteRejected,
}: AstroCardConfirmModalProps) {
  const { token } = theme.useToken();
  const [confirmAck, setConfirmAck] = useState(false);
  const [immediateAck, setImmediateAck] = useState(false);
  const [cardNameInput, setCardNameInput] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [reconciling, setReconciling] = useState(false);
  const [repreviewing, setRepreviewing] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [conflictCard, setConflictCard] = useState<WebAstroCard | null>(null);
  const [needsRepreview, setNeedsRepreview] = useState(false);
  const [unknownOpId, setUnknownOpId] = useState<string | null>(null);
  const [reconcileNote, setReconcileNote] = useState<string | null>(null);
  const [remainingCooldown, setRemainingCooldown] = useState(0);
  const [remainingTtl, setRemainingTtl] = useState<number | null>(null);
  const [customBufferInput, setCustomBufferInput] = useState<number | null>(null);

  // 绑定当前 preview 的单调锚点与幂等键：仅在 preview_token 变化时重置，防重复点击生成新幂等键
  const idempotencyKeyRef = useRef<string>("");
  const anchorPerfMsRef = useRef<number>(0);
  const activeSafeCloseBufferRef = useRef<number | null>(null);

  useEffect(() => {
    if (!open || !preview) {
      setConfirmAck(false);
      setImmediateAck(false);
      setCardNameInput("");
      setErrorMsg(null);
      setConflictCard(null);
      setNeedsRepreview(false);
      setUnknownOpId(null);
      setReconcileNote(null);
      setRemainingCooldown(0);
      setRemainingTtl(null);
      setCustomBufferInput(null);
      activeSafeCloseBufferRef.current = null;
      return;
    }
    idempotencyKeyRef.current = createIdempotencyKey("web");
    anchorPerfMsRef.current = performance.now();
    setConfirmAck(false);
    setImmediateAck(false);
    setCardNameInput("");
    setErrorMsg(null);
    setConflictCard(null);
    setNeedsRepreview(false);
    setUnknownOpId(null);
    setReconcileNote(null);

    if (preview.kind === "safe_close") {
      const buf = preview.safe_close_meta?.slippage_buffer_pct ?? safeClose?.slippage_buffer_pct ?? null;
      activeSafeCloseBufferRef.current = buf;
      setCustomBufferInput(buf);
    } else {
      activeSafeCloseBufferRef.current = null;
      setCustomBufferInput(null);
    }

    const cd = Math.max(0, preview.cooldown_seconds || 0);
    setRemainingCooldown(cd);

    let initialTtl: number | null = null;
    if (preview.kind === "safe_close" && preview.preview_token) {
      const metaTtl = preview.safe_close_meta?.ttl_seconds ?? 45;
      if (preview.token_expires_at_ms !== null && preview.token_expires_at_ms !== undefined) {
        const wallRemain = Math.ceil((preview.token_expires_at_ms - Date.now()) / 1000);
        initialTtl = Math.max(0, Math.min(metaTtl, wallRemain));
      } else {
        initialTtl = metaTtl;
      }
    }
    setRemainingTtl(initialTtl);

    if (cd <= 0 && (initialTtl === null || initialTtl <= 0)) return undefined;

    const timer = window.setInterval(() => {
      const elapsedS = (performance.now() - anchorPerfMsRef.current) / 1000;
      const leftCd = cd > 0 ? Math.max(0, Math.ceil(cd - elapsedS)) : 0;
      setRemainingCooldown(leftCd);
      let leftTtl: number | null = initialTtl;
      if (initialTtl !== null) {
        leftTtl = Math.max(0, Math.ceil(initialTtl - elapsedS));
        setRemainingTtl(leftTtl);
      }
      if (leftCd <= 0 && (leftTtl === null || leftTtl <= 0)) {
        window.clearInterval(timer);
      }
    }, 250);
    return () => window.clearInterval(timer);
  }, [
    open,
    preview?.preview_token,
    preview?.card_id,
    preview?.kind,
    preview?.token_expires_at_ms,
    preview?.safe_close_meta?.slippage_buffer_pct,
  ]);

  const diffColumns: ColumnsType<WebAstroDiffItem> = useMemo(
    () => [
      { title: "字段", dataIndex: "label", key: "label", width: 140 },
      {
        title: "当前值",
        dataIndex: "before",
        key: "before",
        render: (val: string, row) => (
          <span>
            {val}
            {row.unit && !val.endsWith(row.unit) && val !== "不自动" && val !== "未设置" ? ` ${row.unit}` : ""}
          </span>
        ),
      },
      {
        title: "目标值",
        dataIndex: "after",
        key: "after",
        render: (val: string, row) => (
          <Typography.Text
            strong
            style={{
              color: row.direction === "loosen" || row.direction === "delete" ? token.colorError : token.colorPrimary,
            }}
          >
            {val}
            {row.unit && !val.endsWith(row.unit) && !val.startsWith("不自动") ? ` ${row.unit}` : ""}
          </Typography.Text>
        ),
      },
      {
        title: "Astro 原始编码",
        key: "raw",
        render: (_, row) => (
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            {row.raw_before ?? "—"} → {row.raw_after ?? "—"}
          </Typography.Text>
        ),
      },
      {
        title: "倍数/方向",
        key: "dir",
        width: 110,
        render: (_, row) => (
          <Space size={4}>
            {row.ratio_multiplier !== null ? <Tag>{row.ratio_multiplier}x</Tag> : null}
            <Tag
              color={
                row.direction === "tighten"
                  ? "green"
                  : row.direction === "loosen" || row.direction === "delete"
                    ? "red"
                    : "default"
              }
            >
              {row.direction === "tighten"
                ? "收紧"
                : row.direction === "loosen"
                  ? "放宽/放大"
                  : row.direction === "delete"
                    ? "永久删除"
                    : row.direction === "enable"
                      ? "开启"
                      : row.direction === "disable"
                        ? "关闭"
                        : "调整"}
            </Tag>
          </Space>
        ),
      },
    ],
    [token.colorError, token.colorPrimary]
  );

  if (!preview) return null;

  const isDelete = preview.kind === "delete";
  const isSafeClose = preview.kind === "safe_close";
  const scMeta = isSafeClose ? preview.safe_close_meta ?? null : null;
  const deleteBlocked = isDelete && (Boolean(preview.allow_delete_card_blocked) || !preview.preview_token);
  const safeCloseBlocked = isSafeClose && (Boolean(preview.allow_safe_close_blocked) || !preview.preview_token);
  const isBlocked = Boolean(preview.allow_enable_live_blocked || deleteBlocked || safeCloseBlocked);
  const ttlExpired = isSafeClose && !isBlocked && remainingTtl !== null && remainingTtl <= 0;
  const riskMeta = riskLevelMeta(preview.risk_level);
  const nameMatches = !preview.requires_card_name || cardNameInput.trim() === preview.card_name.trim();
  const ackMatches = !preview.requires_ack || confirmAck;
  const immMatches = !preview.requires_immediate_exec_ack || immediateAck;
  const canSubmit =
    preview.changed &&
    !isBlocked &&
    !ttlExpired &&
    !conflictCard &&
    !needsRepreview &&
    !unknownOpId &&
    remainingCooldown <= 0 &&
    nameMatches &&
    ackMatches &&
    immMatches &&
    !submitting &&
    !repreviewing;

  const handleCommit = async () => {
    if (!canSubmit) return;
    setSubmitting(true);
    setErrorMsg(null);
    try {
      const scPayload: WebAstroCardSafeCloseInput | undefined = isSafeClose
        ? activeSafeCloseBufferRef.current !== null
          ? { slippage_buffer_pct: activeSafeCloseBufferRef.current }
          : safeClose
        : undefined;
      const res = await commitWebAstroCard(preview.card_id, {
        kind: preview.kind,
        idempotency_key: idempotencyKeyRef.current,
        preview_token: preview.preview_token,
        toggle: preview.kind === "control" ? toggle : undefined,
        changes: preview.kind === "params" ? changes : undefined,
        safe_close: scPayload,
        confirm_card_name: preview.requires_card_name ? cardNameInput.trim() : undefined,
        confirm_ack: preview.requires_ack ? confirmAck : false,
        immediate_exec_ack: preview.requires_immediate_exec_ack ? immediateAck : false,
      });
      if (res.card) {
        onCardSynced?.(res.card);
      }
      onSuccess(res);
    } catch (err: unknown) {
      if (err instanceof AstroCardApiError) {
        setErrorMsg(err.message);
        if (err.conflictCard) {
          setConflictCard(err.conflictCard);
          onCardSynced?.(err.conflictCard);
        }
        if (err.code === "WRITE_OUTCOME_UNKNOWN" && err.opId) {
          setUnknownOpId(err.opId);
          onUnknownOp?.(preview.card_id, err.opId);
        } else if (err.status === 409) {
          setNeedsRepreview(true);
        }
        if (isDelete && err.status === 502) {
          onAfterDeleteRejected?.();
        }
      } else {
        setErrorMsg(err instanceof Error ? err.message : "提交失败");
      }
    } finally {
      setSubmitting(false);
    }
  };

  const handleRepreview = async (overrideBufferPct?: number) => {
    setRepreviewing(true);
    setErrorMsg(null);
    try {
      const nextBuf =
        overrideBufferPct !== undefined ? overrideBufferPct : activeSafeCloseBufferRef.current ?? undefined;
      const next = await previewWebAstroCard(preview.card_id, {
        kind: preview.kind,
        toggle: preview.kind === "control" ? toggle : undefined,
        changes: preview.kind === "params" ? changes : undefined,
        safe_close:
          preview.kind === "safe_close"
            ? nextBuf !== undefined
              ? { slippage_buffer_pct: nextBuf }
              : safeClose
            : undefined,
      });
      setConflictCard(null);
      setNeedsRepreview(false);
      setUnknownOpId(null);
      onCardSynced?.(next.card);
      onPreviewReplaced?.(next);
    } catch (err: unknown) {
      if (err instanceof AstroCardApiError && err.conflictCard) {
        setConflictCard(err.conflictCard);
        onCardSynced?.(err.conflictCard);
      }
      setErrorMsg(err instanceof Error ? err.message : "重新预览失败");
    } finally {
      setRepreviewing(false);
    }
  };

  const handleReconcile = async () => {
    if (!unknownOpId) return;
    setReconciling(true);
    setErrorMsg(null);
    try {
      const rec = await reconcileWebAstroOp(unknownOpId);
      setReconcileNote(`对账结果：${rec.status} — ${rec.message}`);
      if (rec.deleted) {
        onDeleted?.(rec.card_id);
      } else if (rec.card) {
        onCardSynced?.(rec.card);
      }
      setUnknownOpId(null);
    } catch (err: unknown) {
      if (err instanceof AstroCardApiError && err.code === "RECONCILE_INCONCLUSIVE") {
        setErrorMsg("远端返回异常空列表，暂无法确认删卡结果（op 保持未决），请稍后重试对账");
      } else {
        setErrorMsg(err instanceof Error ? err.message : "只读对账失败");
      }
    } finally {
      setReconciling(false);
    }
  };

  return (
    <Modal
      open={open}
      onCancel={onCancel}
      width={720}
      destroyOnClose
      title={
        <Space size={8} wrap>
          <span>
            {isDelete
              ? `永久删除卡片 · ${preview.card_name}`
              : isSafeClose
                ? `一键安全平仓 · ${preview.card_name}`
                : `变更确认 · ${preview.card_name}`}
          </span>
          {isDelete ? (
            <Tag color="red">L3 不可逆</Tag>
          ) : (
            <Tag color={riskMeta.color}>{riskMeta.label}</Tag>
          )}
          {isSafeClose ? <Tag color="blue">仅清仓原子提交</Tag> : null}
          {preview.card.holding ? <Tag color="orange">当前有持仓</Tag> : null}
          {isSafeClose && remainingTtl !== null && !isBlocked ? (
            <Tag
              data-testid="safe-close-ttl-countdown"
              color={remainingTtl <= 0 ? "error" : remainingTtl <= 15 ? "warning" : "processing"}
              style={{ margin: 0, fontWeight: 600 }}
            >
              {remainingTtl > 0 ? `凭证有效 ${remainingTtl}s` : "凭证已过期 (0s)"}
            </Tag>
          ) : null}
        </Space>
      }
      footer={
        <Space>
          <Button onClick={onCancel} disabled={submitting}>
            取消
          </Button>
          {unknownOpId ? (
            <Button type="primary" danger loading={reconciling} onClick={() => void handleReconcile()}>
              立即只读同步对账
            </Button>
          ) : conflictCard || needsRepreview || ttlExpired ? (
            <Button
              type="primary"
              data-testid="safe-close-repreview-btn"
              loading={repreviewing}
              onClick={() => void handleRepreview()}
            >
              {ttlExpired ? "重新预览最新盘口" : "基于最新远端重新预览"}
            </Button>
          ) : (
            <Button
              type="primary"
              danger={preview.risk_level === "L3" || isSafeClose}
              data-testid="astro-confirm-submit-btn"
              loading={submitting}
              disabled={!canSubmit}
              onClick={() => void handleCommit()}
            >
              {remainingCooldown > 0
                ? `等待冷却 (${remainingCooldown}s)`
                : isDelete
                  ? "永久删除卡片"
                  : isSafeClose
                    ? "确认启动安全平仓"
                    : preview.risk_level === "L3"
                      ? "确认写入实盘"
                      : "确认提交"}
            </Button>
          )}
        </Space>
      }
    >
      <Space direction="vertical" size={12} style={{ width: "100%" }}>
        {isSafeClose ? (
          <Alert
            type="warning"
            showIcon
            data-testid="safe-close-top-banner"
            message="仅清仓模式·5 项单次原子提交·已双重锁禁开"
            description="单次 update_pair 原子写入 disableOpen=true、openPosition=Infinity、disableClose=false、status=true 与相对实时盘口的清仓保护带，绝不新开仓、绝不拆分、绝不自动重试。"
          />
        ) : null}

        {safeCloseBlocked ? (
          <Alert
            type="error"
            showIcon
            message="当前服务端策略阻断安全平仓提交"
            description={
              preview.risk_reasons.find((r) => r.includes("WEB_ASTRO_ALLOW_SAFE_CLOSE") || r.includes("只读")) ||
              "当前处于只读/演练模式或未开启 WEB_ASTRO_ALLOW_SAFE_CLOSE，仅展示预览，禁止提交写入。"
            }
          />
        ) : null}

        {ttlExpired ? (
          <Alert
            type="error"
            showIcon
            data-testid="safe-close-ttl-expired-alert"
            message="安全平仓预览凭证已过期（超过 45 秒 TTL）"
            description="盘口与持仓可能已变化，已自动锁定提交按钮，请点击下方「重新预览最新盘口」获取最新保护带。"
          />
        ) : null}

        {isSafeClose && scMeta ? (
          <div
            data-testid="safe-close-slippage-panel"
            style={{
              padding: "10px 12px",
              borderRadius: token.borderRadius,
              border: `1px solid ${token.colorBorderSecondary}`,
              background: token.colorFillQuaternary,
            }}
          >
            <Space direction="vertical" size={8} style={{ width: "100%" }}>
              <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8, flexWrap: "wrap" }}>
                <Typography.Text strong style={{ fontSize: 12.5 }}>
                  滑点保护带 Δ（相对实时清仓价差 {scMeta.close_spread_now.toFixed(2)}% → 目标 {scMeta.target_close_pct.toFixed(2)}%
                  {scMeta.ratio_mode && scMeta.raw_close_target ? ` / 原始 ${scMeta.raw_close_target}` : ""}）
                </Typography.Text>
                <Typography.Text type="secondary" style={{ fontSize: 11.5 }}>
                  上限 {scMeta.max_buffer_pct.toFixed(1)}%（&gt;1.5% 自动升 L3）
                </Typography.Text>
              </div>
              <Space size={6} wrap data-testid="safe-close-slippage-selector">
                {[
                  { label: `默认 (${scMeta.recommended_buffer_pct.toFixed(2)}%)`, value: scMeta.recommended_buffer_pct },
                  ...[0.2, 0.5, 1.0]
                    .filter((v) => v <= scMeta.max_buffer_pct + 1e-9 && Math.abs(v - scMeta.recommended_buffer_pct) > 1e-4)
                    .map((v) => ({ label: `${v.toFixed(1)}%`, value: v })),
                ].map((opt) => {
                  const selected = Math.abs(scMeta.slippage_buffer_pct - opt.value) < 1e-4;
                  return (
                    <Button
                      key={opt.label}
                      size="small"
                      type={selected ? "primary" : "default"}
                      loading={repreviewing}
                      disabled={submitting || repreviewing}
                      onClick={() => void handleRepreview(opt.value)}
                    >
                      {opt.label}
                    </Button>
                  );
                })}
                <Space.Compact size="small">
                  <InputNumber
                    aria-label="自定义滑点保护带"
                    size="small"
                    min={0.05}
                    max={scMeta.max_buffer_pct}
                    step={0.05}
                    precision={2}
                    value={customBufferInput}
                    style={{ width: 92 }}
                    addonAfter="%"
                    disabled={submitting || repreviewing}
                    onChange={(v) => setCustomBufferInput(typeof v === "number" ? v : null)}
                    onPressEnter={() => {
                      if (customBufferInput !== null) void handleRepreview(customBufferInput);
                    }}
                  />
                  <Button
                    size="small"
                    loading={repreviewing}
                    disabled={
                      submitting ||
                      repreviewing ||
                      customBufferInput === null ||
                      Math.abs(customBufferInput - scMeta.slippage_buffer_pct) < 1e-4
                    }
                    onClick={() => {
                      if (customBufferInput !== null) void handleRepreview(customBufferInput);
                    }}
                  >
                    应用
                  </Button>
                </Space.Compact>
              </Space>

              <div
                data-testid="safe-close-cost-compare"
                style={{
                  display: "grid",
                  gridTemplateColumns: "repeat(2, minmax(0, 1fr))",
                  gap: 8,
                }}
              >
                <div
                  style={{
                    padding: "8px 10px",
                    borderRadius: token.borderRadius,
                    border: `1px solid ${token.colorWarningBorder}`,
                    background: token.colorWarningBg,
                  }}
                >
                  <Typography.Text type="secondary" style={{ fontSize: 11.5, display: "block" }}>
                    最坏额外滑点成本（名义 {scMeta.notional_usdt.toFixed(0)} U × {scMeta.slippage_buffer_pct.toFixed(2)}%）
                  </Typography.Text>
                  <Typography.Text strong style={{ fontSize: 15, color: token.colorWarningText }}>
                    {scMeta.worst_extra_slippage_usdt !== null
                      ? `≤ ${scMeta.worst_extra_slippage_usdt.toFixed(2)} U`
                      : "—"}
                  </Typography.Text>
                </div>
                <div
                  style={{
                    padding: "8px 10px",
                    borderRadius: token.borderRadius,
                    border: `1px solid ${scMeta.bleed_24h_usdt !== null && scMeta.bleed_24h_usdt < 0 ? token.colorErrorBorder : token.colorBorderSecondary}`,
                    background: scMeta.bleed_24h_usdt !== null && scMeta.bleed_24h_usdt < 0 ? token.colorErrorBg : token.colorBgContainer,
                  }}
                >
                  <Typography.Text type="secondary" style={{ fontSize: 11.5, display: "block" }}>
                    24h 资费流血估算（不平仓继续扛）
                  </Typography.Text>
                  <Typography.Text
                    strong
                    style={{
                      fontSize: 15,
                      color:
                        scMeta.bleed_24h_usdt !== null && scMeta.bleed_24h_usdt < 0
                          ? token.colorErrorText
                          : token.colorText,
                    }}
                  >
                    {scMeta.bleed_24h_usdt !== null
                      ? `${scMeta.bleed_24h_usdt >= 0 ? "+" : ""}${scMeta.bleed_24h_usdt.toFixed(2)} U / 天`
                      : "暂无流血数据"}
                  </Typography.Text>
                </div>
              </div>
            </Space>
          </div>
        ) : null}

        {isDelete ? (
          <Alert
            type="error"
            showIcon
            message="高危不可逆警告：永久删除 Astro 卡片"
            description={
              preview.summary_bullets.length > 0 ? (
                <ul style={{ margin: "4px 0 0 16px", padding: 0 }}>
                  {preview.summary_bullets.map((b, idx) => (
                    <li key={idx}>{b}</li>
                  ))}
                </ul>
              ) : (
                "删除后卡片将立即从 Astro 永久移除且无法自动恢复；提交前服务端将在锁内无缓存复核暂停态与双腿严格空仓。"
              )
            }
          />
        ) : preview.summary_bullets.length > 0 ? (
          <Alert
            type={preview.risk_level === "L3" ? "error" : preview.risk_level === "L2" ? "warning" : "info"}
            showIcon
            message="本操作影响摘要"
            description={
              <ul style={{ margin: "4px 0 0 16px", padding: 0 }}>
                {preview.summary_bullets.map((b, idx) => (
                  <li key={idx}>{b}</li>
                ))}
              </ul>
            }
          />
        ) : null}

        {preview.allow_enable_live_blocked ? (
          <Alert
            type="error"
            showIcon
            message="服务端未放行网页端开启实盘"
            description="当前 WEB_ASTRO_ALLOW_ENABLE_LIVE=false，仅允许看卡、调参与刹车（禁开/停用）。"
          />
        ) : null}

        {deleteBlocked ? (
          <Alert
            type="error"
            showIcon
            message="当前服务端策略阻断删卡提交"
            description={
              preview.risk_reasons.find((r) => r.includes("WEB_ASTRO_ALLOW_DELETE_CARD") || r.includes("只读")) ||
              "服务端未开启 WEB_ASTRO_ALLOW_DELETE_CARD 开关或当前处于只读模式，仅展示安全预览，禁止提交删除。"
            }
          />
        ) : null}

        {preview.immediate_exec_warning ? (
          <Alert
            type="error"
            showIcon
            message="⚡ 立即成交预警"
            description={preview.immediate_exec_warning}
          />
        ) : null}

        {preview.warnings.map((w, idx) => (
          <Alert key={idx} type="warning" showIcon message={w} />
        ))}

        <Table
          size="small"
          pagination={false}
          rowKey={(r) => r.field}
          columns={diffColumns}
          dataSource={preview.diff}
        />

        {preview.risk_reasons.length > 0 ? (
          <div
            style={{
              padding: "10px 12px",
              borderRadius: token.borderRadius,
              border: `1px solid ${preview.risk_level === "L3" ? token.colorErrorBorder : token.colorWarningBorder}`,
              background: preview.risk_level === "L3" ? token.colorErrorBg : token.colorWarningBg,
            }}
          >
            <Typography.Text strong style={{ display: "block", marginBottom: 4 }}>
              风控触发原因（服务端权威评估）
            </Typography.Text>
            <ul style={{ margin: "0 0 0 18px", padding: 0, fontSize: 12 }}>
              {preview.risk_reasons.map((r, i) => (
                <li key={i}>{r}</li>
              ))}
            </ul>
          </div>
        ) : null}

        {preview.requires_ack && !isBlocked ? (
          <Checkbox checked={confirmAck} onChange={(e) => setConfirmAck(e.target.checked)}>
            {isDelete
              ? "我已确认该卡片已暂停且双腿持仓为 0，知晓永久删除不可逆"
              : isSafeClose
                ? "我已核对 5 项原子提交载荷、滑点保护带与最坏额外滑点成本，确认启动仅清仓模式"
                : "我已知晓该卡片当前处于运行可开仓态，并核对过上述参数差异"}
          </Checkbox>
        ) : null}

        {preview.requires_immediate_exec_ack ? (
          <Checkbox checked={immediateAck} onChange={(e) => setImmediateAck(e.target.checked)}>
            <Typography.Text type="danger" strong>
              我已知晓当前实开价差已满足目标条件，提交后 Astro 可能立即下实盘单
            </Typography.Text>
          </Checkbox>
        ) : null}

        {preview.requires_card_name && !isBlocked ? (
          <div>
            <Typography.Text strong style={{ display: "block", marginBottom: 4 }}>
              {isDelete
                ? `L3 删除确认：请手动输入卡片名称「${preview.card_name}」（禁止粘贴/拖放）`
                : isSafeClose
                  ? `L3 安全平仓强确认：请手动输入卡片名称「${preview.card_name}」（禁止粘贴/拖放）`
                  : `L3 高危确认：请手动输入卡片名称「${preview.card_name}」（禁止粘贴）`}
            </Typography.Text>
            <Input
              aria-label="L3确认卡片名称"
              autoComplete="off"
              placeholder={`请输入 ${preview.card_name}`}
              value={cardNameInput}
              onPaste={(e) => e.preventDefault()}
              onDrop={(e) => e.preventDefault()}
              onDragOver={(e) => e.preventDefault()}
              onChange={(e) => setCardNameInput(e.target.value)}
            />
          </div>
        ) : null}

        {conflictCard ? (
          <Alert
            type="warning"
            showIcon
            message="远端状态已变化（409 乐观锁保护）"
            description={`远端当前状态：${conflictCard.state}｜持仓：${conflictCard.holding ? `${conflictCard.notional_usdt} U` : "空仓"}｜总上限：${conflictCard.max_trade_usdt ?? "—"} U｜开仓：${conflictCard.open_auto ? `${conflictCard.open_condition_pct}%` : "不自动"}｜清仓：${conflictCard.close_auto ? `${conflictCard.close_condition_pct}%` : "不自动"}`}
          />
        ) : null}

        {reconcileNote ? <Alert type="info" showIcon message={reconcileNote} /> : null}

        {errorMsg ? <Alert type="error" showIcon message={errorMsg} /> : null}
      </Space>
    </Modal>
  );
}
