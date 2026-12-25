import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { SettingsPage } from "../src/pages/SettingsPage";
import { setupSettingsPageFetchMock } from "./settingsPageFixture";

describe("SettingsPage (rules & risk forms)", { timeout: 45000 }, () => {
  beforeEach(setupSettingsPageFetchMock);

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
});
