"""Huice v2.3 机读交付包只读加载器（4 份 _v23.json + manifest_v23.json，纯标准库零外部依赖）。"""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import hashlib
import json
from pathlib import Path
from typing import Any

from app.services.huice_v23.m04_valuator_eta_horizon_and_recall import (
    FROZEN_HORIZON_POLICY_SHA256,
    HORIZON_ALPHAS_BY_REGIME,
    J_ENTER_V_STAR_PCT,
    J_KEEP_V_STAR_PCT,
    O_ENTER_V_STAR_PCT,
    O_KEEP_V_STAR_PCT,
    S_ENTER_V_STAR_PCT,
    S_KEEP_V_STAR_PCT,
)

DATA_DIR = Path(__file__).resolve().parents[2] / "data" / "huice_v23"

MANDATORY_BANNED_LIVE_ASSETS: frozenset[str] = frozenset({
    "PNUT",
    "PNUTPERP",
    "IP",
    "IPPERP",
    "HPERP",
    "H#CONFLICT_BYBIT",
})

# 已知 KRX / TSE 标的归类（对接 m02::is_krx_or_tse_open）
KRX_TRADFI_SYMBOLS: frozenset[str] = frozenset({
    "SKHYNIX", "SAMSUNG", "EWY", "HYUNDAI", "NAVER", "KAKAO", "POSCO", "LGES",
})
TSE_TRADFI_SYMBOLS: frozenset[str] = frozenset({
    "SOFTBANK", "SONY", "TOYOTA", "NINTENDO", "KEYENCE", "FASTRETAILING", "NIKKEI", "EWJ",
})


