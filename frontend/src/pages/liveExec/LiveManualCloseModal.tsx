import { Alert, Checkbox, Input, Modal, Space, Tag, Typography } from "antd";
import { useEffect, useRef, useState } from "react";
import {
  closeLiveExecPosition,
  isValidManualCloseReason,
  type LiveManualCloseResponse,
  type LivePosition,
  type LiveSummary,
} from "../../api/liveExec";

export interface ManualCloseTarget {
  position: LivePosition;
  preferDustApi: boolean;
}

function hasCrossExLeg(position: LivePosition): boolean {
  return Boolean(position.legs?.some(leg => leg.route === "crossex"));
}

function positionFingerprint(position: LivePosition): string {
  const legs = (position.legs ?? []).map(leg => ({
    exchange: leg.exchange ?? null,
    route: leg.route ?? null,
    side: leg.side ?? null,
    qty: leg.qty ?? null,
    raw_symbol: leg.raw_symbol ?? null,
    quantity_multiplier: leg.quantity_multiplier ?? null,
    native_qty: leg.native_qty ?? null,
  }));
  return JSON.stringify({ id: position.id, symbol: position.symbol ?? null, status: position.status ?? null, legs });
}

const fmtPrice = (value: number | null | undefined) =>
  value == null || !Number.isFinite(value) ? "—" : value.toLocaleString("zh-CN", { maximumSignificantDigits: 8 });

const fmtUsd = (value: number | null | undefined) =>
  value == null || !Number.isFinite(value) ? "—" : `$${value.toFixed(2)}`;

