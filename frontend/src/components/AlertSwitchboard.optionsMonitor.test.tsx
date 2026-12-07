import { Form } from "antd";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { OptionsMonitorSettings, OptionsMonitorStatusResponse } from "../api/optionsMonitor";
import type { RiskSettings } from "../api/types";
import { AlertSwitchboard } from "./AlertSwitchboard";

const baseRisk: RiskSettings = {
  min_volume_24h_usdt: 1_000_000,
  stale_after_seconds: 30,
  huge_spread_pct: 10,
  wide_spread_pct: 3,
  mark_index_deviation_pct: 1,
  funding_against_pct: 0.01,
  big_spread_alert_enabled: true,
  big_spread_alert_pct: 3,
  big_spread_alert_hits: 2,
  big_spread_alert_cooldown_seconds: 600,
  big_spread_alert_symbol_cooldown_seconds: 1800,
  big_spread_alert_auto_create: false,
  big_spread_phone_enabled: false,
  big_spread_phone_start_hour: 0,
  big_spread_phone_end_hour: 7,
  big_spread_phone_min_spread_pct: 5,
  big_spread_phone_max_per_night: 3,
  big_spread_phone_new_symbol_days: 7,
  multi_exchange_premium_alert_enabled: true,
  multi_exchange_premium_threshold_pct: 1.5,
  multi_exchange_premium_cooldown_seconds: 600,
  signal_slippage_buffer_pct: 0.1,
  min_effective_open_pct: 0.5,
  max_open_spread_decay_pct: 0.3,
  signal_validation_notional_usdt: 1000,
  orderbook_depth_safety_multiple: 3,
  orderbook_depth_band_pct: 0.2,
  min_top_of_book_depth_usdt: 5000,
  signal_strategy_notes: "",
  ticker_collision_symbols: [],
  excluded_symbols: [],
  ignored_exchanges: [],
  symbol_aliases: []
};

function makeMonitorSettings(overrides: Partial<OptionsMonitorSettings> = {}): OptionsMonitorSettings {
  return {
    enabled: true,
    poll_interval_seconds: 60,
    default_cooldown_minutes: 60,
    quiet_hours_enabled: false,
    quiet_start_hour_utc8: 0,
    quiet_end_hour_utc8: 8,
    quiet_allow_critical: true,
    max_notifications_per_cycle: 5,
    retention_days: 30,
    record_mobile: true,
    ...overrides
  };
}

function makeMonitorStatus(overrides: Partial<OptionsMonitorStatusResponse> = {}): OptionsMonitorStatusResponse {
  return {
    env_monitor_enabled: true,
    env_notify_enabled: false,
    feishu_live_send_enabled: false,
    feishu_webhook_configured: true,
    effective_mode: "shadow",
    running: true,
    in_quiet_hours: false,
    settings: makeMonitorSettings(),
    rules_total: 3,
    rules_enabled: 2,
    positions_open: 4,
    positions_total: 6,
    delivery_unknown_count: 1,
    last_sent_at_ms: null,
    last_cycle_started_at_ms: null,
    last_cycle_finished_at_ms: null,
    last_cycle_ok: true,
    last_cycle_error: null,
    test_notify_cooldown_remaining_seconds: 0,
    ...overrides
  };
}

function TestSwitchboardHost({ saveRisk = vi.fn(async (s: RiskSettings) => s) }: {
  saveRisk?: (s: RiskSettings) => Promise<RiskSettings>;
}) {
  const [form] = Form.useForm<RiskSettings>();
  return (
    <Form form={form} initialValues={baseRisk}>
      <AlertSwitchboard
        riskForm={form}
        rules={[]}
        loading={false}
        saveRisk={saveRisk}
        onNavigate={vi.fn()}
      />
    </Form>
  );
}

