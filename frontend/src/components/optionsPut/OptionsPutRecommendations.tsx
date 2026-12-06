import { Button, Card, Tag, Tooltip, Typography } from "antd";
import type { OptionsPutExpiryKind, PutContract, Recommendation } from "../../api/optionsPut";

const profiles = [
  { key: "conservative", label: "稳健收租" },
  { key: "balanced", label: "均衡接货" },
  { key: "aggressive", label: "积极高息" }
] as const;

const scoreLabels = {
  yield: "收益",
  safety: "安全",
  vol: "波动率溢价",
  liquidity: "流动性",
  expiry: "到期日"
};

export const expiryTypeLabels: Record<OptionsPutExpiryKind, string> = {
  daily: "日度",
  weekly: "周五周度",
  monthly: "月底",
  quarterly: "季度"
};

export function formatOptionNumber(value: number | null | undefined, digits = 2, fixed = false): string {
  if (value == null || !Number.isFinite(value)) return "—";
  return value.toLocaleString("zh-CN", {
    minimumFractionDigits: fixed ? digits : 0,
    maximumFractionDigits: digits
  });
}

export function formatOptionQty(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return "—";
  return value.toLocaleString("zh-CN", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 12
  });
}

export function formatOptionPercent(value: number | null | undefined, digits = 2): string {
  return value == null ? "—" : `${formatOptionNumber(value, digits)}%`;
}

export function formatOptionVolatility(value: number | null | undefined): string {
  return value == null ? "—" : formatOptionPercent(value * 100);
}

export function formatOptionPoints(value: number | null | undefined): string {
  if (value == null) return "—";
  return `${value > 0 ? "+" : ""}${formatOptionNumber(value * 100)} 个百分点`;
}

export function formatOptionTime(timestamp: number): string {
  return new Date(timestamp).toLocaleString("zh-CN", {
    timeZone: "Asia/Shanghai",
    hour12: false,
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit"
  });
}

export function OptionsPutRecommendations({
  recommendations,
  onSelect
}: {
  recommendations: Record<string, Recommendation>;
  onSelect: (contract: PutContract) => void;
}) {
  return (
    <section aria-label="三档推荐" className="options-put-recommendations">
      {profiles.map(({ key, label }) => {
        const recommendation = recommendations[key];
        const hit = recommendation?.contract;
        const contract = hit ?? recommendation?.fallback_contract;
        const metrics = contract && [
          ["净年化", formatOptionPercent(contract.net_apr_pct)],
          ["实得日薪（USDT）", formatOptionNumber(contract.capital_daily_yield_usdt)],
          ["净接货成本（USDT）", formatOptionNumber(contract.net_breakeven)],
          ["安全垫", formatOptionPercent(contract.safety_cushion_pct)],
          ["可卖张数", formatOptionQty(contract.sell_qty)],
          ["建议限价单（USDT）", formatOptionNumber(contract.suggested_limit_price, 12)]
        ];
        return (
          <Card
            size="small"
            key={key}
            title={label}
            extra={hit ? <Tag className="options-put-signal">命中</Tag> : <Tag>无命中</Tag>}
          >
            {contract && metrics && (
              <>
                <div className="options-put-recommendation-contract">
                  <Button type="link" size="small" onClick={() => onSelect(contract)}>
                    {!hit && "回退 · "}{contract.symbol}
                  </Button>
                  <Tooltip
                    trigger={["hover", "focus"]}
                    title={Object.entries(scoreLabels).map(([scoreKey, name]) => (
                      <div key={scoreKey}>{name} {formatOptionNumber(contract.score_components[scoreKey])} / 100</div>
                    ))}
                  >
                    <Button type="default" size="small" aria-label={`${label}评分拆解`}>
                      {formatOptionNumber(contract.score, 1)} 分
                    </Button>
                  </Tooltip>
                </div>
                <dl className="options-put-metrics">
                  {metrics.map(([name, value]) => (
                    <div key={name}><dt>{name}</dt><dd>{value}</dd></div>
                  ))}
                </dl>
              </>
            )}
            <Typography.Text type="secondary">{recommendation?.note ?? "暂无推荐数据"}</Typography.Text>
          </Card>
        );
      })}
    </section>
  );
}