export function LiveManualCloseModal({
  target,
  disabled,
  preflightClose,
  onRefreshTarget,
  onCancel,
  onAccepted,
  onConflictRefresh,
}: {
  target: ManualCloseTarget | null;
  disabled: boolean;
  preflightClose: () => Promise<{ summary: LiveSummary | null; positions: LivePosition[] | null }>;
  onRefreshTarget: (nextPosition: LivePosition | null) => void;
  onCancel: () => void;
  onAccepted: (response: LiveManualCloseResponse, position: LivePosition) => void;
  onConflictRefresh: () => void;
}) {
  const [reason, setReason] = useState("");
  const [allowDustApi, setAllowDustApi] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const writing = useRef(false);
  const mounted = useRef(true);
  const disabledRef = useRef(disabled);
  disabledRef.current = disabled;

  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);

  const targetId = target?.position.id ?? null;
  const targetPreferDust = target?.preferDustApi ?? false;
  useEffect(() => {
    if (!targetId) {
      setError(null);
      return;
    }
    const canDust = target ? hasCrossExLeg(target.position) : false;
    const useDust = canDust && targetPreferDust;
    setAllowDustApi(useDust);
    setReason(useDust ? "前端整对手动平仓（含 CrossEx 残仓授权）" : "前端手动平仓");
    setError(null);
  }, [targetId, targetPreferDust]);

  const position = target?.position ?? null;
  const canUseCrossExDustApi = position ? hasCrossExLeg(position) : false;
  const codePointCount = Array.from(reason).length;
  const reasonInvalid = !isValidManualCloseReason(reason);

  const submit = async () => {
    if (!position || busy || writing.current) return;
    if (disabledRef.current) {
      setError("数据或管理员会话状态已变化，写操作已禁用，请刷新后重新确认");
      return;
    }
    if (reasonInvalid) {
      setError("平仓原因须为 1 至 200 个可见字符且不含控制字符");
      return;
    }
    writing.current = true;
    setBusy(true);
    setError(null);
    try {
      // 提交前实时复核最新持仓与风控门禁，防止弹窗停留期间腿数量/状态漂移或进入熔断。
      const snapshotFp = positionFingerprint(position);
      const latest = await preflightClose();
      if (!mounted.current) return;
      if (!latest.summary || !latest.positions) {
        setError("无法获取最新持仓与服务状态，请刷新后重新确认");
        return;
      }
      if (disabledRef.current || latest.summary.halted === true || latest.summary.mode !== "live") {
        setError("数据、模式或管理员会话状态已变化，写操作已禁用，请刷新后重新确认");
        return;
      }
      const freshPosition = latest.positions.find(row => row.id === position.id) ?? null;
      if (!freshPosition) {
        onRefreshTarget(null);
        setError("该持仓对已不在活跃持仓列表中，无需重复平仓");
        return;
      }
      if (positionFingerprint(freshPosition) !== snapshotFp) {
        onRefreshTarget(freshPosition);
        setError("持仓腿数量、合约或状态已更新，已刷新弹窗信息，请重新核对后再确认");
        return;
      }

      const res = await closeLiveExecPosition({
        pair_id: position.id,
        reason: reason.trim(),
        allow_close_position_api: canUseCrossExDustApi && allowDustApi,
      });
      if (!mounted.current) return;
      onAccepted(res, position);
    } catch (failure) {
      if (!mounted.current) return;
      const msg = failure instanceof Error ? failure.message : "手动平仓请求失败，请刷新核实持仓状态";
      setError(msg);
      if (msg.includes("已平仓") || msg.includes("不再活跃") || msg.includes("未找到该持仓对")) {
        onConflictRefresh();
      }
    } finally {
      writing.current = false;
      if (mounted.current) setBusy(false);
    }
  };

  return (
    <Modal
      open={position !== null}
      title={
        <Space size={8} align="center">
          <span>{allowDustApi ? "整对手动平仓（含 CrossEx 残仓授权）" : "整对手动平仓确认"}</span>
          {position?.symbol && <Tag color={allowDustApi ? "volcano" : "blue"}>{position.symbol}</Tag>}
        </Space>
      }
      okText={allowDustApi ? "确认整对平仓（含残仓授权）" : "确认手动平仓"}
      cancelText="取消"
      okButtonProps={{
        danger: allowDustApi,
        disabled: disabled || busy || reasonInvalid,
        "aria-label": allowDustApi ? "确认整对平仓（含残仓授权）" : "确认手动平仓",
      }}
      cancelButtonProps={{ disabled: busy }}
      confirmLoading={busy}
      closable={!busy}
      maskClosable={!busy}
      keyboard={!busy}
      onOk={() => void submit()}
      onCancel={() => { if (!writing.current) onCancel(); }}
      width={580}
      className="live-close-modal"
    >
      {position && (
        <Space direction="vertical" size={12} style={{ width: "100%" }}>
          <div className="live-close-summary">
            <div className="live-close-summary-meta">
              <Typography.Text type="secondary">持仓对 ID（整对双腿均将平仓）</Typography.Text>
              <Typography.Text code>{position.id}</Typography.Text>
            </div>
            <div className="live-close-legs">
              {(position.legs ?? []).map((leg, idx) => {
                const mult = leg.quantity_multiplier;
                const showMult = mult != null && Number.isFinite(mult) && mult !== 1;
                return (
                  <div key={idx} className="live-close-leg-row">
                    <span className={`desk-badge ${leg.side === "long" ? "desk-badge-long" : "desk-badge-short"}`}>
                      {leg.side === "long" ? "多" : leg.side === "short" ? "空" : "—"}
                    </span>
                    <span className="live-close-leg-venue">{(leg.exchange ?? "—").toUpperCase()}</span>
                    {leg.raw_symbol && <span className="live-close-leg-raw">{leg.raw_symbol}</span>}
                    <span className="live-close-leg-route">{leg.route ?? "—"}</span>
                    <span className="live-close-leg-qty">
                      量 {fmtPrice(leg.qty)}
                      {leg.native_qty != null && showMult ? `（原生 ${fmtPrice(leg.native_qty)} ×${mult}）` : showMult ? `（×${mult}）` : ""}
                    </span>
                    <span className="live-close-leg-px">
                      开 {fmtPrice(leg.entry_price)} / 标 {fmtPrice(leg.mark_price)}
                    </span>
                    <span className="live-close-leg-notional">{fmtUsd(leg.notional_usd)}</span>
                  </div>
                );
              })}
            </div>
          </div>

          <div>
            <div className="live-close-reason-head">
              <Typography.Text strong>平仓原因（写入审计日志）</Typography.Text>
              <Typography.Text type={codePointCount > 200 ? "danger" : "secondary"} style={{ fontSize: 12 }}>
                {codePointCount} / 200
              </Typography.Text>
            </div>
            <Input
              aria-label="平仓原因"
              value={reason}
              disabled={busy}
              placeholder="输入本次手动平仓说明（1~200 个可见字符）"
              onChange={e => setReason(e.target.value)}
            />
          </div>

          {canUseCrossExDustApi && (
            <div className={`live-close-dust-box ${allowDustApi ? "is-armed" : ""}`}>
              <Checkbox
                checked={allowDustApi}
                disabled={busy}
                onChange={e => {
                  const checked = e.target.checked;
                  setAllowDustApi(checked);
                  if (checked && reason === "前端手动平仓") {
                    setReason("前端整对手动平仓（含 CrossEx 残仓授权）");
                  } else if (!checked && reason === "前端整对手动平仓（含 CrossEx 残仓授权）") {
                    setReason("前端手动平仓");
                  }
                }}
              >
                <span>整对平仓时允许 CrossEx 残仓腿调用专用全平接口（<code>POST /api/v4/crossex/position</code>）</span>
              </Checkbox>
              {allowDustApi && (
                <Alert
                  style={{ marginTop: 8 }}
                  type="warning"
                  showIcon
                  message="整对平仓与 CrossEx 残仓全平说明"
                  description="提交后系统会平掉本持仓对的全部活跃腿（另一腿也会同步平仓）；当 CrossEx 腿低于该合约最小名义额或最小下单量时，额外授权使用专用全平接口。后端发单前会实时重读远端实仓、方向与挂单，请确认当前没有人工或其他外部程序正在交易同一合约。"
                />
              )}
            </div>
          )}

          {disabled && (
            <Alert
              type="warning"
              showIcon
              message="当前写操作不可用（管理员会话未验证、轮询快照过期、影子模式或引擎已熔断）"
            />
          )}
          {error && <Alert type="error" showIcon message={error} />}
        </Space>
      )}
    </Modal>
  );
}
