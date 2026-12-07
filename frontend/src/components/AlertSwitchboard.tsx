import { Alert, Button, Form, Switch, Typography } from "antd";
import type { FormInstance } from "antd";
import type { ReactNode } from "react";
import { useEffect, useRef, useState } from "react";

import { getAnnouncementSettings, getRiskSettings, listPhonePriceAlertRules, updateAnnouncementSettings } from "../api/client";
import {
  getOptionsMonitorStatus,
  patchOptionsMonitorEnabled,
  type EffectiveMonitorMode,
  type OptionsMonitorStatusResponse
} from "../api/optionsMonitor";
import type { AlertRule, AnnouncementSettings, RiskSettings } from "../api/types";
import "./AlertSwitchboard.css";

type RiskSwitch = "big_spread_alert_enabled" | "big_spread_alert_auto_create"
  | "big_spread_phone_enabled" | "multi_exchange_premium_alert_enabled";
const announcementRows = [
  ["enabled", "交易所公告总开关"],
  ["listing_delisting_alerts_enabled", "上币与下币公告"],
  ["launchpool_alerts_enabled", "新币挖矿公告"],
  ["other_alerts_enabled", "其他公告"],
  ["bootstrap_alerts_enabled", "启动时历史公告"],
  ["event_reminders_enabled", "公告事件提醒"]
] as const;
type AnnouncementSwitch = typeof announcementRows[number][0];

interface Props {
  riskForm: FormInstance<RiskSettings>;
  rules: AlertRule[];
  loading: boolean;
  error?: string;
  saveRisk: (settings: RiskSettings) => Promise<RiskSettings>;
  onNavigate: (tab: "risk" | "rules", anchor?: string) => void;
}

function Row({ label, status, control, onConfigure, href }: {
  label: string; status: string; control?: ReactNode; onConfigure?: () => void; href?: string;
}) {
  return (
    <div className="alert-switchboard-row" role="group" aria-label={label}>
      <div className="alert-switchboard-description">
        <Typography.Text strong>{label}</Typography.Text>
        <Typography.Text type="secondary">{status}</Typography.Text>
      </div>
      <div className="alert-switchboard-actions">
        {control}
        <Button size="small" href={href} onClick={onConfigure} aria-label={`${label}去设置`}>去设置</Button>
      </div>
    </div>
  );
}

