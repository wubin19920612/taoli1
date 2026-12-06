import { Alert, Button, Descriptions, Drawer, Space, Tag, Typography } from "antd";
import { useCallback, useEffect, useRef, useState, type CSSProperties, type ReactNode } from "react";
import type { OptionsPutExpiryKind } from "../../api/optionsPut";
import {
  getOptionsRadarDepth,
  type RadarDepthLevel,
  type RadarDepthResponse,
  type SettlementType,
  type Side
} from "../../api/optionsRadar";
import {
  expiryTypeLabels,
  formatOptionNumber,
  formatOptionQty,
  formatOptionTime,
  formatOptionVolatility
} from "../optionsPut/OptionsPutRecommendations";

export interface RadarDepthSummaryItem {
  key: string;
  label: string;
  value: ReactNode;
}

export interface RadarDepthSection {
  title: string;
  items: RadarDepthSummaryItem[];
}

export interface RadarDepthTarget {
  exchange: string;
  underlying: string;
  symbol: string;
  side: Side;
  orderSide: "sell" | "buy";
  orderQty?: number | null;
  settlementNotice?: string;
  expiryDate?: string;
  expiryType?: OptionsPutExpiryKind;
  dteDays?: number;
  unit?: number;
  quoteCurrency?: string;
  settleCurrency?: string;
  settlementType?: SettlementType;
  sections?: RadarDepthSection[];
  autoLoadDepth?: boolean;
}

function exchangeDisplayName(exchange: string): string {
  const normalized = exchange.toLowerCase();
  if (normalized === "binance") return "Binance";
  if (normalized === "okx") return "OKX";
  return exchange.toUpperCase();
}

function BookSideTable({
  title,
  levels,
  quoteCurrency,
  underlying,
  showNative,
  highlighted
}: {
  title: string;
  levels: RadarDepthLevel[];
  quoteCurrency: string;
  underlying: string;
  showNative: boolean;
  highlighted: boolean;
}) {
  return (
    <table
      aria-label={title}
      className={`options-put-book${highlighted ? " options-radar-book-active" : ""}`}
    >
      <caption>
        <span>{title}</span>
        {highlighted && <Tag className="options-put-signal options-radar-book-tag" aria-hidden="true">扫盘方向</Tag>}
      </caption>
      <thead>
        <tr>
          <th scope="col">档位</th>
          <th scope="col">{showNative ? "折算价（≈ USD）" : "价格（USD）"}</th>
          {showNative && <th scope="col">原生价（{quoteCurrency}）</th>}
          <th scope="col">张数</th>
          <th scope="col">覆盖（{underlying}）</th>
        </tr>
      </thead>
      <tbody>
        {levels.length ? levels.map((level, index) => (
          <tr key={index}>
            <th scope="row">{index + 1}</th>
            <td>{formatOptionNumber(level.price_usd, 12)}</td>
            {showNative && <td>{formatOptionNumber(level.native_price, 6)}</td>}
            <td>{formatOptionNumber(level.qty, 12)}</td>
            <td>{formatOptionNumber(level.covered_underlying_qty, 6)}</td>
          </tr>
        )) : (
          <tr>
            <td colSpan={showNative ? 5 : 4}>暂无挂单</td>
          </tr>
        )}
      </tbody>
    </table>
  );
}

