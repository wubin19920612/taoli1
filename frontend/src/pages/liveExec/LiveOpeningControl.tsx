import { Alert, Button, Modal, Space, Tag, Typography } from "antd";
import { useRef, useState } from "react";
import { LiveAdminConflictError, writeLiveExecAdmin, type LiveSummary } from "../../api/liveExec";
import { resolveAlertReasonLabel, type LiveExecDisplayCatalog } from "./liveExecDisplay";

type Pending = { scope: "global" | "auto"; paused: boolean; mode: LiveSummary["mode"] };
type Notice = { type: "success" | "warning"; message: string };

function openingPaused(data: LiveSummary | null): boolean | null {
  const value = data?.opening_paused === undefined ? data?.stop_file : data.opening_paused;
  return typeof value === "boolean" ? value : null;
}

function autoOpeningPaused(data: LiveSummary | null): boolean | null {
  return typeof data?.auto_opening_paused === "boolean" ? data.auto_opening_paused : null;
}

export function LiveOpeningControl({ data, hasAdminSession, refreshSummary, writesBlocked = false, catalog }: {
  writesBlocked?: boolean; data: LiveSummary | null;
  hasAdminSession: boolean;
  refreshSummary: () => Promise<LiveSummary | null>;
  catalog?: LiveExecDisplayCatalog;
}) {
  const paused = openingPaused(data);
  const autoPaused = autoOpeningPaused(data);
  const mode = data?.mode ?? null;
  const [pending, setPending] = useState<Pending | null>(null);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<Notice | null>(null);
  const [modalError, setModalError] = useState<string | null>(null);
  const writing = useRef(false);
  const disabled = writesBlocked || !hasAdminSession || paused === null || (paused && mode !== "live" && mode !== "shadow");
  const disabledRef = useRef(disabled);
  disabledRef.current = disabled;
  const actionLabel = paused ? "恢复开仓" : "暂停开仓";
  const autoActionLabel = autoPaused ? "恢复自动开仓" : "仅暂停自动开仓";
  const pendingLabel = pending?.scope === "auto"
    ? (pending.paused ? "恢复自动开仓" : "仅暂停自动开仓")
    : (pending?.paused ? "恢复开仓" : "暂停开仓");

  const conflict = async () => {
    setPending(null); setModalError(null);
    const refreshed = await refreshSummary();
    setNotice({ type: "warning", message: refreshed ? "状态已变化，已刷新" : "状态已变化，刷新失败，请稍后核实" });
  };
  const submit = async () => {
    if (!pending || disabled || writing.current) return;
    writing.current = true; setBusy(true); setModalError(null); setNotice(null);
    try {
      // Read the server again: polling may not yet reflect a mode/state change.
      // Compare the response itself instead of the render's cached summary.
      const latest = await refreshSummary();
      if (!latest) throw new Error("无法获取最新开仓状态，请刷新后重新确认");
      const latestPaused = pending.scope === "auto" ? autoOpeningPaused(latest) : openingPaused(latest);
      if (pending.paused !== latestPaused || pending.mode !== (latest.mode ?? null)) {
        setPending(null);
        setNotice({ type: "warning", message: "状态已变化，请重新确认" });
        return;
      }
      if (disabledRef.current) {
        setModalError("数据或会话状态已变化，写操作已禁用，请刷新后重新确认");
        return;
      }
      const action = pending.scope === "auto"
        ? (pending.paused ? "auto-resume" : "auto-pause")
        : (pending.paused ? "resume" : "pause");
      await writeLiveExecAdmin({ resource: "opening", action, expected_paused: pending.paused });
      setPending(null);
      const refreshed = await refreshSummary();
      setNotice({ type: refreshed ? "success" : "warning",
        message: refreshed ? "操作成功，已刷新开仓状态" : "操作成功，汇总刷新失败，请稍后核实" });
    } catch (failure) {
      if (failure instanceof LiveAdminConflictError) await conflict();
      else setModalError(failure instanceof Error ? failure.message : "操作失败，请刷新核实操作结果");
    } finally {
      writing.current = false; setBusy(false);
    }
  };

  return <Space direction="vertical" style={{ width: "100%" }}>
    <Space wrap>
      <Tag color={paused === true ? "orange" : paused === false ? "green" : undefined}>
        {paused === true ? "开仓：已暂停" : paused === false ? "开仓：运行中" : "开仓：状态未知"}
      </Tag>
      <Tag color={mode === "live" ? "volcano" : "blue"}>
        {mode === "live" ? "实盘模式" : mode === "shadow" ? "影子模式" : "模式未知"}
      </Tag>
      <Button aria-label={actionLabel} disabled={disabled || busy} loading={busy} onClick={() => {
        if (disabled || writing.current || paused === null) return;
        setModalError(null); setNotice(null); setPending({ scope: "global", paused, mode });
      }}>{actionLabel}</Button>
      {autoPaused !== null && (
        <>
          <Tag color={autoPaused ? "gold" : "cyan"}>
            {autoPaused
              ? (paused !== true && data?.manual_open_enabled !== false ? "自动策略：已暂停（手动可开）" : "自动策略：已暂停")
              : "自动策略：运行中"}
          </Tag>
          <Button aria-label={autoActionLabel} disabled={disabled || busy} loading={busy} onClick={() => {
            if (disabled || writing.current) return;
            setModalError(null); setNotice(null); setPending({ scope: "auto", paused: autoPaused, mode });
          }}>{autoActionLabel}</Button>
        </>
      )}
      {!hasAdminSession && <Typography.Text type="secondary">管理员会话未验证，开仓操作不可用</Typography.Text>}
      {paused && mode !== "live" && mode !== "shadow" && <Typography.Text type="secondary">执行模式未知，暂不可恢复开仓</Typography.Text>}
    </Space>
    {data?.opening_paused_reason && <Typography.Text type="secondary">开仓限制：{resolveAlertReasonLabel(data.opening_paused_reason, catalog)}</Typography.Text>}
    <Typography.Text type="secondary">仅控制新开仓，已有持仓继续管理和平仓。</Typography.Text>
    {notice && <Alert type={notice.type} showIcon message={notice.message} />}
    <Modal open={pending !== null} title={`确认${pendingLabel}`} okText={`确认${pendingLabel}`} cancelText="取消"
      confirmLoading={busy} okButtonProps={{ disabled: disabled || busy, "aria-label": `确认${pendingLabel}` }}
      cancelButtonProps={{ disabled: busy }}
      closable={!busy} maskClosable={!busy} keyboard={!busy} onOk={() => void submit()}
      onCancel={() => { if (!writing.current) { setPending(null); setModalError(null); } }}>
      <Typography.Paragraph>
        {pending?.scope === "auto"
          ? (pending.paused ? "确认恢复自动策略开仓？" : "确认仅暂停自动策略开仓？暂停期间手动开仓仍可使用，已有持仓继续管理和平仓。")
          : `${pending?.paused ? "确认恢复新开仓？" : "确认全局暂停新开仓（自动与手动开仓均停止）？"}已有持仓继续管理和平仓。`}
      </Typography.Paragraph>
      {pending?.paused && pending.mode === "live" && <Alert type="warning" showIcon message="恢复后程序会用真实资金自动开仓" />}
      {modalError && <Alert type="error" showIcon message={modalError} />}
    </Modal>
  </Space>;
}