function summary(rules: { enabled: boolean }[]): string {
  return `已启用 ${rules.filter((rule) => rule.enabled).length} / 共 ${rules.length} 条`;
}
function errorText(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function deriveOptionsMonitorMode(
  status: OptionsMonitorStatusResponse,
  enabled: boolean
): EffectiveMonitorMode {
  if (!status.env_monitor_enabled || !enabled) return "disabled";
  if (status.env_notify_enabled && status.feishu_live_send_enabled && status.feishu_webhook_configured) {
    return "live";
  }
  return "shadow";
}

function formatOptionsMonitorSummary(
  status: OptionsMonitorStatusResponse | null,
  loading: boolean,
  error: string
): string {
  if (loading) return "加载中";
  if (error || !status) return "加载失败（不影响其他告警开关）";
  const modeLabel = status.effective_mode === "live"
    ? (status.running ? "飞书实发" : "飞书实发已配置（后台未运行）")
    : status.effective_mode === "shadow"
      ? (status.running ? "纯影子观察" : "纯影子已配置（后台未运行）")
      : "已停用";
  const envNotice = status.env_monitor_enabled ? "" : "（环境变量未开启后台循环）";
  const unknownNotice = status.delivery_unknown_count > 0
    ? ` · 待确认投递 ${status.delivery_unknown_count}`
    : "";
  return `${modeLabel}${envNotice} · 规则 ${status.rules_enabled}/${status.rules_total} · 活跃持仓 ${status.positions_open}${unknownNotice}`;
}

export function AlertSwitchboard({ riskForm, rules, loading, error, saveRisk, onNavigate }: Props) {
  // Watch the existing form store, including fields that have not been visited yet.
  const risk = Form.useWatch([], { form: riskForm, preserve: true }) as RiskSettings | undefined;
  const [riskSaving, setRiskSaving] = useState<RiskSwitch | null>(null);
  const riskBusy = useRef(false);
  const [announcements, setAnnouncements] = useState<AnnouncementSettings | null>(null);
  const [announcementLoading, setAnnouncementLoading] = useState(true);
  const [announcementError, setAnnouncementError] = useState("");
  const [announcementSaving, setAnnouncementSaving] = useState<AnnouncementSwitch | null>(null);
  const announcementBusy = useRef(false);
  const [phoneSummary, setPhoneSummary] = useState("加载中");
  const [optionsMonitor, setOptionsMonitor] = useState<OptionsMonitorStatusResponse | null>(null);
  const [optionsMonitorLoading, setOptionsMonitorLoading] = useState(true);
  const [optionsMonitorError, setOptionsMonitorError] = useState("");
  const [optionsMonitorSaving, setOptionsMonitorSaving] = useState(false);
  const optionsMonitorBusy = useRef(false);
  const optionsMonitorActionCtrlRef = useRef<AbortController | null>(null);
  const mountedRef = useRef(true);
  const [saveError, setSaveError] = useState("");

  const loadAnnouncements = async () => {
    setAnnouncementLoading(true);
    setAnnouncementError("");
    try {
      setAnnouncements(await getAnnouncementSettings());
    } catch (exc) {
      setAnnouncementError(errorText(exc));
    } finally {
      setAnnouncementLoading(false);
    }
  };

  useEffect(() => {
    mountedRef.current = true;
    const controller = new AbortController();
    void loadAnnouncements();
    void listPhonePriceAlertRules().then((next) => {
      if (!controller.signal.aborted && mountedRef.current) setPhoneSummary(summary(next));
    }).catch(() => {
      if (!controller.signal.aborted && mountedRef.current) setPhoneSummary("加载失败");
    });
    setOptionsMonitorLoading(true);
    setOptionsMonitorError("");
    void getOptionsMonitorStatus(controller.signal).then((next) => {
      if (!controller.signal.aborted && mountedRef.current) setOptionsMonitor(next);
    }).catch((exc) => {
      if (!controller.signal.aborted && mountedRef.current) setOptionsMonitorError(errorText(exc));
    }).finally(() => {
      if (!controller.signal.aborted && mountedRef.current) setOptionsMonitorLoading(false);
    });
    return () => {
      mountedRef.current = false;
      controller.abort();
      optionsMonitorActionCtrlRef.current?.abort();
      optionsMonitorActionCtrlRef.current = null;
    };
  }, []);

  const toggleRisk = async (field: RiskSwitch, checked: boolean) => {
    if (riskBusy.current || loading || error) return;
    const previous = riskForm.getFieldValue(field);
    riskBusy.current = true;
    setRiskSaving(field);
    setSaveError("");
    riskForm.setFieldValue(field, checked);
    try {
      // Never write unrelated stale form values or unsaved edits into the PUT.
      const latest = await getRiskSettings();
      const saved = await saveRisk({ ...latest, [field]: checked });
      riskForm.setFieldValue(field, saved[field] ?? checked);
    } catch (exc) {
      riskForm.setFieldValue(field, previous);
      setSaveError(`保存失败：${errorText(exc)}`);
    } finally {
      riskBusy.current = false;
      setRiskSaving(null);
    }
  };

  const toggleAnnouncement = async (field: AnnouncementSwitch, checked: boolean) => {
    if (announcementBusy.current || !announcements || announcementLoading || announcementError) return;
    const previous = announcements;
    announcementBusy.current = true;
    setAnnouncementSaving(field);
    setSaveError("");
    setAnnouncements({ ...previous, [field]: checked });
    try {
      const latest = await getAnnouncementSettings();
      setAnnouncements(await updateAnnouncementSettings({ ...latest, [field]: checked }));
    } catch (exc) {
      setAnnouncements(previous);
      setSaveError(`保存失败：${errorText(exc)}`);
    } finally {
      announcementBusy.current = false;
      setAnnouncementSaving(null);
    }
  };

  const toggleOptionsMonitor = async (checked: boolean) => {
    if (
      optionsMonitorBusy.current
      || !optionsMonitor
      || optionsMonitorLoading
      || optionsMonitorError
      || !mountedRef.current
    ) {
      return;
    }
    const previous = optionsMonitor;
    optionsMonitorBusy.current = true;
    setOptionsMonitorSaving(true);
    setSaveError("");
    const actionController = new AbortController();
    optionsMonitorActionCtrlRef.current?.abort();
    optionsMonitorActionCtrlRef.current = actionController;
    setOptionsMonitor({
      ...previous,
      effective_mode: deriveOptionsMonitorMode(previous, checked),
      settings: { ...previous.settings, enabled: checked }
    });
    try {
      // 仅使用单字段 PATCH 更新 enabled，避免并发覆盖其他页面刚修改的静默时段或轮询参数。
      const saved = await patchOptionsMonitorEnabled(checked, actionController.signal);
      if (actionController.signal.aborted || !mountedRef.current) return;
      setOptionsMonitor((current) => {
        const base = current ?? previous;
        return {
          ...base,
          effective_mode: deriveOptionsMonitorMode(base, saved.enabled),
          settings: saved
        };
      });
    } catch (exc) {
      if (actionController.signal.aborted || !mountedRef.current) return;
      setOptionsMonitor(previous);
      setSaveError(`保存失败：${errorText(exc)}`);
    } finally {
      if (optionsMonitorActionCtrlRef.current === actionController) {
        optionsMonitorActionCtrlRef.current = null;
      }
      optionsMonitorBusy.current = false;
      if (mountedRef.current) {
        setOptionsMonitorSaving(false);
      }
    }
  };

  const riskRows: { field: RiskSwitch; label: string; status: string; anchor: string }[] = [
    {
      field: "big_spread_alert_enabled", label: "大价差提醒",
      status: `阈值 ≥${risk?.big_spread_alert_pct ?? "—"}% / 连续 ${risk?.big_spread_alert_hits ?? "—"} 次 / 路线冷却 ${risk?.big_spread_alert_cooldown_seconds ?? "—"} 秒 / 同币种冷却 ${risk?.big_spread_alert_symbol_cooldown_seconds ?? "—"} 秒`,
      anchor: "anchor-big-spread"
    },
    {
      field: "big_spread_alert_auto_create", label: "大价差自动建卡",
      status: "自动创建卡片，开仓保持关闭；还需启用 Astro 全局自动建卡",
      anchor: "anchor-big-spread"
    },
    {
      field: "big_spread_phone_enabled", label: "夜间电话加急",
      status: `${risk?.big_spread_phone_start_hour ?? "—"}:00-${risk?.big_spread_phone_end_hour ?? "—"}:00 / ≥${risk?.big_spread_phone_min_spread_pct ?? "—"}% / 每晚≤${risk?.big_spread_phone_max_per_night ?? "—"} 次（北京时间）`
        + ((risk?.big_spread_phone_new_symbol_days ?? 7) > 0
          ? ` / 仅新标的(${risk?.big_spread_phone_new_symbol_days ?? 7}天)` : ""),
      anchor: "anchor-big-spread"
    },
    {
      field: "multi_exchange_premium_alert_enabled", label: "多交易所溢价告警",
      status: `绝对值 ≥${risk?.multi_exchange_premium_threshold_pct ?? "—"}% / 冷却 ${risk?.multi_exchange_premium_cooldown_seconds ?? "—"} 秒`,
      anchor: "anchor-premium"
    }
  ];

  return (
    <section className="panel alert-switchboard" aria-label="告警总开关">
      <Typography.Title level={4}>告警总开关</Typography.Title>
      {saveError ? <Alert type="error" showIcon message={saveError} /> : null}
      {riskRows.map(({ field, label, status, anchor }) => (
        <Row key={field} label={label} status={loading ? "加载中" : error ? "加载失败" : status}
          onConfigure={() => onNavigate("risk", anchor)}
          control={<Switch aria-label={label} checked={Boolean(risk?.[field])} loading={riskSaving === field}
            disabled={loading || Boolean(error) || !risk || riskSaving !== null}
            onChange={(checked) => void toggleRisk(field, checked)} />} />
      ))}
      <Row label="普通告警规则" status={loading ? "加载中" : error ? "加载失败" : summary(rules)}
        onConfigure={() => onNavigate("rules")} />
      <section className="alert-switchboard-announcements" aria-label="交易所公告">
        <Typography.Title level={5}>交易所公告</Typography.Title>
        {announcementError ? <Alert type="error" showIcon message="交易所公告加载失败" description={announcementError}
          action={<Button size="small" onClick={() => void loadAnnouncements()}>重试公告设置</Button>} /> : null}
        {announcementRows.map(([field, label]) => (
          <Row key={field} label={label} href="?page=announcements"
            status={announcementLoading ? "加载中" : announcementError ? "加载失败"
              : field !== "enabled" && !announcements?.enabled ? "公告总开关已关闭，分类设置保留"
                : announcements?.[field] ? "已开启" : "已关闭"}
            control={<Switch aria-label={label} checked={Boolean(announcements?.[field])}
              loading={announcementSaving === field}
              disabled={!announcements || announcementLoading || Boolean(announcementError) || announcementSaving !== null}
              onChange={(checked) => void toggleAnnouncement(field, checked)} />} />
        ))}
      </section>
      <Row label="手机价格提醒" status={phoneSummary} onConfigure={() => onNavigate("rules")} />
      <Row
        label="期权雷达告警"
        href="?page=options-put&tab=monitor"
        status={formatOptionsMonitorSummary(optionsMonitor, optionsMonitorLoading, optionsMonitorError)}
        control={(
          <Switch
            aria-label="期权雷达告警"
            checked={Boolean(optionsMonitor?.settings.enabled)}
            loading={optionsMonitorSaving}
            disabled={!optionsMonitor || optionsMonitorLoading || Boolean(optionsMonitorError) || optionsMonitorSaving}
            onChange={(checked) => void toggleOptionsMonitor(checked)}
          />
        )}
      />
    </section>
  );
}