function DepthContent({ target }: { target: RadarDepthTarget }) {
  const [book, setBook] = useState<RadarDepthResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const request = useRef<AbortController | null>(null);

  const loadBook = useCallback(async () => {
    request.current?.abort();
    const controller = new AbortController();
    request.current = controller;
    setLoading(true);
    setError(null);
    try {
      const orderQty = target.orderQty != null && target.orderQty > 0 ? target.orderQty : undefined;
      const data = await getOptionsRadarDepth({
        exchange: target.exchange,
        underlying: target.underlying,
        symbol: target.symbol,
        limit: 10,
        order_side: target.orderSide,
        order_qty: orderQty
      }, controller.signal);
      if (!controller.signal.aborted) setBook(data);
    } catch (cause) {
      if (!controller.signal.aborted) {
        setError(cause instanceof Error ? cause.message : "盘口查询失败");
      }
    } finally {
      if (request.current === controller) {
        request.current = null;
        setLoading(false);
      }
    }
  }, [target.exchange, target.orderQty, target.orderSide, target.symbol, target.underlying]);

  useEffect(() => {
    if (target.autoLoadDepth) {
      void loadBook();
    }
    return () => {
      if (request.current) {
        request.current.abort();
        request.current = null;
        setLoading(false);
      }
    };
  }, [loadBook, target.autoLoadDepth]);

  const effectiveUnit = book?.unit ?? target.unit;
  const effectiveQuoteCurrency = book?.quote_currency ?? target.quoteCurrency ?? (target.exchange.toLowerCase() === "okx" ? target.underlying : "USDT");
  const effectiveSettlementType = book?.settlement_type ?? target.settlementType ?? (target.exchange.toLowerCase() === "okx" ? "inverse" : "linear");
  const isInverse = effectiveSettlementType === "inverse" || effectiveQuoteCurrency !== "USDT";
  const effectiveNotice = target.settlementNotice || book?.settlement_notice || (
    isInverse
      ? `OKX 币本位反向结算：按 ${effectiveQuoteCurrency} 报价与结算，USD 价格按当前指数价折算。`
      : "USDT 现金结算：北京时间到期日 15:30 开始结算价取样，16:00 到期，行权费率 0.015%（上限为内在价值的 10%），扫描收益仅计开仓手续费。"
  );

  const activeLevels = book ? (book.order_side === "sell" ? book.bids : book.asks) : [];
  const topLabel = target.orderSide === "sell" ? "买一" : "卖一";
  const topCoverage = book?.order_qty != null && book.order_qty > 0
    ? Math.min((activeLevels[0]?.qty ?? 0) / book.order_qty, 1)
    : null;
  const topFillStatus = book?.fillable_at_top === true
    ? `可全部顶档成交（${topLabel}）`
    : book?.fillable_at_top === false
      ? `${topLabel}不足`
      : "未知";

  const summaryItems = book ? [
    {
      key: "order-qty",
      label: book.order_side === "sell" ? "模拟卖出张数" : "模拟买入张数",
      children: book.order_qty == null ? "—" : `${formatOptionQty(book.order_qty)} 张`
    },
    {
      key: "covered-qty",
      label: `预计覆盖币数（${book.underlying}）`,
      children: book.covered_underlying_qty == null
        ? "—"
        : `${formatOptionNumber(book.covered_underlying_qty, 6)} ${book.underlying}`
    },
    {
      key: "top-coverage",
      label: `${topLabel}覆盖率`,
      children: topCoverage == null
        ? topFillStatus
        : `${formatOptionVolatility(topCoverage)} · ${topFillStatus}`
    },
    {
      key: "total-coverage",
      label: "10 档覆盖率",
      children: formatOptionVolatility(book.depth_coverage_ratio)
    },
    {
      key: "filled",
      label: "已成交 / 剩余张数",
      children: book.filled_qty == null && book.remaining_qty == null
        ? "—"
        : `${formatOptionNumber(book.filled_qty, 12)} / ${formatOptionNumber(book.remaining_qty, 12)}`
    },
    {
      key: "vwap-usd",
      label: isInverse ? "预计扫盘 VWAP（≈ USD）" : "预计扫盘 VWAP（USD）",
      children: formatOptionNumber(book.estimated_fill_vwap_usd, 12)
    },
    ...(isInverse ? [{
      key: "vwap-native",
      label: `预计扫盘 VWAP（${effectiveQuoteCurrency}）`,
      children: formatOptionNumber(book.estimated_fill_vwap_native, 8)
    }] : [])
  ] : [];

  return (
    <div className="options-put-pane">
      <Space wrap>
        <Tag className="options-put-signal">{exchangeDisplayName(target.exchange)}</Tag>
        <Tag>{target.side === "PUT" ? "看跌 Put" : "看涨 Call"}</Tag>
        <Tag>{target.orderSide === "sell" ? "卖方视角 · 扫买盘" : "买方视角 · 扫卖盘"}</Tag>
        {target.expiryType && <Tag>{expiryTypeLabels[target.expiryType]}</Tag>}
        {target.expiryDate && (
          <Typography.Text>
            {target.expiryDate} 到期
            {target.dteDays != null && ` · 剩余 ${formatOptionNumber(target.dteDays)} 天`}
          </Typography.Text>
        )}
        {effectiveUnit != null && (
          <Typography.Text type="secondary">
            每张乘数 {formatOptionNumber(effectiveUnit, 12)} {target.underlying}
          </Typography.Text>
        )}
      </Space>

      {effectiveNotice && (
        <Alert
          type="warning"
          showIcon
          message={isInverse ? "OKX 币本位反向结算提示" : "USDT 现金结算与交易口径"}
          description={effectiveNotice}
        />
      )}

      {target.sections?.map((section) => (
        <Descriptions
          key={section.title}
          title={section.title}
          size="small"
          bordered
          column={2}
          items={section.items.map((item) => ({
            key: item.key,
            label: item.label,
            children: item.value
          }))}
        />
      ))}

      <section className="options-put-pane" aria-label="盘口深度">
        <div className="options-put-pane-toolbar">
          <Typography.Title level={5}>10 档盘口</Typography.Title>
          <Button onClick={() => void loadBook()} loading={loading}>
            {book ? "刷新 10 档盘口" : "查看 10 档盘口"}
          </Button>
        </div>
        {error && <Alert showIcon type="error" message={error} />}
        {target.orderQty != null && target.orderQty <= 0 && (
          <Typography.Text type="secondary">
            当前可交易 0 张（当前可{target.orderSide === "sell" ? "卖" : "买"} 0 张），可查看盘口挂单。
          </Typography.Text>
        )}
        {book && (
          <>
            <Typography.Text type="secondary">
              盘口快照 {formatOptionTime(book.as_of_ms)}（北京时间） · 指数 {formatOptionNumber(book.index_price)} {isInverse ? "USD" : "USDT"}
            </Typography.Text>
            {!!book.notes.length && (
              <ul className="options-put-notes">
                {book.notes.map((note, index) => <li key={index}>{note}</li>)}
              </ul>
            )}
            <Descriptions size="small" bordered column={2} items={summaryItems} />
            <div className="options-put-books">
              <BookSideTable
                title="买盘"
                levels={book.bids}
                quoteCurrency={effectiveQuoteCurrency}
                underlying={book.underlying}
                showNative={isInverse}
                highlighted={book.order_side === "sell"}
              />
              <BookSideTable
                title="卖盘"
                levels={book.asks}
                quoteCurrency={effectiveQuoteCurrency}
                underlying={book.underlying}
                showNative={isInverse}
                highlighted={book.order_side === "buy"}
              />
            </div>
          </>
        )}
      </section>
    </div>
  );
}

export function RadarDepthDrawer({
  target,
  palette,
  onClose
}: {
  target: RadarDepthTarget | null;
  palette?: CSSProperties;
  onClose: () => void;
}) {
  const instanceKey = target
    ? `${target.exchange}|${target.underlying}|${target.symbol}|${target.orderSide}|${target.orderQty ?? ""}|${target.autoLoadDepth ? "1" : "0"}`
    : "closed";

  return (
    <Drawer
      open={Boolean(target)}
      title={target?.symbol ?? "合约详情与盘口"}
      width="min(800px, 100vw)"
      rootClassName="options-radar-depth-drawer"
      rootStyle={palette}
      styles={palette ? { wrapper: palette, content: palette } : undefined}
      onClose={onClose}
    >
      {target && <DepthContent key={instanceKey} target={target} />}
    </Drawer>
  );
}
