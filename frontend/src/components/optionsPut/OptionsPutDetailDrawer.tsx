import { Alert, Button, Descriptions, Drawer, Space, Tag, Typography } from "antd";
import { useEffect, useRef, useState } from "react";
import {
  getOptionsPutDepth,
  type OptionsOrderBookResponse,
  type OptionsPutScanResponse,
  type PutContract
} from "../../api/optionsPut";
import {
  expiryTypeLabels,
  formatOptionNumber,
  formatOptionPercent,
  formatOptionPoints,
  formatOptionQty,
  formatOptionTime,
  formatOptionVolatility
} from "./OptionsPutRecommendations";

function BookSide({ title, levels }: { title: string; levels: OptionsOrderBookResponse["bids"] }) {
  return (
    <table className="options-put-book">
      <caption>{title}</caption>
      <thead><tr><th scope="col">档位</th><th scope="col">价格（USDT）</th><th scope="col">数量（张）</th></tr></thead>
      <tbody>
        {levels.length ? levels.map(([price, quantity], index) => (
          <tr key={index}>
            <th scope="row">{index + 1}</th>
            <td>{formatOptionNumber(price, 12)}</td>
            <td>{formatOptionNumber(quantity, 12)}</td>
          </tr>
        )) : <tr><td colSpan={3}>暂无挂单</td></tr>}
      </tbody>
    </table>
  );
}

function DepthPanel({ exchange, underlying, symbol, sellQty }: {
  exchange: string;
  underlying: string;
  symbol: string;
  sellQty: number;
}) {
  const [book, setBook] = useState<OptionsOrderBookResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const request = useRef<AbortController | null>(null);
  useEffect(() => () => request.current?.abort(), []);

  async function loadBook() {
    request.current?.abort();
    const controller = new AbortController();
    request.current = controller;
    setLoading(true);
    setError(null);
    try {
      const data = await getOptionsPutDepth({
        exchange, underlying, symbol, limit: 10, sell_qty: sellQty > 0 ? sellQty : undefined
      }, controller.signal);
      if (!controller.signal.aborted) setBook(data);
    } catch (cause) {
      if (!controller.signal.aborted) setError(cause instanceof Error ? cause.message : "盘口查询失败");
    } finally {
      if (!controller.signal.aborted) setLoading(false);
    }
  }

  const bid1Coverage = book?.sell_qty && book.sell_qty > 0
    ? Math.min((book.bids[0]?.[1] ?? 0) / book.sell_qty, 1)
    : null;
  return (
    <section className="options-put-pane" aria-label="盘口深度">
      <div className="options-put-pane-toolbar">
        <Typography.Title level={5}>10 档盘口</Typography.Title>
        <Button onClick={() => void loadBook()} loading={loading}>
          {book ? "刷新 10 档盘口" : "查看 10 档盘口"}
        </Button>
      </div>
      {error && <Alert showIcon type="error" message={error} />}
      {sellQty <= 0 && <Typography.Text type="secondary">当前资金可卖 0 张，可查看盘口挂单。</Typography.Text>}
      {book && (
        <>
          <Typography.Text type="secondary">盘口快照 {formatOptionTime(book.as_of_ms)}（北京时间）</Typography.Text>
          <Descriptions size="small" bordered column={2} items={[
            { key: "order-qty", label: "模拟卖出张数", children: formatOptionQty(book.sell_qty) },
            {
              key: "bid1-coverage", label: "买一覆盖率",
              children: bid1Coverage == null ? "—" : `${formatOptionVolatility(bid1Coverage)} · ${book.fillable_at_bid1 ? "可全部在买一成交" : "买一不足"}`
            },
            { key: "total-coverage", label: "10 档覆盖率", children: formatOptionVolatility(book.depth_coverage_ratio) },
            { key: "filled", label: "预计成交张数", children: formatOptionNumber(book.filled_qty, 12) },
            { key: "vwap", label: "预计扫盘 VWAP（USDT）", children: formatOptionNumber(book.estimated_fill_vwap, 12) }
          ]} />
          <div className="options-put-books">
            <BookSide title="买盘" levels={book.bids} />
            <BookSide title="卖盘" levels={book.asks} />
          </div>
        </>
      )}
    </section>
  );
}