def _load_json(filename: str) -> dict[str, Any]:
    path = DATA_DIR / filename
    return json.loads(path.read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def get_manifest() -> dict[str, Any]:
    return _load_json("manifest_v23.json")


@lru_cache(maxsize=1)
def get_astro_presets() -> dict[str, Any]:
    return _load_json("astro_card_presets_v23.json")


@lru_cache(maxsize=1)
def get_venue_quotas() -> dict[str, Any]:
    return _load_json("portfolio_risk_and_venue_quotas_v23.json")


@lru_cache(maxsize=1)
def get_asset_lists() -> dict[str, Any]:
    return _load_json("asset_operational_lists_v23.json")


@lru_cache(maxsize=1)
def get_timing_rules() -> dict[str, Any]:
    return _load_json("execution_timing_and_horizon_rules_v23.json")


@lru_cache(maxsize=1)
def get_v23_params_hash() -> str:
    """确定性 Huice v2.3 参数指纹（前 12 位 SHA-256），写入影子/实盘快照便于 A/B 对账。"""
    manifest = get_manifest()
    file_hashes = {
        str(item.get("path")): str(item.get("sha256", ""))[:12]
        for item in (manifest.get("files") or [])
        if isinstance(item, dict)
    }
    payload = {
        "engine_version": "v2.3",
        "run_id": manifest.get("run_id", "final_v23_production"),
        "policy_sha256": FROZEN_HORIZON_POLICY_SHA256,
        "thresholds": {
            "s_enter": S_ENTER_V_STAR_PCT,
            "s_keep": S_KEEP_V_STAR_PCT,
            "j_enter": J_ENTER_V_STAR_PCT,
            "j_keep": J_KEEP_V_STAR_PCT,
            "o_enter": O_ENTER_V_STAR_PCT,
            "o_keep": O_KEEP_V_STAR_PCT,
        },
        "horizon_alphas": HORIZON_ALPHAS_BY_REGIME,
        "bundle_hashes": file_hashes,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return f"v23-{hashlib.sha256(raw).hexdigest()[:12]}"


def _extract_syms(obj: Any) -> set[str]:
    out: set[str] = set()
    if isinstance(obj, str):
        tok = obj.strip().upper()
        if tok:
            out.add(tok)
    elif isinstance(obj, list):
        for item in obj:
            out.update(_extract_syms(item))
    elif isinstance(obj, dict):
        for k in ("canonical_asset", "asset", "symbol", "base", "ticker"):
            v = obj.get(k)
            if isinstance(v, str) and v.strip():
                out.add(v.strip().upper())
        for k, v in obj.items():
            if isinstance(v, (dict, list)) and k not in (
                "venues", "exchanges", "tags", "risk_tags", "reasons", "notes", "evidence",
            ):
                out.update(_extract_syms(v))
    return out


def strip_quote_base(symbol: str) -> str:
    """将交易对符号归一为主币基名（如 BTCUSDT / 1000PEPEUSDT / xyz:NVDA -> BTC / PEPE / NVDA）。"""
    s = (symbol or "").strip().upper()
    if ":" in s:
        s = s.split(":", 1)[1]
    for sep in ("/", "-", "_"):
        if sep in s:
            s = s.split(sep, 1)[0]
    for suffix in ("USDT", "USDC", "USD", "PERP"):
        if len(s) > len(suffix) and s.endswith(suffix):
            s = s[: -len(suffix)]
            break
    for prefix in ("1000000", "10000", "1000"):
        if s.startswith(prefix) and len(s) > len(prefix) + 1:
            s = s[len(prefix):]
            break
    return s


@dataclass(frozen=True, slots=True)
class V23OperationalPools:
    tier_d_blacklist: frozenset[str]
    tradfi_us_symbols: frozenset[str]
    krx_symbols: frozenset[str]
    tse_symbols: frozenset[str]
    uta_pulse_assets: frozenset[str]
    uta_carry_evergreen: frozenset[str]
    uta_carry_dynamic: frozenset[str]
    uta_carry_banned_majors: frozenset[str]
    cross_usdc_evergreen: frozenset[str]
    lighter_tight_crypto: frozenset[str]
    lighter_tight_tradfi: frozenset[str]
    lighter_wide_banned: frozenset[str]
    bybit_perp_unlocked_bases: frozenset[str]


@lru_cache(maxsize=1)
def get_operational_pools() -> V23OperationalPools:
    alist = get_asset_lists()
    tier_d = alist.get("tier_d_quarantine_and_blacklist") or {}
    d4 = tier_d.get("d4_delisted_and_lifecycle") or {}
    d4_syms = (
        _extract_syms(d4.get("fully_delisted_assets"))
        | _extract_syms(d4.get("v22_urgent_live_alerts"))
        if isinstance(d4, dict)
        else _extract_syms(d4)
    )
    d1a = _extract_syms(tier_d.get("d1a_active_unflagged_cross_kind_collisions"))
    d3 = _extract_syms(tier_d.get("d3_preipo_synthetic_blacklist"))
    blacklist = frozenset(
        (MANDATORY_BANNED_LIVE_ASSETS | d4_syms | d1a | d3) - {""}
    )

    tier_c = alist.get("tier_c_tradfi_rth_calendar_list") or {}
    tradfi_all = set()
    for key in (
        "c_star_rth_reversion_stars",
        "c1_multi_venue_active_tradfi",
        "c2_single_venue_active_tradfi",
        "c3_bitget_rwa_stock_active_symbols",
    ):
        tradfi_all.update(_extract_syms(tier_c.get(key)))
    tradfi_all = {strip_quote_base(s) for s in tradfi_all if s} - {""}

    emp = alist.get("v23_bybit_usdc_perp_empirical_pools") or {}
    uta_ev = frozenset(
        (_extract_syms(emp.get("tier1_evergreen_uta_carry_deep_pool_14")) - blacklist)
        or {
            "XLM", "LINK", "AVNT", "ONDO", "PEPE", "DOGE", "BCH",
            "XAUT", "WLD", "XPL", "DOT", "ASTER", "WIF", "ICP",
        }
    )
    uta_dyn = frozenset(
        (_extract_syms(emp.get("dynamic_uta_carry_pool_5")) - blacklist)
        or {"ICNT", "TRUMP", "NIGHT", "EIGEN", "CRV"}
    )
    uta_ban_maj = frozenset(
        _extract_syms(emp.get("zero_carry_ban_same_exchange_majors"))
        or {"BTC", "ETH", "SOL", "SUI"}
    )
    uta_pulse = frozenset(
        {
            "ICNT", "TRUMP", "PUMPFUN", "SPX", "SEI", "MOODENG", "AVNT",
            "STRK", "ORDI", "BONK", "PEPE", "WIF", "NOT", "MNT", "KAS",
        }
        - blacklist
    )
    cross_usdc = frozenset(
        {"BCH", "PEPE", "WLD", "UNI", "FIL", "LINK", "PENGU", "RESOLV"} - blacklist
    )

    unlock = alist.get("bybit_usdc_perp_unlock_v22") or {}
    bybit_unlocked = frozenset(
        {strip_quote_base(s) for s in _extract_syms(unlock.get("unlocked_same_venue_pairs_62"))}
        - blacklist
    )

    dex_lists = alist.get("v23_lighter_and_hl_dex_operational_lists") or {}
    lt_crypto = frozenset(
        (_extract_syms(dex_lists.get("lighter_tight_bbo_crypto_whitelist")) - blacklist)
        or {"TRUMP", "WIF", "AAVE", "DOGE", "BTC", "ETH", "SOL", "PEPE"}
    )
    lt_tradfi = frozenset(
        (_extract_syms(dex_lists.get("lighter_tight_bbo_tradfi_rth_only_whitelist")) - blacklist)
        or {"MU", "COIN", "EWY", "STRC", "AAPL"}
    )
    lt_banned = frozenset(
        _extract_syms(dex_lists.get("lighter_wide_bbo_low_threshold_ban_list"))
        | _extract_syms(dex_lists.get("lighter_wide_bbo_tradfi_ban_list"))
        | {"APEX", "CTR", "DATA", "ARC", "GMX", "DRV", "BMNR", "GEV"}
    )

    krx = KRX_TRADFI_SYMBOLS
    tse = TSE_TRADFI_SYMBOLS
    us_tradfi = frozenset((tradfi_all | lt_tradfi) - krx - tse)

    return V23OperationalPools(
        tier_d_blacklist=blacklist,
        tradfi_us_symbols=us_tradfi,
        krx_symbols=krx,
        tse_symbols=tse,
        uta_pulse_assets=uta_pulse,
        uta_carry_evergreen=uta_ev,
        uta_carry_dynamic=uta_dyn,
        uta_carry_banned_majors=uta_ban_maj,
        cross_usdc_evergreen=cross_usdc,
        lighter_tight_crypto=lt_crypto,
        lighter_tight_tradfi=lt_tradfi,
        lighter_wide_banned=lt_banned,
        bybit_perp_unlocked_bases=bybit_unlocked,
    )


@lru_cache(maxsize=1)
def get_astro_card_preset_map() -> dict[str, dict[str, Any]]:
    raw = get_astro_presets().get("cards")
    out: dict[str, dict[str, Any]] = {}
    if isinstance(raw, dict):
        for cid, card in raw.items():
            if isinstance(card, dict):
                out[str(cid)] = card
    elif isinstance(raw, list):
        for card in raw:
            if isinstance(card, dict) and card.get("card_id"):
                out[str(card["card_id"])] = card
    return out
