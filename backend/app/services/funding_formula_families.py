"""Shared exchange funding formula classification and reported-rate semantics."""
from dataclasses import dataclass

FORMULA_FAMILIES: dict[str, str] = {
    "binance": "with_rate_clamp",
    "bitget": "with_rate_clamp",
    "okx": "with_rate_variable_interval",
    "bybit": "bybit_premium_interest_clamp",
    "gate": "gate_indicative",
    "hyperliquid": "hyperliquid_hourly",
    "htx": "htx",
    "aster": "aster",
}


@dataclass(frozen=True)
class ExchangeFundingProfile:
    """交易所资金费率公式族与实时费率口径元信息。"""

    family: str
    # SAMPLE_MEAN_TWAP: 周期内报告已流逝样本均值
    # PROGRESS_OR_TWAP: 周期初可能呈现累计进度条或 TWAP 爬升（需平滑连续包络防绿字误导）
    reported_rate_semantics: str
    # 已流逝时间权重幂次：Binance/OKX 线性递增加权约 alpha^2，其余均匀均值约 alpha
    progress_weight_power: float
    # 当前即将结算期是否应优先读取 funding_next_rate_pct（Gate indicative 已弃用、OKX next_period 锁死在 current，均为 False）
    prefer_next_rate_for_current: bool


EXCHANGE_FUNDING_PROFILES: dict[str, ExchangeFundingProfile] = {
    "binance": ExchangeFundingProfile(
        family="with_rate_clamp",
        reported_rate_semantics="PROGRESS_OR_TWAP",
        progress_weight_power=2.0,
        prefer_next_rate_for_current=False,
    ),
    "bitget": ExchangeFundingProfile(
        family="with_rate_clamp",
        reported_rate_semantics="PROGRESS_OR_TWAP",
        progress_weight_power=1.0,
        prefer_next_rate_for_current=False,
    ),
    "bybit": ExchangeFundingProfile(
        family="bybit_premium_interest_clamp",
        reported_rate_semantics="PROGRESS_OR_TWAP",
        progress_weight_power=1.0,
        prefer_next_rate_for_current=False,
    ),
    "okx": ExchangeFundingProfile(
        family="with_rate_variable_interval",
        reported_rate_semantics="SAMPLE_MEAN_TWAP",
        progress_weight_power=2.0,
        prefer_next_rate_for_current=False,
    ),
    "gate": ExchangeFundingProfile(
        family="gate_indicative",
        reported_rate_semantics="SAMPLE_MEAN_TWAP",
        progress_weight_power=1.0,
        prefer_next_rate_for_current=False,
    ),
    "hyperliquid": ExchangeFundingProfile(
        family="hyperliquid_hourly",
        reported_rate_semantics="SAMPLE_MEAN_TWAP",
        progress_weight_power=1.0,
        prefer_next_rate_for_current=True,
    ),
    "htx": ExchangeFundingProfile(
        family="htx",
        reported_rate_semantics="SAMPLE_MEAN_TWAP",
        progress_weight_power=1.0,
        prefer_next_rate_for_current=False,
    ),
    "aster": ExchangeFundingProfile(
        family="aster",
        reported_rate_semantics="SAMPLE_MEAN_TWAP",
        progress_weight_power=1.0,
        prefer_next_rate_for_current=False,
    ),
}

_DEFAULT_PROFILE = ExchangeFundingProfile(
    family="unknown",
    reported_rate_semantics="SAMPLE_MEAN_TWAP",
    progress_weight_power=1.0,
    prefer_next_rate_for_current=False,
)


def exchange_formula_family(exchange: str) -> str:
    return FORMULA_FAMILIES.get(exchange.strip().lower(), "unknown")


def exchange_funding_profile(exchange: str) -> ExchangeFundingProfile:
    return EXCHANGE_FUNDING_PROFILES.get(exchange.strip().lower(), _DEFAULT_PROFILE)
