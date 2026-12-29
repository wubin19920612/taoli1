import type {
  HyperliquidDexMarket,
  MarketType,
  PairCompareLayout,
  PairCompareScale,
  PairSpreadCompareItemPayload,
  PairSpreadPreset,
  PairSpreadQueryResult,
} from "../../api/types";

export const MIN_COMPARE_ITEMS = 2;
export const MAX_COMPARE_ITEMS = 6;
export const MAX_COMPARE_GROUPS = 24;
export const MAX_COMPARE_HOURS = 2160;
export const MAX_CONCURRENT_COMPARE_QUERIES = 3;

export const SUPPORTED_COMPARE_EXCHANGES: readonly string[] = [
  "binance",
  "binance_alpha",
  "okx",
  "bybit",
  "gate",
  "bitget",
  "aster",
  "hyperliquid",
  "lighter",
  "rh-lighter",
  "arcus",
];

export const COMPARE_EXCHANGE_LABELS: Record<string, string> = {
  binance: "Binance",
  binance_alpha: "BN Alpha",
  okx: "OKX",
  bybit: "Bybit",
  gate: "Gate",
  bitget: "Bitget",
  aster: "Aster",
  hyperliquid: "Hyperliquid",
  lighter: "Lighter",
  "rh-lighter": "RH Lighter",
  arcus: "Arcus",
};

export const COMPARE_EXCHANGE_SHORT: Record<string, string> = {
  binance: "BN",
  binance_alpha: "Alpha",
  okx: "OKX",
  bybit: "Bybit",
  gate: "Gate",
  bitget: "BG",
  aster: "Aster",
  hyperliquid: "HL",
  lighter: "LT",
  "rh-lighter": "RH-LT",
  arcus: "Arcus",
};

export const COMPARE_RANGES: ReadonlyArray<{
  label: string;
  hours: number;
  intervalSeconds: number;
}> = [
  { label: "6h", hours: 6, intervalSeconds: 60 },
  { label: "24h", hours: 24, intervalSeconds: 60 },
  { label: "72h", hours: 72, intervalSeconds: 900 },
  { label: "7d", hours: 168, intervalSeconds: 3_600 },
  { label: "30d", hours: 720, intervalSeconds: 3_600 },
  { label: "90d", hours: 2160, intervalSeconds: 14_400 },
];

export const COMPARE_INTERVAL_OPTIONS: ReadonlyArray<{ label: string; value: number }> = [
  { label: "1m", value: 60 },
  { label: "5m", value: 300 },
  { label: "15m", value: 900 },
  { label: "1h", value: 3_600 },
  { label: "4h", value: 14_400 },
  { label: "1d", value: 86_400 },
];

export const COMPARE_COLORS: readonly string[] = [
  "#2563eb",
  "#10b981",
  "#f59e0b",
  "#8b5cf6",
  "#ec4899",
  "#06b6d4",
];

export interface CompareItem extends PairSpreadCompareItemPayload {
  visible: boolean;
  color: string;
}

export interface CompareSeriesState {
  status: "idle" | "loading" | "ready" | "error";
  result: PairSpreadQueryResult | null;
  error: string;
}

export interface CompareUrlConfig {
  items: CompareItem[];
  hours: number;
  intervalSeconds: number;
  layout: PairCompareLayout;
  scale: PairCompareScale;
  showDiffAB: boolean;
}

export interface PairComparePanelProps {
  items: CompareItem[];
  onItemsChange: (next: CompareItem[]) => void;
  savedPresets: PairSpreadPreset[];
  hyperliquidMarkets: HyperliquidDexMarket[];
  initialHours?: number;
  initialIntervalSeconds?: number;
  initialLayout?: PairCompareLayout;
  initialScale?: PairCompareScale;
  initialShowDiffAB?: boolean;
  onSyncUrlConfig?: (cfg: CompareUrlConfig) => void;
  onOpenSinglePair?: (item: CompareItem) => void;
}

export interface AlignedPoint {
  timeSec: number;
  value: number;
}

export interface SeriesWindowStats {
  latest: number | null;
  min: number | null;
  max: number | null;
  amplitude: number | null;
  mean: number | null;
  percentile: number | null;
  pointCount: number;
  pearsonR: number | null;
  isBase: boolean;
  fundingSummary: string;
  fundingTone: "pos" | "neg" | "muted";
  gapHint: string | null;
}

export type CompareMarketLeg = {
  exchange: string;
  market_type: MarketType;
  symbol: string;
  dex?: string | null;
  raw_symbol?: string | null;
  price_multiplier?: number;
  contract_size_multiplier?: number | null;
};
