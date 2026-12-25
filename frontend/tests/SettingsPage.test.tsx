import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { SettingsPage } from "../src/pages/SettingsPage";
import { setupSettingsPageFetchMock } from "./settingsPageFixture";

describe("SettingsPage", { timeout: 45000 }, () => {
  beforeEach(setupSettingsPageFetchMock);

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
