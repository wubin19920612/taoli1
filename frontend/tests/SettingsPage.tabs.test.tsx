import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { SettingsPage } from "../src/pages/SettingsPage";
import { setupSettingsPageFetchMock } from "./settingsPageFixture";

describe("SettingsPage (astro, tabs & service control)", { timeout: 45000 }, () => {
  beforeEach(setupSettingsPageFetchMock);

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
});
