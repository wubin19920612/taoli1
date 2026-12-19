import { Alert, Button, Checkbox, Input, Modal, Space, Table, Tag, Typography, theme } from "antd";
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
  type WebAstroCardToggleInput,
  type WebAstroDiffItem,
} from "../../api/astroCards";
import { riskLevelMeta } from "./AstroCardFormatters";

interface AstroCardConfirmModalProps {
  open: boolean;
  preview: WebAstroCardPreviewResponse | null;
  toggle?: WebAstroCardToggleInput;
  changes?: WebAstroCardParamChangesInput;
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
  const [unknownOpId, setUnknownOpId] = useState<string | null>(null);
  const [reconcileNote, setReconcileNote] = useState<string | null>(null);
  const [remainingCooldown, setRemainingCooldown] = useState(0);

  // 绑定当前 preview 的单调锚点与幂等键：仅在 preview_token 变化时重置，防重复点击生成新幂等键
  const idempotencyKeyRef = useRef<string>("");
  const anchorPerfMsRef = useRef<number>(0);

  useEffect(() => {
    if (!open || !preview) {
      setConfirmAck(false);
      setImmediateAck(false);
      setCardNameInput("");
      setErrorMsg(null);
      setConflictCard(null);
      setUnknownOpId(null);
      setReconcileNote(null);
      setRemainingCooldown(0);
      return;
    }
    idempotencyKeyRef.current = createIdempotencyKey("web");
    anchorPerfMsRef.current = performance.now();
    setConfirmAck(false);
    setImmediateAck(false);
    setCardNameInput("");
    setErrorMsg(null);
    setConflictCard(null);
    setUnknownOpId(null);
    setReconcileNote(null);

    const cd = Math.max(0, preview.cooldown_seconds || 0);
    setRemainingCooldown(cd);
    if (cd <= 0) return undefined;

    const timer = window.setInterval(() => {
      const elapsedS = (performance.now() - anchorPerfMsRef.current) / 1000;
      const left = Math.max(0, Math.ceil(cd - elapsedS));
      setRemainingCooldown(left);
      if (left <= 0) {
        window.clearInterval(timer);
      }
    }, 250);
    return () => window.clearInterval(timer);
  }, [open, preview?.preview_token, preview?.card_id, preview?.kind]);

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
            {row.unit && !val.endsWith(row.unit) && val !== "不自动" ? ` ${row.unit}` : ""}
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
  const deleteBlocked = isDelete && (Boolean(preview.allow_delete_card_blocked) || !preview.preview_token);
  const isBlocked = Boolean(preview.allow_enable_live_blocked || deleteBlocked);
  const riskMeta = riskLevelMeta(preview.risk_level);
  const nameMatches = !preview.requires_card_name || cardNameInput.trim() === preview.card_name.trim();
  const ackMatches = !preview.requires_ack || confirmAck;
  const immMatches = !preview.requires_immediate_exec_ack || immediateAck;
  const canSubmit =
    preview.changed &&
    !isBlocked &&
    !conflictCard &&
    !unknownOpId &&
    remainingCooldown <= 0 &&
    nameMatches &&
    ackMatches &&
    immMatches &&
    !submitting;

  const handleCommit = async () => {
    if (!canSubmit) return;
    setSubmitting(true);
    setErrorMsg(null);
    try {
      const res = await commitWebAstroCard(preview.card_id, {
        kind: preview.kind,
        idempotency_key: idempotencyKeyRef.current,
        preview_token: preview.preview_token,
        toggle: preview.kind === "control" ? toggle : undefined,
        changes: preview.kind === "params" ? changes : undefined,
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

  const handleRepreview = async () => {
    setRepreviewing(true);
    setErrorMsg(null);
    try {
      const next = await previewWebAstroCard(preview.card_id, {
        kind: preview.kind,
        toggle: preview.kind === "control" ? toggle : undefined,
        changes: preview.kind === "params" ? changes : undefined,
      });
      setConflictCard(null);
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
          <span>{isDelete ? `永久删除卡片 · ${preview.card_name}` : `变更确认 · ${preview.card_name}`}</span>
          {isDelete ? (
            <Tag color="red">L3 不可逆</Tag>
          ) : (
            <Tag color={riskMeta.color}>{riskMeta.label}</Tag>
          )}
          {preview.card.holding ? <Tag color="orange">当前有持仓</Tag> : null}
        </Space>
      }
      footer={
        <Space>
          <Button onClick={onCancel} disabled={submitting}>
            取消
          </Button>
          {conflictCard ? (
            <Button type="primary" loading={repreviewing} onClick={() => void handleRepreview()}>
              基于最新远端重新预览
            </Button>
          ) : unknownOpId ? (
            <Button type="primary" danger loading={reconciling} onClick={() => void handleReconcile()}>
              立即只读同步对账
            </Button>
          ) : (
            <Button
              type="primary"
              danger={preview.risk_level === "L3"}
              loading={submitting}
              disabled={!canSubmit}
              onClick={() => void handleCommit()}
            >
              {remainingCooldown > 0
                ? `等待冷却 (${remainingCooldown}s)`
                : isDelete
                  ? "永久删除卡片"
                  : preview.risk_level === "L3"
                    ? "确认写入实盘"
                    : "确认提交"}
            </Button>
          )}
        </Space>
      }
    >
      <Space direction="vertical" size={12} style={{ width: "100%" }}>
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