export function OptionsPutDetailDrawer({ contract, scan, feeRate, feeCap, onClose }: {
  contract: PutContract | null;
  scan: OptionsPutScanResponse | null;
  feeRate: number;
  feeCap: number;
  onClose: () => void;
}) {
  const nominalFee = scan && contract && contract.premium != null
    ? feeRate * scan.index_price * contract.unit : null;
  const capFee = contract?.premium != null ? feeCap * contract.premium * contract.unit : null;

  return (
    <Drawer
      open={!!contract && !!scan}
      title={contract?.symbol ?? "合约详情"}
      width="min(760px, 100vw)"
      onClose={onClose}
    >
      {contract && scan && (
        <div className="options-put-pane">
          <Space wrap>
            <Tag>{expiryTypeLabels[contract.expiry_type]}</Tag>
            <Typography.Text>{contract.expiry_date} 到期 · 剩余 {formatOptionNumber(contract.dte_days)} 天</Typography.Text>
            <Typography.Text type="secondary">每张乘数 {formatOptionNumber(contract.unit, 12)} {scan.underlying}</Typography.Text>
          </Space>
          <Alert
            type="warning" showIcon
            message="USDT 现金结算与到期接货"
            description="北京时间到期日 15:30 开始结算价取样，16:00 到期。实值 Put 以 USDT 结算价差，如计划接货，需要另行买入现货。行权费率 0.015%，上限为期权内在价值的 10%，扫描收益仅扣交易手续费。"
          />
          <Descriptions title="报价与收益" size="small" bordered column={2} items={[
            { key: "bid", label: "买一 / 卖一", children: `${formatOptionNumber(contract.bid, 12)} / ${formatOptionNumber(contract.ask, 12)}` },
            { key: "mark", label: "中间价 / 标记价", children: `${formatOptionNumber(contract.mid, 12)} / ${formatOptionNumber(contract.mark, 12)}` },
            { key: "limit", label: "建议限价（USDT）", children: formatOptionNumber(contract.suggested_limit_price, 12) },
            { key: "premium", label: "所选口径权利金（USDT）", children: formatOptionNumber(contract.premium, 12) },
            { key: "breakeven", label: "净接货成本（USDT）", children: formatOptionNumber(contract.net_breakeven) },
            { key: "safety", label: "安全垫", children: formatOptionPercent(contract.safety_cushion_pct) },
            { key: "roi", label: "净年化", children: formatOptionPercent(contract.net_apr_pct) },
            { key: "qty", label: "可卖张数", children: formatOptionQty(contract.sell_qty) }
          ]} />
          <Descriptions title="Greeks 与波动率" size="small" bordered column={2} items={[
            { key: "delta", label: "Delta", children: formatOptionNumber(contract.delta, 8) },
            { key: "theta", label: "Theta", children: formatOptionNumber(contract.theta, 8) },
            { key: "gamma", label: "Gamma", children: formatOptionNumber(contract.gamma, 8) },
            { key: "vega", label: "Vega", children: formatOptionNumber(contract.vega, 8) },
            { key: "mark-iv", label: "标记 IV", children: formatOptionVolatility(contract.mark_iv) },
            { key: "atm-iv", label: "同到期 ATM IV", children: formatOptionVolatility(contract.atm_iv) },
            { key: "bid-iv", label: "买一 IV", children: formatOptionVolatility(contract.bid_iv) },
            { key: "ask-iv", label: "卖一 IV", children: formatOptionVolatility(contract.ask_iv) },
            { key: "skew", label: "Skew", children: formatOptionPoints(contract.skew_abs) },
            { key: "bid-skew", label: "买一 Skew", children: formatOptionPoints(contract.bid_skew_abs) },
            { key: "skew-ratio", label: "标记 IV / ATM IV", children: formatOptionNumber(contract.skew_ratio, 4) },
            { key: "term", label: "期限利差（相对 30D）", children: formatOptionPoints(contract.term_spread_vs_30d) }
          ]} />
          <Descriptions title="交易手续费 · 每张" size="small" bordered column={2} items={[
            { key: "fee-rate", label: "费率", children: formatOptionPercent(feeRate * 100, 10) },
            { key: "fee-nominal", label: "按指数价计算（USDT）", children: formatOptionNumber(nominalFee, 12) },
            { key: "fee-cap", label: `权利金的 ${formatOptionPercent(feeCap * 100, 10)} 上限（USDT）`, children: formatOptionNumber(capFee, 12) },
            { key: "fee", label: "实际计入（USDT）", children: formatOptionNumber(contract.fee_per_contract, 12) },
            { key: "fee-cap-applied", label: "手续费触顶", children: contract.fee_cap_applied == null ? "—" : contract.fee_cap_applied ? "是" : "否" },
            { key: "fee-drag", label: "扣费占权利金", children: formatOptionPercent(contract.fee_drag_pct) }
          ]} />
          <DepthPanel
            key={`${scan.exchange}|${scan.underlying}|${contract.symbol}|${contract.sell_qty}`}
            exchange={scan.exchange}
            underlying={scan.underlying}
            symbol={contract.symbol}
            sellQty={contract.sell_qty}
          />
        </div>
      )}
    </Drawer>
  );
}