describe("AlertSwitchboard 期权雷达告警行", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("展示运行态、计数与直达链接，切换时使用单字段 PATCH /settings 仅修改 enabled", async () => {
    let statusCalls = 0;
    const patchPayloads: Record<string, unknown>[] = [];
    const putCalls: unknown[] = [];

    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), "http://localhost");
      if (url.pathname === "/api/settings/announcements") {
        return Response.json({
          enabled: true,
          listing_delisting_alerts_enabled: true,
          launchpool_alerts_enabled: true,
          other_alerts_enabled: false,
          bootstrap_alerts_enabled: false,
          event_reminders_enabled: true
        });
      }
      if (url.pathname === "/api/phone-alerts/rules") {
        return Response.json([]);
      }
      if (url.pathname === "/api/options/radar/monitor/status") {
        statusCalls += 1;
        return Response.json(makeMonitorStatus());
      }
      if (url.pathname === "/api/options/radar/monitor/settings" && init?.method === "PUT") {
        putCalls.push(init.body);
        return Response.json(makeMonitorSettings());
      }
      if (url.pathname === "/api/options/radar/monitor/settings" && init?.method === "PATCH") {
        const body = JSON.parse(String(init.body)) as Record<string, unknown>;
        patchPayloads.push(body);
        // 模拟服务端保留其他窗口刚改过的 poll_interval_seconds=120，仅更新 enabled
        return Response.json(makeMonitorSettings({ enabled: Boolean(body.enabled), poll_interval_seconds: 120 }));
      }
      return Response.json([]);
    }));

    render(<TestSwitchboardHost />);
    const row = screen.getByRole("group", { name: "期权雷达告警" });
    const toggle = within(row).getByRole("switch", { name: "期权雷达告警" });

    await waitFor(() => expect(toggle.hasAttribute("disabled")).toBe(false));
    expect(toggle.getAttribute("aria-checked")).toBe("true");
    expect(within(row).getByText("纯影子观察 · 规则 2/3 · 活跃持仓 4 · 待确认投递 1")).toBeTruthy();

    const configLink = within(row).getByRole("link", { name: "期权雷达告警去设置" });
    expect(configLink.getAttribute("href")).toBe("?page=options-put&tab=monitor");

    fireEvent.click(toggle);
    await waitFor(() => expect(patchPayloads).toHaveLength(1));
    expect(statusCalls).toBe(1);
    expect(putCalls).toHaveLength(0);
    expect(patchPayloads[0]).toEqual({ enabled: false });
    expect(toggle.getAttribute("aria-checked")).toBe("false");
    expect(within(row).getByText(/已停用 · 规则 2\/3 · 活跃持仓 4/)).toBeTruthy();
  });

  it("环境变量未开启后台循环时仍允许保存开关偏好，PATCH 失败时自动回滚 Switch", async () => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), "http://localhost");
      if (url.pathname === "/api/settings/announcements") {
        return Response.json({
          enabled: true,
          listing_delisting_alerts_enabled: true,
          launchpool_alerts_enabled: true,
          other_alerts_enabled: false,
          bootstrap_alerts_enabled: false,
          event_reminders_enabled: true
        });
      }
      if (url.pathname === "/api/phone-alerts/rules") {
        return Response.json([]);
      }
      if (url.pathname === "/api/options/radar/monitor/status") {
        return Response.json(
          makeMonitorStatus({
            env_monitor_enabled: false,
            effective_mode: "disabled",
            running: false,
            delivery_unknown_count: 0,
            settings: makeMonitorSettings({ enabled: false })
          })
        );
      }
      if (url.pathname === "/api/options/radar/monitor/settings" && init?.method === "PATCH") {
        return Response.json({ detail: "写入配置失败测试" }, { status: 503 });
      }
      return Response.json([]);
    }));

    render(<TestSwitchboardHost />);
    const row = screen.getByRole("group", { name: "期权雷达告警" });
    const toggle = within(row).getByRole("switch", { name: "期权雷达告警" });

    await waitFor(() => expect(toggle.hasAttribute("disabled")).toBe(false));
    expect(toggle.getAttribute("aria-checked")).toBe("false");
    expect(within(row).getByText(/环境变量未开启后台循环/)).toBeTruthy();

    fireEvent.click(toggle);
    expect(await screen.findByText(/保存失败：.*写入配置失败测试/)).toBeTruthy();
    expect(toggle.getAttribute("aria-checked")).toBe("false");
  });

  it("单字段 PATCH 具备同步防重入保护，且组件卸载时中止在途请求", async () => {
    const pendingPatches: { signal?: AbortSignal; resolve: (res: Response) => void }[] = [];

    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), "http://localhost");
      if (url.pathname === "/api/settings/announcements") {
        return Response.json({
          enabled: true,
          listing_delisting_alerts_enabled: true,
          launchpool_alerts_enabled: true,
          other_alerts_enabled: false,
          bootstrap_alerts_enabled: false,
          event_reminders_enabled: true
        });
      }
      if (url.pathname === "/api/phone-alerts/rules") {
        return Response.json([]);
      }
      if (url.pathname === "/api/options/radar/monitor/status") {
        return Response.json(
          makeMonitorStatus({
            env_monitor_enabled: true,
            env_notify_enabled: true,
            feishu_live_send_enabled: true,
            feishu_webhook_configured: true,
            effective_mode: "live",
            running: false,
            delivery_unknown_count: 0
          })
        );
      }
      if (url.pathname === "/api/options/radar/monitor/settings" && init?.method === "PATCH") {
        return new Promise<Response>((resolve) => {
          pendingPatches.push({ signal: init.signal ?? undefined, resolve });
        });
      }
      return Response.json([]);
    }));

    const { unmount } = render(<TestSwitchboardHost />);
    const row = screen.getByRole("group", { name: "期权雷达告警" });
    const toggle = within(row).getByRole("switch", { name: "期权雷达告警" });

    await waitFor(() => expect(toggle.hasAttribute("disabled")).toBe(false));
    expect(within(row).getByText(/飞书实发已配置（后台未运行）/)).toBeTruthy();

    // 连续触发两次点击：同步防重入锁阻止第二次 PATCH
    fireEvent.click(toggle);
    fireEvent.click(toggle);
    await waitFor(() => expect(pendingPatches).toHaveLength(1));
    expect(pendingPatches[0].signal?.aborted).toBe(false);

    // 卸载时立即中止在途 PATCH
    unmount();
    expect(pendingPatches[0].signal?.aborted).toBe(true);

    // 即使延迟返回也不报错
    await act(async () => {
      pendingPatches[0].resolve(Response.json(makeMonitorSettings({ enabled: false })));
    });
  });

  it("状态接口异常或返回非对象时仅该行局部降级，不影响其他开关", async () => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = new URL(String(input), "http://localhost");
      if (url.pathname === "/api/settings/announcements") {
        return Response.json({
          enabled: true,
          listing_delisting_alerts_enabled: true,
          launchpool_alerts_enabled: true,
          other_alerts_enabled: false,
          bootstrap_alerts_enabled: false,
          event_reminders_enabled: true
        });
      }
      if (url.pathname === "/api/phone-alerts/rules") {
        return Response.json([]);
      }
      if (url.pathname === "/api/options/radar/monitor/status") {
        return Response.json({ detail: "Not Found" }, { status: 404 });
      }
      return Response.json([]);
    }));

    render(<TestSwitchboardHost />);
    const optionsRow = screen.getByRole("group", { name: "期权雷达告警" });
    expect(await within(optionsRow).findByText("加载失败（不影响其他告警开关）")).toBeTruthy();
    expect(within(optionsRow).getByRole("switch", { name: "期权雷达告警" }).hasAttribute("disabled")).toBe(true);

    // 其他告警行不受影响
    const annRow = screen.getByRole("group", { name: "交易所公告总开关" });
    await waitFor(() => expect(within(annRow).getByRole("switch", { name: "交易所公告总开关" }).hasAttribute("disabled")).toBe(false));
    expect(screen.queryByText(/保存失败/)).toBeNull();
  });
});
