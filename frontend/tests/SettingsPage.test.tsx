import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { SettingsPage } from "../src/pages/SettingsPage";

describe("SettingsPage", { timeout: 45000 }, () => {
  it("defaults and saves night phone settings for older stored data", async () => {
    window.localStorage.setItem("settings-active-tab", "risk");
    render(<SettingsPage />);
    const enabled = await screen.findByLabelText("启用大价差电话加急");
    await waitFor(() => expect(Number((screen.getByLabelText("电话加急开仓价差阈值") as HTMLInputElement).value)).toBe(5));
    expect(enabled.getAttribute("aria-checked")).toBe("false");
    expect((screen.getByLabelText("电话加急开始小时") as HTMLInputElement).value).toBe("0");
    expect((screen.getByLabelText("电话加急结束小时") as HTMLInputElement).value).toBe("7");
    expect((screen.getByLabelText("电话加急每晚上限") as HTMLInputElement).value).toBe("3");
    expect((screen.getByLabelText("新标的窗口(天)") as HTMLInputElement).value).toBe("7");
    expect(screen.getByText("仅对 N 天内未出现过大价差的币种打电话,0 为不限制")).toBeTruthy();
    expect(screen.getByText(/北京时间；电话走飞书加急；同一币种每晚最多一次/)).toBeTruthy();
    fireEvent.click(enabled);
    for (const [label, value] of [["电话加急开始小时", "22"], ["电话加急结束小时", "6"],
      ["电话加急开仓价差阈值", "6.5"], ["电话加急每晚上限", "2"], ["新标的窗口(天)", "14"]]) {
      fireEvent.change(screen.getByLabelText(label), { target: { value } });
    }
    fireEvent.click(screen.getByRole("button", { name: /保存风险参数/ }));
    await waitFor(() => {
      const save = vi.mocked(fetch).mock.calls.find(([input, init]) => String(input).includes("/settings/risk") && init?.method === "PUT");
      expect(save).toBeTruthy();
      expect(JSON.parse(String(save?.[1]?.body))).toMatchObject({
        big_spread_phone_enabled: true, big_spread_phone_start_hour: 22,
        big_spread_phone_end_hour: 6, big_spread_phone_min_spread_pct: 6.5,
        big_spread_phone_max_per_night: 2, big_spread_phone_new_symbol_days: 14
      });
    });
  }, 30000);

  it("validates phone hour, spread and quota bounds before saving", async () => {
    const baseFetch = vi.mocked(fetch).getMockImplementation()!;
    vi.mocked(fetch).mockImplementation(async (input, init) => {
      const response = await baseFetch(input, init);
      return String(input).includes("/settings/risk") && init?.method !== "PUT"
        ? Response.json({ ...await response.json(), big_spread_phone_start_hour: -1,
          big_spread_phone_end_hour: 24, big_spread_phone_min_spread_pct: 0,
          big_spread_phone_max_per_night: 21, big_spread_phone_new_symbol_days: 91 }) : response;
    });
    window.localStorage.setItem("settings-active-tab", "risk");
    render(<SettingsPage />);
    const start = await screen.findByLabelText("电话加急开始小时");
    await waitFor(() => expect((start as HTMLInputElement).value).toBe("-1"));
    const end = screen.getByLabelText("电话加急结束小时");
    const spread = screen.getByLabelText("电话加急开仓价差阈值");
    const quota = screen.getByLabelText("电话加急每晚上限");
    const days = screen.getByLabelText("新标的窗口(天)");
    for (const [control, min, max] of [[start, 0, 23], [end, 0, 23], [spread, 0, 100], [quota, 0, 20], [days, 0, 90]] as const) {
      expect(control.getAttribute("aria-valuemin")).toBe(String(min));
      expect(control.getAttribute("aria-valuemax")).toBe(String(max));
    }
    fireEvent.click(screen.getByRole("button", { name: /保存风险参数/ }));
    await waitFor(() => {
      for (const control of [start, end, spread, quota, days]) expect(control.getAttribute("aria-invalid")).toBe("true");
    });
    expect(vi.mocked(fetch).mock.calls.some(([input, init]) => String(input).includes("/settings/risk") && init?.method === "PUT")).toBe(false);
    for (const [control, value] of [[start, "0"], [end, "0"], [spread, "100"], [quota, "0"], [days, "0"]] as const) {
      fireEvent.change(control, { target: { value } });
    }
    fireEvent.click(screen.getByRole("button", { name: /保存风险参数/ }));
    await waitFor(() => {
      const save = vi.mocked(fetch).mock.calls.find(([input, init]) => String(input).includes("/settings/risk") && init?.method === "PUT");
      expect(save).toBeTruthy();
      expect(JSON.parse(String(save?.[1]?.body))).toMatchObject({ big_spread_phone_start_hour: 0,
        big_spread_phone_end_hour: 0, big_spread_phone_min_spread_pct: 100, big_spread_phone_max_per_night: 0,
        big_spread_phone_new_symbol_days: 0 });
    });
  }, 30000);

  it("lists, adds and deletes route mutes without letting risk saves overwrite them", async () => {
    const baseFetch = vi.mocked(fetch).getMockImplementation()!;
    let mutes = [{ symbol: "ETHUSDT", buy_exchange: "binance", sell_exchange: "gate", until: "2099-01-02T00:00:00Z" as string | null,
      note: "充提关闭", both_directions: false, created_at: "2026-11-13T00:00:00Z" }];
    vi.mocked(fetch).mockImplementation(async (input, init) => {
      if (String(input).includes("/alerts/big-spread-mutes")) {
        const payload = init?.body ? JSON.parse(String(init.body)) : null;
        if (init?.method === "POST") mutes = [...mutes, { ...payload, created_at: "2026-11-13T00:00:00Z" }];
        if (init?.method === "DELETE") mutes = mutes.filter((mute) => mute.symbol !== payload.symbol);
        return Response.json(mutes);
      }
      const response = await baseFetch(input, init);
      if (String(input).includes("/settings/risk") && init?.method !== "PUT") {
        return Response.json({ ...await response.json(), big_spread_alert_mutes: mutes });
      }
      return response;
    });
    window.localStorage.setItem("settings-active-tab", "risk");
    render(<SettingsPage />);
    const panel = await screen.findByRole("region", { name: "大价差路线屏蔽" });
    expect(await within(panel).findByText("ETHUSDT")).toBeTruthy();
    expect(within(panel).getByText("binance → gate")).toBeTruthy();
    expect(within(panel).getByText("2099-01-02 08:00")).toBeTruthy();
    fireEvent.click(within(panel).getByRole("button", { name: "新增路线屏蔽" }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.change(within(dialog).getByLabelText("屏蔽标的"), { target: { value: "IMX-USDT" } });
    fireEvent.mouseDown(within(dialog).getByLabelText("屏蔽卖所"));
    fireEvent.click(await screen.findByText("gate", { selector: ".ant-select-item-option-content" }));
    fireEvent.click(within(dialog).getByLabelText("永久"));
    fireEvent.change(within(dialog).getByLabelText("屏蔽备注"), { target: { value: "规格不同" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "确认屏蔽" }));
    expect(await within(panel).findByText("IMX-USDT")).toBeTruthy();
    expect(within(panel).getByText("任意 ↔ gate")).toBeTruthy();
    expect(within(panel).getByText("永久")).toBeTruthy();
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    const post = vi.mocked(fetch).mock.calls.find(([input, init]) => String(input).includes("/big-spread-mutes") && init?.method === "POST");
    expect(JSON.parse(String(post?.[1]?.body))).toEqual({ symbol: "IMX-USDT", buy_exchange: "*", sell_exchange: "gate", until: null, both_directions: true, note: "规格不同" });
    fireEvent.click(within(within(panel).getByText("IMX-USDT").closest("tr")!).getByRole("button", { name: "删除屏蔽" }));
    await waitFor(() => expect(within(panel).queryByText("IMX-USDT")).toBeNull());
    expect(within(panel).getByText("ETHUSDT")).toBeTruthy();
    const deletion = vi.mocked(fetch).mock.calls.find(([input, init]) => String(input).includes("/big-spread-mutes") && init?.method === "DELETE");
    expect(JSON.parse(String(deletion?.[1]?.body))).toEqual({ symbol: "IMX-USDT", buy_exchange: "*", sell_exchange: "gate" });
    fireEvent.click(screen.getByRole("button", { name: /保存风险参数/ }));
    await waitFor(() => {
      const save = vi.mocked(fetch).mock.calls.find(([input, init]) => String(input).includes("/settings/risk") && init?.method === "PUT");
      expect(save).toBeTruthy();
      expect(JSON.parse(String(save?.[1]?.body))).not.toHaveProperty("big_spread_alert_mutes");
    });
  }, 30000);

  it("defaults and saves all six big spread settings for older stored data", async () => {
    window.localStorage.setItem("settings-active-tab", "risk");
    render(<SettingsPage />);
    const threshold = await screen.findByLabelText("大价差开仓阈值");
    await waitFor(() => expect(Number((threshold as HTMLInputElement).value)).toBe(3));
    expect((screen.getByLabelText("大价差连续命中次数") as HTMLInputElement).value).toBe("2");
    expect((screen.getByLabelText("大价差提醒冷却秒数") as HTMLInputElement).value).toBe("600");
    expect((screen.getByLabelText("同币种提醒冷却秒数") as HTMLInputElement).value).toBe("1800");
    expect(screen.getByLabelText("启用大价差提醒").getAttribute("aria-checked")).toBe("true");
    expect(screen.getByLabelText("大价差提醒自动建卡（不开仓）").getAttribute("aria-checked")).toBe("true");
    fireEvent.change(threshold, { target: { value: "4" } });
    fireEvent.change(screen.getByLabelText("大价差连续命中次数"), { target: { value: "3" } });
    fireEvent.change(screen.getByLabelText("大价差提醒冷却秒数"), { target: { value: "900" } });
    fireEvent.change(screen.getByLabelText("同币种提醒冷却秒数"), { target: { value: "3600" } });
    fireEvent.click(screen.getByLabelText("启用大价差提醒"));
    fireEvent.click(screen.getByLabelText("大价差提醒自动建卡（不开仓）"));
    fireEvent.click(screen.getByRole("button", { name: /保存风险参数/ }));
    await waitFor(() => {
      const call = vi.mocked(fetch).mock.calls.find(([input, init]) => String(input).includes("/settings/risk") && init?.method === "PUT");
      expect(call).toBeTruthy();
      expect(JSON.parse(String(call?.[1]?.body))).toMatchObject({
        big_spread_alert_enabled: false,
        big_spread_alert_pct: 4,
        big_spread_alert_hits: 3,
        big_spread_alert_cooldown_seconds: 900,
        big_spread_alert_symbol_cooldown_seconds: 3600,
        big_spread_alert_auto_create: false
      });
    });
  }, 30000);

  it("validates big spread bounds before saving risk settings", async () => {
    const fetchImplementation = vi.mocked(fetch).getMockImplementation()!;
    vi.mocked(fetch).mockImplementation(async (input, init) => {
      const response = await fetchImplementation(input, init);
      if (String(input).includes("/settings/risk") && init?.method !== "PUT") {
        return Response.json({
          ...await response.json(),
          big_spread_alert_pct: 101, big_spread_alert_hits: 21, big_spread_alert_cooldown_seconds: 604801,
          big_spread_alert_symbol_cooldown_seconds: 604801
        });
      }
      return response;
    });
    window.localStorage.setItem("settings-active-tab", "risk");
    render(<SettingsPage />);
    const threshold = await screen.findByLabelText("大价差开仓阈值");
    await waitFor(() => expect(Number((threshold as HTMLInputElement).value)).toBe(101));
    const hits = screen.getByLabelText("大价差连续命中次数");
    const cooldown = screen.getByLabelText("大价差提醒冷却秒数");
    const symbolCooldown = screen.getByLabelText("同币种提醒冷却秒数");
    for (const [control, low, high] of [[threshold, 0.1, 100], [hits, 1, 20], [cooldown, 0, 604800], [symbolCooldown, 0, 604800]] as const) {
      expect(control.getAttribute("aria-valuemin")).toBe(String(low));
      expect(control.getAttribute("aria-valuemax")).toBe(String(high));
    }
    fireEvent.click(screen.getByRole("button", { name: /保存风险参数/ }));
    await waitFor(() => {
      for (const control of [threshold, hits, cooldown, symbolCooldown]) {
        expect(control.getAttribute("aria-invalid")).toBe("true");
      }
    });
    expect(vi.mocked(fetch).mock.calls.some(([input, init]) =>
      String(input).includes("/settings/risk") && init?.method === "PUT"
    )).toBe(false);
    for (const [control, value] of [[threshold, 0.1], [hits, 1], [cooldown, 0], [symbolCooldown, 0]] as const) {
      fireEvent.change(control, { target: { value: String(value) } });
    }
    fireEvent.click(screen.getByRole("button", { name: /保存风险参数/ }));
    await waitFor(() => {
      const call = vi.mocked(fetch).mock.calls.find(([input, init]) =>
        String(input).includes("/settings/risk") && init?.method === "PUT"
      );
      expect(call).toBeTruthy();
      expect(JSON.parse(String(call?.[1]?.body))).toMatchObject({
        big_spread_alert_pct: 0.1, big_spread_alert_hits: 1, big_spread_alert_cooldown_seconds: 0,
        big_spread_alert_symbol_cooldown_seconds: 0
      });
    });
  }, 30000);

  beforeEach(() => {
    window.localStorage.clear();
    window.history.replaceState({}, "", "/?page=settings");
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.includes("/settings/announcements")) {
          return Response.json({
            enabled: true, listing_delisting_alerts_enabled: true, launchpool_alerts_enabled: true,
            other_alerts_enabled: false, bootstrap_alerts_enabled: false, event_reminders_enabled: true,
            poll_interval_seconds: 30, alert_max_age_minutes: 30, record_exchanges: ["binance"],
            alert_exchanges: [], other_alerts_filter: "arbitrage_relevant", event_reminder_minutes_before: 30
          });
        }
        if (url.includes("/settings/risk") && init?.method === "PUT") {
          return Response.json(JSON.parse(String(init.body)));
        }
        if (url.includes("/settings/risk")) {
          return Response.json({
            min_volume_24h_usdt: 1000000,
            stale_after_seconds: 30,
            huge_spread_pct: 10,
            wide_spread_pct: 3,
            mark_index_deviation_pct: 1,
            funding_against_pct: 0.01,
            ticker_collision_symbols: ["AIUSDT"],
            excluded_symbols: [],
            ignored_exchanges: [],
            symbol_aliases: [
              {
                exchange: "gate",
                symbol: "EDGEXUSDT",
                canonical_symbol: "EDGEUSDT",
                market_type: null,
                dex: null
              },
              {
                exchange: "hyperliquid",
                symbol: "ANTHUSDT",
                canonical_symbol: "ANTHROPICUSDT",
                market_type: "future",
                dex: "io"
              }
            ]
          });
        }
        if (url.includes("/settings/alert-message-template") && init?.method === "PUT") {
          return Response.json(JSON.parse(String(init.body)));
        }
        if (url.includes("/settings/alert-message-template")) {
          return Response.json({
            include_trigger_summary: true,
            include_rule_details: true,
            include_pair: true,
            include_spread: true,
            include_funding: true,
            include_volume: true,
            include_risk: true,
            include_observations: true,
            include_dashboard_link: true,
            suppress_when_card_conditions_fail: true,
            observation_limit: 5
          });
        }
        if (url.includes("/settings/astro-automation") && init?.method === "PUT") {
          return Response.json(JSON.parse(String(init.body)));
        }
        if (url.includes("/settings/astro-automation")) {
          return Response.json({
            alert_auto_create: false,
            allow_same_name_variants: false
          });
        }
        if (url.includes("/settings/astro-card") && init?.method === "PUT") {
          return Response.json(JSON.parse(String(init.body)));
        }
        if (url.includes("/settings/astro-card")) {
          return Response.json({
            max_trade_usdt: 25,
            leverage: 2,
            min_notional: 10,
            max_notional: 25,
            open_enabled: false,
            card_variant: "both",
            close_position_buffer_pct: 0.1,
            unfavorable_funding_weight: 1,
            close_position_floor_pct: 0
          });
        }
        if (url.includes("/astro/status")) {
          return Response.json({
            configured: true,
            dry_run_only: true,
            base_url: "http://astro.local",
            admin_prefix: "",
            api_key_configured: true,
            list_path: "/pairs",
            pair_path: "/pairs",
            message_path: "/message",
            message: null
          });
        }
        if (url.includes("/phone-alerts/rules")) {
          return Response.json([]);
        }
        if (url.includes("/alerts/rules") && init?.method === "POST") {
          return Response.json(JSON.parse(String(init.body)));
        }
        if (url.includes("/alerts/rules/rule-existing") && init?.method === "PUT") {
          return Response.json({
            ...JSON.parse(String(init.body)),
            id: "rule-existing"
          });
        }
        if (url.includes("/alerts/rules")) {
          return Response.json([
            {
              id: "rule-existing",
              name: "Existing FF",
              enabled: true,
              types: ["FF"],
              include_exchanges: ["binance"],
              exclude_exchanges: [],
              include_symbols: ["BTCUSDT"],
              exclude_symbols: ["LEGACYUSDT"],
              min_open_spread_pct: 0.8,
              min_fee_adjusted_open_pct: 0.4,
              min_volume_24h_usdt: 2500000,
              max_data_age_seconds: 600,
              excluded_risk_labels: ["LOW_VOLUME"],
              consecutive_hits: 4,
              cooldown_seconds: 900,
              severity: "critical"
            }
          ]);
        }
        if (url.includes("/admin/service-control")) {
          return Response.json({
            enabled: true,
            environment: "development",
            message: null,
            services: ["frontend", "backend"],
            details: [
              { name: "frontend", available: true, container_name: "taoli1-frontend-1", state: "running" },
              { name: "backend", available: true, container_name: "taoli1-backend-1", state: "running" }
            ]
          });
        }
        return Response.json([]);
      })
    );
  });

  it("loads risk settings and can submit an alert rule", async () => {
    render(<SettingsPage />);

    const ruleVolume = await screen.findByLabelText("最低成交额 (K)");
    await waitFor(() => expect((ruleVolume as HTMLInputElement).value).toBe("1000"));
    expect(screen.getAllByText(/低成交额.*LOW_VOLUME/).length).toBeGreaterThan(0);
    expect(screen.getAllByText(/数据过期.*STALE_DATA/).length).toBeGreaterThan(0);
    expect(screen.getAllByText(/异常大价差.*HUGE_SPREAD_VERIFY/).length).toBeGreaterThan(0);
    expect(screen.getAllByText(/开平价差宽/).length).toBeGreaterThan(0);
    expect(screen.getAllByText(/SF=现货买入 \/ 永续卖出/).length).toBeGreaterThan(0);
    expect(screen.getAllByText(/info=仅记录，warning=普通告警，critical=强提醒/).length).toBeGreaterThan(0);
    expect(screen.getByText("综合开仓阈值")).toBeTruthy();
    expect(screen.getByText("资金费率条件开仓阈值")).toBeTruthy();
    expect(screen.getAllByText(/正资金费率会加分，逆风资金费率会扣分/).length).toBeGreaterThan(0);
    expect(screen.getByLabelText("SF 负资金费率不通知").getAttribute("aria-checked")).toBe("true");
    expect(screen.getByText(/卖出侧下一结算周期资金费率小于 0 时不通知/)).toBeTruthy();
    expect(screen.getAllByText(/同一机会需要连续满足多少轮才触发/).length).toBeGreaterThan(0);
    expect(screen.getAllByText(/同一机会触发后，多少秒内不重复发送/).length).toBeGreaterThan(0);
    expect(screen.getByText("包含标的")).toBeTruthy();
    expect(
      screen.getByText("排除标的直接继承实时机会页隐藏的黑名单，无需单独填写。")
    ).toBeTruthy();
    expect(screen.queryByLabelText("排除标的")).toBeNull();
    await userEvent.type(screen.getByLabelText("告警规则名称"), "FF 价差");
    await userEvent.clear(screen.getByLabelText("开仓阈值"));
    await userEvent.type(screen.getByLabelText("开仓阈值"), "0.5");
    await userEvent.click(screen.getByRole("button", { name: "新增规则" }));

    await waitFor(() => {
      expect(fetch).toHaveBeenCalledWith(
        expect.stringContaining("/alerts/rules"),
        expect.objectContaining({ method: "POST" })
      );
    });
    expect(
      vi.mocked(fetch).mock.calls.some(([, init]) => {
        return init?.method === "POST" && String(init.body).includes('"suppress_sf_negative_funding":true');
      })
    ).toBe(true);
    expect(
      vi.mocked(fetch).mock.calls.some(([, init]) =>
        init?.method === "POST" && String(init.body).includes('"favorable_funding_open_spread_pct":0.9')
      )
    ).toBe(true);
  }, 45000);

  it("defaults multi-exchange premium alerts to 2 percent and saves changes", async () => {
    render(<SettingsPage />);
    await userEvent.click(screen.getByRole("tab", { name: "风险参数" }));
    const threshold = await screen.findByLabelText("实时溢价指数绝对值阈值");
    await waitFor(() => expect(Number((threshold as HTMLInputElement).value)).toBe(2));
    expect(screen.getByLabelText("启用多交易所溢价告警").getAttribute("aria-checked")).toBe("true");
    await userEvent.clear(threshold);
    await userEvent.type(threshold, "3.5");
    await userEvent.click(screen.getByRole("button", { name: /保存风险参数/ }));
    await waitFor(() => expect(fetch).toHaveBeenCalledWith(
      expect.stringContaining("/settings/risk"),
      expect.objectContaining({ method: "PUT", body: expect.stringContaining('"multi_exchange_premium_threshold_pct":3.5') })
    ));
  }, 45000);

  it("edits an existing alert rule in place", async () => {
    render(<SettingsPage />);

    await userEvent.click(await screen.findByRole("button", { name: "编辑规则 Existing FF" }));

    expect(screen.getByText("编辑告警规则")).toBeTruthy();
    expect((screen.getByLabelText("告警规则名称") as HTMLInputElement).value).toBe("Existing FF");
    expect(screen.getByLabelText("SF 负资金费率不通知").getAttribute("aria-checked")).toBe("true");
    expect((screen.getByLabelText("资金费率条件开仓阈值") as HTMLInputElement).value).toBe("0.9");
    await waitFor(() => {
      expect((screen.getByLabelText("最低成交额 (K)") as HTMLInputElement).value).toBe("2500");
    });

    await userEvent.click(screen.getByLabelText("SF 负资金费率不通知"));
    const threshold = screen.getByLabelText("开仓阈值");
    await userEvent.clear(threshold);
    await userEvent.type(threshold, "1.1");
    const favorableThreshold = screen.getByLabelText("资金费率条件开仓阈值");
    await userEvent.clear(favorableThreshold);
    await userEvent.type(favorableThreshold, "0.85");
    await userEvent.click(screen.getByRole("button", { name: "保存修改" }));

    await waitFor(() => {
      expect(fetch).toHaveBeenCalledWith(
        expect.stringContaining("/alerts/rules/rule-existing"),
        expect.objectContaining({
          method: "PUT",
          body: expect.stringContaining('"min_open_spread_pct":1.1')
        })
      );
    });
    expect(
      vi.mocked(fetch).mock.calls.some(([, init]) => {
        return init?.method === "PUT" && String(init.body).includes('"exclude_symbols":["LEGACYUSDT"]');
      })
    ).toBe(true);
    expect(
      vi.mocked(fetch).mock.calls.some(([, init]) => {
        return init?.method === "PUT" && String(init.body).includes('"suppress_sf_negative_funding":false');
      })
    ).toBe(true);
    expect(
      vi.mocked(fetch).mock.calls.some(([, init]) =>
        init?.method === "PUT" && String(init.body).includes('"favorable_funding_open_spread_pct":0.85')
      )
    ).toBe(true);
    expect(screen.getByText("新增告警规则")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "保存修改" })).toBeNull();
  }, 45000);

  it("can disable the favorable funding spread threshold by clearing it", async () => {
    render(<SettingsPage />);
    await userEvent.click(await screen.findByRole("button", { name: "编辑规则 Existing FF" }));

    const favorableThreshold = screen.getByLabelText("资金费率条件开仓阈值");
    await userEvent.clear(favorableThreshold);
    await userEvent.click(screen.getByRole("button", { name: "保存修改" }));

    await waitFor(() => {
      expect(fetch).toHaveBeenCalledWith(
        expect.stringContaining("/alerts/rules/rule-existing"),
        expect.objectContaining({
          method: "PUT",
          body: expect.stringContaining('"favorable_funding_open_spread_pct":null')
        })
      );
    });
  }, 45000);

  it("quickly updates SF negative funding notifications from the rule list", async () => {
    render(<SettingsPage />);

    const quickSwitch = await screen.findByLabelText("设置 Existing FF 的 SF 负资金费率不通知");
    expect(quickSwitch.getAttribute("aria-checked")).toBe("true");

    await userEvent.click(quickSwitch);

    await waitFor(() => {
      expect(
        vi.mocked(fetch).mock.calls.some(([input, init]) => {
          return (
            String(input).includes("/alerts/rules/rule-existing") &&
            init?.method === "PUT" &&
            String(init.body).includes('"suppress_sf_negative_funding":false')
          );
        })
      ).toBe(true);
    });
    expect(quickSwitch.getAttribute("aria-checked")).toBe("false");
  }, 45000);

  it("saves global alert message template field choices", async () => {
    render(<SettingsPage />);

    expect(await screen.findByText("告警内容模板")).toBeTruthy();
    expect(screen.getByLabelText("只报告可建卡告警")).toBeTruthy();
    await userEvent.click(screen.getByText("详细", { selector: ".ant-segmented-item-label" }));
    await userEvent.click(screen.getByLabelText("资金费率"));
    await userEvent.click(screen.getByRole("button", { name: /保存告警模板/ }));

    await waitFor(() => {
      expect(fetch).toHaveBeenCalledWith(
        expect.stringContaining("/settings/alert-message-template"),
        expect.objectContaining({
          method: "PUT",
          body: expect.stringContaining('"format":"detailed"')
        })
      );
      expect(fetch).toHaveBeenCalledWith(
        expect.stringContaining("/settings/alert-message-template"),
        expect.objectContaining({
          method: "PUT",
          body: expect.stringContaining('"include_funding":false')
        })
      );
    });
    expect(
      vi.mocked(fetch).mock.calls.some(([, init]) => {
        return (
          init?.method === "PUT" &&
          String(init.body).includes('"suppress_when_card_conditions_fail":true')
        );
      })
    ).toBe(true);
    const preview = document.querySelector(".template-preview pre");
    expect(preview).not.toBeNull();
    expect(preview?.textContent).toContain("价差对：BTCUSDT | binance 合约 -> okx 合约");
    expect(preview?.textContent).not.toContain("资金费率差");
    expect(preview?.textContent).toContain("只报告可建卡告警");
  }, 45000);

  it("loads and saves Astro automation settings", async () => {
    render(<SettingsPage />);
    await userEvent.click(screen.getByRole("tab", { name: "Astro" }));

    expect(await screen.findByText("Astro 自动化")).toBeTruthy();
    expect(await screen.findByText(/Astro dry-run 当前开启/)).toBeTruthy();
    await userEvent.click(screen.getByLabelText("告警自动创建 Astro 卡片"));
    await userEvent.click(screen.getByLabelText("允许同名不同类型或路线卡片"));
    await userEvent.click(screen.getByRole("button", { name: /保存 Astro 自动化/ }));

    await waitFor(() => {
      expect(fetch).toHaveBeenCalledWith(
        expect.stringContaining("/settings/astro-automation"),
        expect.objectContaining({
          method: "PUT",
          body: expect.stringMatching(
            /"alert_auto_create":true.*"allow_same_name_variants":true/
          )
        })
      );
    });
  }, 45000);

  it("loads and saves Astro card defaults", async () => {
    render(<SettingsPage />);
    await userEvent.click(screen.getByRole("tab", { name: "Astro" }));

    expect(await screen.findByText("Astro 卡片默认参数")).toBeTruthy();
    expect(screen.getByText(/GC 路线使用 gc-aster、gc-lighter/)).toBeTruthy();
    const positionValueInput = (await screen.findAllByLabelText("仓位金额 USDT"))[0];
    await waitFor(() => {
      expect((positionValueInput as HTMLInputElement).value).toBe("25");
    });

    await userEvent.clear(positionValueInput);
    await userEvent.type(positionValueInput, "80");
    await userEvent.click(screen.getAllByLabelText("创建后允许开仓")[0]);
    expect((screen.getByRole("radio", { name: /^FR（首选/ }) as HTMLInputElement).checked).toBe(true);
    await userEvent.click(screen.getByRole("radio", { name: /^FF（传统/ }));
    await userEvent.click(screen.getByText("仅 GC"));
    await userEvent.click(screen.getByRole("button", { name: /保存 Astro 卡片默认参数/ }));
    await waitFor(() => expect(fetch).toHaveBeenCalledWith(expect.stringContaining("/settings/astro-card"),
      expect.objectContaining({ method: "PUT", body: expect.stringContaining('"futures_card_type":"FF"') })));

    await waitFor(() => {
      expect(fetch).toHaveBeenCalledWith(
        expect.stringContaining("/settings/astro-card"),
        expect.objectContaining({
          method: "PUT",
          body: expect.stringContaining('"max_trade_usdt":80')
        })
      );
    });
    expect(fetch).toHaveBeenCalledWith(
      expect.stringContaining("/settings/astro-card"),
      expect.objectContaining({
        method: "PUT",
        body: expect.stringContaining('"open_enabled":true')
      })
    );
    expect(fetch).toHaveBeenCalledWith(
      expect.stringContaining("/settings/astro-card"),
      expect.objectContaining({
        method: "PUT",
        body: expect.stringContaining('"card_variant":"gc"')
      })
    );
  }, 45000);

  it("loads and saves symbol aliases with risk settings", async () => {
    render(<SettingsPage />);
    await userEvent.click(screen.getByRole("tab", { name: "风险参数" }));

    expect(await screen.findByText("全局币名映射")).toBeTruthy();
    expect(screen.getByText("全部页面生效")).toBeTruthy();
    expect(await screen.findByDisplayValue("EDGEXUSDT")).toBeTruthy();
    expect(await screen.findByDisplayValue("EDGEUSDT")).toBeTruthy();
    expect(await screen.findByDisplayValue("ANTHUSDT")).toBeTruthy();
    expect(await screen.findByDisplayValue("ANTHROPICUSDT")).toBeTruthy();
    expect(await screen.findByDisplayValue("io")).toBeTruthy();

    await userEvent.click(screen.getByRole("button", { name: /保存风险参数/ }));

    await waitFor(() => {
      expect(fetch).toHaveBeenCalledWith(
        expect.stringContaining("/settings/risk"),
        expect.objectContaining({
          method: "PUT",
          body: expect.stringContaining(
            '"symbol_aliases":[{"exchange":"gate","symbol":"EDGEXUSDT","canonical_symbol":"EDGEUSDT","market_type":null,"dex":null,"price_multiplier":1},{"exchange":"hyperliquid","symbol":"ANTHUSDT","canonical_symbol":"ANTHROPICUSDT","market_type":"future","dex":"io","price_multiplier":1}]'
          )
        })
      );
    });
  }, 45000);

  it("uses saved risk volume as the default alert rule volume", async () => {
    const posts: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.includes("/settings/risk")) {
          return Response.json({
            min_volume_24h_usdt: 100000,
            stale_after_seconds: 30,
            huge_spread_pct: 10,
            wide_spread_pct: 3,
            mark_index_deviation_pct: 1,
            funding_against_pct: 0.01,
            ticker_collision_symbols: ["AIUSDT"],
            excluded_symbols: [],
            ignored_exchanges: []
          });
        }
        if (url.includes("/phone-alerts/rules")) {
          return Response.json([]);
        }
        if (url.includes("/alerts/rules") && init?.method === "POST") {
          posts.push(String(init.body));
          return Response.json(JSON.parse(String(init.body)));
        }
        if (url.includes("/phone-alerts/rules")) {
          return Response.json([]);
        }
        if (url.includes("/alerts/rules")) {
          return Response.json([]);
        }
        if (url.includes("/admin/service-control")) {
          return Response.json({
            enabled: true,
            environment: "development",
            message: null,
            services: ["frontend", "backend"],
            details: [
              { name: "frontend", available: true, container_name: "taoli1-frontend-1", state: "running" },
              { name: "backend", available: true, container_name: "taoli1-backend-1", state: "running" }
            ]
          });
        }
        return Response.json([]);
      })
    );

    render(<SettingsPage />);

    await userEvent.type(await screen.findByLabelText("告警规则名称"), "TRADOOR");
    await userEvent.click(screen.getByRole("button", { name: "新增规则" }));
    await userEvent.clear(await screen.findByLabelText("告警规则名称"));
    await userEvent.type(await screen.findByLabelText("告警规则名称"), "TRADOOR2");
    await userEvent.click(screen.getByRole("button", { name: "新增规则" }));

    await waitFor(() => {
      expect(posts).toHaveLength(2);
    });
    expect(posts.every((body) => body.includes('"min_volume_24h_usdt":100000'))).toBe(true);
  }, 45000);

  it("saves editable risk thresholds and converts K volume back to USDT", async () => {
    render(<SettingsPage />);
    await userEvent.click(screen.getByRole("tab", { name: "风险参数" }));

    const volumeInput = await screen.findByLabelText("低成交额阈值 (LOW_VOLUME)");
    await userEvent.clear(volumeInput);
    await userEvent.type(volumeInput, "2500");
    await userEvent.click(screen.getByRole("button", { name: /保存风险参数/ }));

    await waitFor(() => {
      expect(fetch).toHaveBeenCalledWith(
        expect.stringContaining("/settings/risk"),
        expect.objectContaining({
          method: "PUT",
          body: expect.stringContaining('"min_volume_24h_usdt":2500000')
        })
      );
    });
    expect(
      vi.mocked(fetch).mock.calls.some(([, init]) => {
        return init?.method === "PUT" && String(init.body).includes("min_volume_24h_k");
      })
    ).toBe(false);
  }, 45000);

  it("saves signal validity risk settings", async () => {
    render(<SettingsPage />);
    await userEvent.click(screen.getByRole("tab", { name: "风险参数" }));

    const slippageInput = await screen.findByLabelText(/Signal slippage buffer pct/);
    await userEvent.clear(slippageInput);
    await userEvent.type(slippageInput, "0.2");
    await userEvent.click(screen.getByRole("button", { name: /保存风险参数/ }));

    await waitFor(() => {
      expect(fetch).toHaveBeenCalledWith(
        expect.stringContaining("/settings/risk"),
        expect.objectContaining({
          method: "PUT",
          body: expect.stringContaining('"signal_slippage_buffer_pct":0.2')
        })
      );
    });
  }, 45000);

  it("shows signal strategy minimum notional default and saves it", async () => {
    render(<SettingsPage />);
    await userEvent.click(screen.getByRole("tab", { name: "风险参数" }));

    expect(await screen.findByText("信号策略")).toBeTruthy();
    expect(screen.getByText(/信号策略用于判断告警机会是否真的适合创建 Astro 卡片/)).toBeTruthy();
    expect(screen.getByText(/系统会在创建卡片前拉取两边交易所的多档 order book/)).toBeTruthy();
    expect(screen.getByText(/默认 1000 USDT/)).toBeTruthy();
    const minimumInput = await screen.findByLabelText("最小盘口验证金额 USDT (Minimum validation notional USDT)");
    const strategyNotes = await screen.findByLabelText("信号策略备注 / 后续自定义规则");
    expect((minimumInput as HTMLInputElement).value).toBe("1000");

    await userEvent.clear(minimumInput);
    await userEvent.type(minimumInput, "1500");
    await userEvent.type(strategyNotes, "Depth must survive the intended card size.");
    await userEvent.click(screen.getByRole("button", { name: /保存风险参数/ }));

    await waitFor(() => {
      expect(fetch).toHaveBeenCalledWith(
        expect.stringContaining("/settings/risk"),
        expect.objectContaining({
          method: "PUT",
          body: expect.stringContaining('"signal_validation_notional_usdt":1500')
        })
      );
    });
    expect(
      vi.mocked(fetch).mock.calls.some(([, init]) => {
        return (
          init?.method === "PUT" &&
          String(init.body).includes('"signal_strategy_notes":"Depth must survive the intended card size."')
        );
      })
    ).toBe(true);
  }, 45000);

  it("saves symbol blacklist and ignored exchanges in risk settings", async () => {
    render(<SettingsPage />);
    await userEvent.click(screen.getByRole("tab", { name: "风险参数" }));

    const blacklist = await screen.findByLabelText("黑名单标的");
    await userEvent.click(blacklist);
    await userEvent.type(blacklist, "BADUSDT");
    await userEvent.keyboard("{Enter}");

    const ignored = await screen.findByLabelText("忽略交易所");
    await userEvent.click(ignored);
    const gateOptions = screen.getAllByText("gate");
    await userEvent.click(gateOptions[gateOptions.length - 1]);

    await userEvent.click(screen.getByRole("button", { name: /保存风险参数/ }));

    await waitFor(() => {
      expect(fetch).toHaveBeenCalledWith(
        expect.stringContaining("/settings/risk"),
        expect.objectContaining({
          method: "PUT",
          body: expect.stringContaining('"excluded_symbols":["BADUSDT"]')
        })
      );
    });
    expect(
      vi.mocked(fetch).mock.calls.some(([, init]) => {
        return init?.method === "PUT" && String(init.body).includes('"ignored_exchanges":["gate"]');
      })
    ).toBe(true);
  }, 45000);

  it("shows service restart controls and queues selected service restart", async () => {
    const restartCalls: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.includes("/settings/risk")) {
          return Response.json({
            min_volume_24h_usdt: 1000000,
            stale_after_seconds: 30,
            huge_spread_pct: 10,
            wide_spread_pct: 3,
            mark_index_deviation_pct: 1,
            funding_against_pct: 0.01,
            ticker_collision_symbols: ["AIUSDT"],
            excluded_symbols: [],
            ignored_exchanges: []
          });
        }
        if (url.includes("/alerts/rules")) {
          return Response.json([]);
        }
        if (url.includes("/admin/service-control") && init?.method === "POST") {
          restartCalls.push(url);
          return Response.json({ service: "frontend", status: "queued", message: "restart queued" });
        }
        if (url.includes("/admin/service-control")) {
          return Response.json({
            enabled: true,
            environment: "development",
            message: null,
            services: ["frontend", "backend"],
            details: [
              { name: "frontend", available: true, container_name: "taoli1-frontend-1", state: "running" },
              { name: "backend", available: true, container_name: "taoli1-backend-1", state: "running" }
            ]
          });
        }
        return Response.json([]);
      })
    );

    render(<SettingsPage />);
    await userEvent.click(screen.getByRole("tab", { name: "访问与服务" }));

    await userEvent.click(await screen.findByRole("button", { name: "重启前端" }, { timeout: 10000 }));

    await waitFor(() => {
      expect(restartCalls.some((url) => url.includes("/admin/service-control/frontend/restart"))).toBe(true);
    });
    expect(screen.getByRole("button", { name: "重启后端" })).toBeTruthy();
    expect(screen.getByText(/taoli1-frontend-1/)).toBeTruthy();
  }, 45000);

  it("keeps unsaved rule and risk forms and rule validation across tab changes", async () => {
    render(<SettingsPage />);
    expect(screen.getAllByRole("tab").map((tab) => tab.textContent)).toEqual([
      "告警规则", "风险参数", "Astro", "访问与服务", "告警历史"
    ]);
    expect(screen.getByRole("tab", { name: "告警规则" }).getAttribute("aria-selected")).toBe("true");
    await screen.findByRole("button", { name: "编辑规则 Existing FF" });
    const ruleName = screen.getByLabelText("告警规则名称") as HTMLInputElement;
    fireEvent.change(ruleName, { target: { value: "Unsaved rule" } });
    const threshold = screen.getByLabelText("开仓阈值") as HTMLInputElement;
    await userEvent.clear(threshold);
    await userEvent.click(screen.getByRole("button", { name: "新增规则" }));
    await waitFor(() => expect(threshold.getAttribute("aria-invalid")).toBe("true"));

    await userEvent.click(screen.getByRole("tab", { name: "风险参数" }));
    const notes = screen.getByLabelText("信号策略备注 / 后续自定义规则") as HTMLTextAreaElement;
    fireEvent.change(notes, { target: { value: "Unsaved risk notes" } });
    await userEvent.click(screen.getByRole("tab", { name: "告警规则" }));
    expect(screen.getByLabelText("告警规则名称")).toBe(ruleName);
    expect(ruleName.value).toBe("Unsaved rule");
    expect(threshold.getAttribute("aria-invalid")).toBe("true");
    await userEvent.click(screen.getByRole("tab", { name: "风险参数" }));
    expect(screen.getByLabelText("信号策略备注 / 后续自定义规则")).toBe(notes);
    expect(notes.value).toBe("Unsaved risk notes");
    expect(vi.mocked(fetch).mock.calls.some(([, init]) => init?.method === "PUT" || init?.method === "POST")).toBe(false);
  }, 45000);

  it("keeps unsaved Astro inputs and login devices mounted across tab changes", async () => {
    render(<SettingsPage />);
    await screen.findByRole("button", { name: "编辑规则 Existing FF" });
    await userEvent.click(screen.getByRole("tab", { name: "Astro" }));
    const automation = screen.getByLabelText("告警自动创建 Astro 卡片");
    await userEvent.click(automation);
    const cardAmount = screen.getByLabelText("仓位金额 USDT") as HTMLInputElement;
    fireEvent.change(cardAmount, { target: { value: "80" } });
    await userEvent.click(screen.getByRole("tab", { name: "访问与服务" }));
    const devices = screen.getByRole("region", { name: "登录设备" });
    expect(screen.queryByPlaceholderText("Dashboard Password")).toBeNull();
    await userEvent.click(screen.getByRole("tab", { name: "Astro" }));
    expect(automation.getAttribute("aria-checked")).toBe("true");
    expect(screen.getByLabelText("仓位金额 USDT")).toBe(cardAmount);
    expect(cardAmount.value).toBe("80");
    await userEvent.click(screen.getByRole("tab", { name: "访问与服务" }));
    expect(screen.getByRole("region", { name: "登录设备" })).toBe(devices);
    expect(window.localStorage.getItem("dashboard_password")).toBeNull();
    expect(vi.mocked(fetch).mock.calls.some(([, init]) => init?.method === "PUT" || init?.method === "POST")).toBe(false);
  }, 45000);

  it("requests alert history only on activation and keeps its panel mounted", async () => {
    render(<SettingsPage />);
    await screen.findByRole("button", { name: "编辑规则 Existing FF" });
    const historyRequests = () => vi.mocked(fetch).mock.calls.filter(([input]) => String(input).includes("/alerts/events"));
    expect(historyRequests()).toHaveLength(0);
    expect(screen.queryByText("正差价正费率实盘实验")).toBeNull();
    expect(vi.mocked(fetch).mock.calls.some(([input]) => String(input).includes("/settings/live-pilot"))).toBe(false);

    await userEvent.click(screen.getByRole("tab", { name: "告警历史" }));
    await waitFor(() => expect(historyRequests()).toHaveLength(1));
    const testButton = await screen.findByRole("button", { name: /测试告警/ });
    await userEvent.click(screen.getByRole("tab", { name: "告警规则" }));
    expect(testButton.isConnected).toBe(true);
    expect(historyRequests()).toHaveLength(1);
    await userEvent.click(screen.getByRole("tab", { name: "告警历史" }));
    await waitFor(() => expect(historyRequests()).toHaveLength(2));
    expect(await screen.findByRole("button", { name: /测试告警/ })).toBe(testButton);
  }, 45000);

  it("restores the saved tab and persists a new selection", async () => {
    window.localStorage.setItem("settings-active-tab", "risk");
    render(<SettingsPage />);
    expect(screen.getByRole("tab", { name: "风险参数" }).getAttribute("aria-selected")).toBe("true");
    await userEvent.click(screen.getByRole("tab", { name: "Astro" }));
    expect(window.localStorage.getItem("settings-active-tab")).toBe("astro");
  });

  it("falls back to alert rules for an unknown saved tab", async () => {
    window.localStorage.setItem("settings-active-tab", "retired-tab");
    render(<SettingsPage />);
    expect(screen.getByRole("tab", { name: "告警规则" }).getAttribute("aria-selected")).toBe("true");
    await screen.findByRole("button", { name: "编辑规则 Existing FF" });
  });

  it("shares switchboard risk fields with the existing form while preserving unsaved edits", async () => {
    window.localStorage.setItem("settings-active-tab", "risk");
    render(<SettingsPage />);
    const board = screen.getByRole("region", { name: "告警总开关" });
    await waitFor(() => expect(within(board).getByRole("switch", { name: "大价差提醒" }).hasAttribute("disabled")).toBe(false));
    const notes = screen.getByLabelText("信号策略备注 / 后续自定义规则") as HTMLTextAreaElement;
    fireEvent.change(notes, { target: { value: "保留未保存编辑" } });
    const baseFetch = vi.mocked(fetch).getMockImplementation()!;
    let latestRisk: Record<string, unknown>;
    vi.mocked(fetch).mockImplementation(async (input, init) => {
      const response = await baseFetch(input, init);
      if (String(input).includes("/settings/risk") && init?.method !== "PUT") {
        latestRisk = { ...await response.json(), excluded_symbols: ["FRESHUSDT"] };
        return Response.json(latestRisk);
      }
      return response;
    });
    fireEvent.click(within(board).getByRole("switch", { name: "大价差提醒" }));
    await waitFor(() => {
      const call = vi.mocked(fetch).mock.calls.find(([input, init]) => String(input).includes("/settings/risk") && init?.method === "PUT");
      expect(call).toBeTruthy();
      expect(JSON.parse(String(call?.[1]?.body))).toEqual({ ...latestRisk, big_spread_alert_enabled: false });
    });
    expect(screen.getByLabelText("启用大价差提醒").getAttribute("aria-checked")).toBe("false");
    expect(notes.value).toBe("保留未保存编辑");
    fireEvent.click(screen.getByLabelText("启用大价差提醒"));
    await waitFor(() => expect(within(board).getByRole("switch", { name: "大价差提醒" }).getAttribute("aria-checked")).toBe("true"));
    fireEvent.click(within(board).getByRole("button", { name: "普通告警规则去设置" }));
    expect(screen.getByRole("tab", { name: "告警规则" }).getAttribute("aria-selected")).toBe("true");
    expect(within(board).getByText("已启用 1 / 共 1 条")).toBeTruthy();
  }, 45000);

  it("rolls the switchboard and risk form back when the shared API rejects a toggle", async () => {
    window.localStorage.setItem("settings-active-tab", "risk");
    const baseFetch = vi.mocked(fetch).getMockImplementation()!;
    vi.mocked(fetch).mockImplementation(async (input, init) => {
      if (String(input).includes("/settings/risk") && init?.method === "PUT") {
        return Response.json({ detail: "保存测试失败" }, { status: 503 });
      }
      return baseFetch(input, init);
    });
    render(<SettingsPage />);
    const board = screen.getByRole("region", { name: "告警总开关" });
    const toggle = within(board).getByRole("switch", { name: "大价差提醒" });
    await waitFor(() => expect(toggle.hasAttribute("disabled")).toBe(false));
    fireEvent.click(toggle);
    expect(await within(board).findByText(/保存失败：.*保存测试失败/)).toBeTruthy();
    expect(toggle.getAttribute("aria-checked")).toBe("true");
    expect(screen.getByLabelText("启用大价差提醒").getAttribute("aria-checked")).toBe("true");
  }, 45000);

  it("allows tab changes when localStorage reads and writes throw", async () => {
    const read = vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => { throw new Error("storage blocked"); });
    const write = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => { throw new Error("storage blocked"); });
    try {
      render(<SettingsPage />);
      expect(screen.getByRole("tab", { name: "告警规则" }).getAttribute("aria-selected")).toBe("true");
      await userEvent.click(screen.getByRole("tab", { name: "风险参数" }));
      expect(screen.getByRole("tab", { name: "风险参数" }).getAttribute("aria-selected")).toBe("true");
    } finally {
      read.mockRestore();
      write.mockRestore();
    }
  });
});
