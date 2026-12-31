"""受控 Astro 安全暂停卡 CLI（默认 --dry-run，严格以 taoli1 权威重算为准）。

安全门禁：
1. 强制校验 draft_hash、过期时间（expires_at_ms）、status=False、disableOpen=True；
2. 独立按 astro_fr.py 权威重算 openPosition/closePosition/disableClose，与草案有差异直接拒写；
3. --apply 前必须：① 上游只读 list() 抽检 FR 契约；② 按五元组查重（已有只走 update 不触发重载）；
   ③ 关键死线 T-5m~T+2m 禁窗阻断 add（除非显式 --force-reload-ack）；
   ④ 人工交互输入标的名二次确认；⑤ add 超时先 list() 回查，严禁盲重试。
"""
from __future__ import annotations

import argparse
import asyncio
import base64
from dataclasses import dataclass
from decimal import Decimal
import hashlib
import hmac
import json
import sys
import time
from typing import Any

from app.services.astro_fr import (
    FORMULA_VERSION,
    compute_fr_positions,
    verify_upstream_fr_cards,
)
from app.services.astro_planner import find_unsupported_astro_cex_non_usdt_perp_blockers


def compute_draft_hash(plan: dict[str, Any]) -> str:
    core = {
        "event_id": plan["event_id"],
        "revision": plan["revision"],
        "pair_type": plan["pair_type"],
        "pair_name": plan["pair_name"],
        "strategy_intent": plan["strategy_intent"],
        "buy_exchange": plan["buy_exchange"],
        "buy_raw_symbol": plan["buy_raw_symbol"],
        "sell_exchange": plan["sell_exchange"],
        "sell_raw_symbol": plan["sell_raw_symbol"],
        "open_spread_pct": str(plan["open_spread_pct"]),
        "close_spread_pct": str(plan["close_spread_pct"]),
        "open_position": str(plan["open_position"]),
        "close_position": str(plan["close_position"]),
        "status": False,
        "disable_open": True,
        "disable_close": bool(plan["disable_close"]),
        "formula_version": plan["formula_version"],
        "max_trade_usdt": str(plan.get("max_trade_usdt", "10")),
        "leverage": str(plan.get("leverage", "1")),
        "min_notional": str(plan.get("min_notional", "10")),
        "max_notional": str(plan.get("max_notional", "10")),
        "buy_hl_dex": plan.get("buy_hl_dex"),
        "sell_hl_dex": plan.get("sell_hl_dex"),
        "expires_at_ms": int(plan["expires_at_ms"]),
    }
    raw = json.dumps(core, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def decode_plan_b64(token: str) -> dict[str, Any]:
    padded = token.strip() + "=" * ((4 - len(token.strip()) % 4) % 4)
    raw = base64.urlsafe_b64decode(padded.encode("ascii"))
    obj = json.loads(raw.decode("utf-8"))
    if not isinstance(obj, dict):
        raise ValueError("草案载荷必须为 JSON 对象")
    return obj


@dataclass(frozen=True)
class ValidationOutcome:
    ok: bool
    errors: tuple[str, ...]
    authoritative_pair: dict[str, Any] | None


def compute_draft_signature(draft_hash: str, hmac_secret: str) -> str:
    return hmac.new(hmac_secret.encode("utf-8"), draft_hash.encode("utf-8"), hashlib.sha256).hexdigest()


def validate_and_recompute_plan(
    plan: dict[str, Any],
    *,
    now_ms: int | None = None,
    hmac_secret: str = "",
) -> ValidationOutcome:
    """校验草案完整性并以 taoli1 权威公式独立重算，任何偏差直接拒绝。"""
    ts = now_ms if now_ms is not None else int(time.time() * 1000)
    errors: list[str] = []

    if plan.get("status") is not False:
        errors.append("安全红线违规：status 必须强制为 False（暂停态）")
    if plan.get("disable_open") is not True:
        errors.append("安全红线违规：disable_open 必须强制为 True")
    if plan.get("formula_version") != FORMULA_VERSION:
        errors.append(f"公式版本不匹配: {plan.get('formula_version')} != {FORMULA_VERSION}")

    exp = int(plan.get("expires_at_ms") or 0)
    if exp <= ts:
        errors.append(f"草案已过期（expires_at_ms={exp} <= now={ts}），禁止沿用")

    expected_hash = compute_draft_hash(plan)
    if plan.get("draft_hash") != expected_hash:
        errors.append(f"draft_hash 校验失败（疑似被篡改）: {plan.get('draft_hash')} != {expected_hash}")
    if hmac_secret:
        provided_sig = str(plan.get("draft_sig") or "")
        expected_sig = compute_draft_signature(expected_hash, hmac_secret)
        if not provided_sig or not hmac.compare_digest(provided_sig, expected_sig):
            errors.append("draft_sig HMAC 签名校验失败（无法证实发布方原稿）")

    # Hyperliquid 原始市场带 DEX 前缀（如 xyz:URNM）时，强制校验与提交 DEX 字段一致，防止静默省略 DEX
    for side_label, ex_key, sym_key, dex_key in (
        ("买入", "buy_exchange", "buy_raw_symbol", "buy_hl_dex"),
        ("卖出", "sell_exchange", "sell_raw_symbol", "sell_hl_dex"),
    ):
        ex = str(plan.get(ex_key) or "").strip().lower()
        raw_sym = str(plan.get(sym_key) or "").strip()
        dex = str(plan.get(dex_key) or "").strip()
        if ex == "hyperliquid" and ":" in raw_sym:
            prefix = raw_sym.split(":", 1)[0].strip()
            if prefix and dex != prefix:
                errors.append(f"{side_label}侧 Hyperliquid 原始市场 {raw_sym} 缺少匹配的 DEX 绑定（期望 {prefix}，实际 {dex or '空'}）")

    # 拦截 Astro 暂不支持的 CEX USDC / *PERP 永续死卡（兼容缺失 raw_symbol 时按 pair_name 左右段兜底）
    raw_pair_name = str(plan.get("pair_name") or "").strip().upper()
    name_left, name_right = (
        tuple(p.strip() for p in raw_pair_name.split("-", 1))
        if "-" in raw_pair_name
        else (raw_pair_name, raw_pair_name)
    )
    pair_type = str(plan.get("pair_type") or "").upper()
    plan_buy_mt = "spot" if pair_type == "SF" else "future"
    errors.extend(
        find_unsupported_astro_cex_non_usdt_perp_blockers(
            buy_exchange=str(plan.get("buy_exchange") or ""),
            buy_market_type=plan_buy_mt,
            buy_raw_symbol=str(plan.get("buy_raw_symbol") or "").strip() or name_left or None,
            sell_exchange=str(plan.get("sell_exchange") or ""),
            sell_market_type="future",
            sell_raw_symbol=str(plan.get("sell_raw_symbol") or "").strip() or name_right or None,
        )
    )

    intent = str(plan.get("strategy_intent") or "SPREAD_REVERSION")
    if pair_type == "FR":
        try:
            op, cp, dc = compute_fr_positions(
                plan["open_spread_pct"], plan["close_spread_pct"], intent  # type: ignore[arg-type]
            )
            if str(plan.get("open_position")) != op:
                errors.append(f"权威重算 openPosition 偏差: 草案={plan.get('open_position')} vs 权威={op}")
            if str(plan.get("close_position")) != cp:
                errors.append(f"权威重算 closePosition 偏差: 草案={plan.get('close_position')} vs 权威={cp}")
            if bool(plan.get("disable_close")) != dc:
                errors.append(f"权威重算 disableClose 偏差: 草案={plan.get('disable_close')} vs 权威={dc}")
        except Exception as exc:
            errors.append(f"FR 权威重算失败: {exc}")
            op, cp, dc = "", "", True
    else:
        errors.append(f"M0/M1 CLI 当前仅放行 FR 比率卡，收到 pair_type={pair_type}")
        op, cp, dc = "", "", True

    # 独立校验杠杆与名义额风控边界
    try:
        lev = Decimal(str(plan.get("leverage", "1")))
        max_trade = Decimal(str(plan.get("max_trade_usdt", "10")))
        min_not = Decimal(str(plan.get("min_notional", "10")))
        max_not = Decimal(str(plan.get("max_notional", "10")))
        if lev < 1 or lev > 10:
            errors.append(f"杠杆超安全范围 (1..10): {lev}")
        if max_trade <= 0 or min_not < 0 or max_not <= 0 or min_not > max_not:
            errors.append("下单限额参数非法 (max_trade_usdt/min_notional/max_notional)")
    except Exception:
        errors.append("风控数值字段无法解析")

    if errors:
        return ValidationOutcome(ok=False, errors=tuple(errors), authoritative_pair=None)

    pair: dict[str, Any] = {
        "name": plan["pair_name"],
        "status": False,
        "type": "FR",
        "openPosition": op,
        "disableOpen": True,
        "closePosition": cp,
        "disableClose": dc,
        "regressionValue": "1",
        "rateMultiply": "1",
        "maxTradeUSDT": str(plan.get("max_trade_usdt", "10")),
        "leverage": str(plan.get("leverage", "1")),
        "buyEx": plan["buy_exchange"],
        "sellEx": plan["sell_exchange"],
        "startTime": "0",
        "minNotional": str(plan.get("min_notional", "10")),
        "maxNotional": str(plan.get("max_notional", "10")),
    }
    if plan.get("buy_hl_dex"):
        pair["aHlDex"] = plan["buy_hl_dex"]
    if plan.get("sell_hl_dex"):
        pair["bHlDex"] = plan["sell_hl_dex"]
    return ValidationOutcome(ok=True, errors=(), authoritative_pair=pair)


def find_existing_pair(existing_cards: list[dict[str, Any]], candidate: dict[str, Any]) -> dict[str, Any] | None:
    """按五元组 (name, type, buyEx, sellEx, aHlDex/bHlDex) 查重。"""
    key = (
        str(candidate.get("name", "")).upper(),
        str(candidate.get("type", "")).upper(),
        str(candidate.get("buyEx", "")).lower(),
        str(candidate.get("sellEx", "")).lower(),
        str(candidate.get("aHlDex", "") or "").lower(),
        str(candidate.get("bHlDex", "") or "").lower(),
    )
    for card in existing_cards:
        ckey = (
            str(card.get("name", "")).upper(),
            str(card.get("type", "")).upper(),
            str(card.get("buyEx", "")).lower(),
            str(card.get("sellEx", "")).lower(),
            str(card.get("aHlDex", "") or "").lower(),
            str(card.get("bHlDex", "") or "").lower(),
        )
        if ckey == key:
            return card
    return None


def is_in_reload_blackout(now_ms: int, deadline_ms: int | None, *, pre_ms: int = 300_000, post_ms: int = 120_000) -> bool:
    """关键死线 T-5m ~ T+2m 禁窗内阻断会触发 astro-core 重载的 add 操作。"""
    if not deadline_ms:
        return False
    return (deadline_ms - pre_ms) <= now_ms <= (deadline_ms + post_ms)


def _dec_eq(a: Any, b: Any) -> bool:
    try:
        return Decimal(str(a)) == Decimal(str(b))
    except Exception:
        return str(a) == str(b)


def _card_matches_exact_params(card: dict[str, Any], expected: dict[str, Any]) -> bool:
    """超时回查严格核对卡片类型、暂停状态、倍率基准、开平阈值及全部风控限额字段，防将并发创建的不同参数卡误判成功。"""
    exp_type = str(expected.get("type") or "").strip().upper()
    card_type = str(card.get("type") or "").strip().upper()
    if exp_type and card_type != exp_type:
        return False
    if exp_type == "FR":
        if not _dec_eq(card.get("regressionValue") or "1", expected.get("regressionValue") or "1"):
            return False
        if not _dec_eq(card.get("rateMultiply") or "1", expected.get("rateMultiply") or "1"):
            return False
    return (
        card.get("status") is False
        and card.get("disableOpen") is True
        and bool(card.get("disableClose")) == bool(expected.get("disableClose"))
        and _dec_eq(card.get("openPosition"), expected.get("openPosition"))
        and _dec_eq(card.get("closePosition"), expected.get("closePosition"))
        and _dec_eq(card.get("leverage"), expected.get("leverage"))
        and _dec_eq(card.get("maxTradeUSDT"), expected.get("maxTradeUSDT"))
        and _dec_eq(card.get("minNotional"), expected.get("minNotional"))
        and _dec_eq(card.get("maxNotional"), expected.get("maxNotional"))
    )


async def submit_with_timeout_recheck(
    client: Any,
    pair: dict[str, Any],
    *,
    plan: dict[str, Any] | None = None,
    deadline_ms: int | None = None,
    no_deadline_confirmed: bool = False,
    force_reload_ack: bool = False,
    now_ms: int | None = None,
    hmac_secret: str = "",
) -> tuple[bool, str, bool]:
    """执行前置安全校验并提交 Astro 安全暂停卡，返回 (ok, message, uncertain_state)。

    uncertain_state=True 表示已发出 add 但上游状态未明（超时/回查失败/参数冲突），严禁盲重试。
    """
    def _cur_ms() -> int:
        return now_ms if now_ms is not None else int(time.time() * 1000)

    ts = _cur_ms()

    if plan is not None:
        outcome = validate_and_recompute_plan(plan, now_ms=ts, hmac_secret=hmac_secret)
        if not outcome.ok or outcome.authoritative_pair is None:
            return False, f"提交前草案重检失败：{'; '.join(outcome.errors)}", False
        pair = outcome.authoritative_pair
    else:
        if pair.get("status") is not False or pair.get("disableOpen") is not True:
            return False, "安全红线违规：提交卡片必须硬锁 status=False 且 disableOpen=True", False

    if deadline_ms is not None and (type(deadline_ms) is not int or deadline_ms <= 0):
        return False, "deadline_ms 必须为正整数 UTC 毫秒", False
    if deadline_ms is None and not no_deadline_confirmed:
        return False, "缺少事件死线时间（无法校验重载禁窗），请提供 deadline_ms 或显式确认 no_deadline_confirmed", False

    existing = await client.list_pairs()
    ok_contract, msg_contract = verify_upstream_fr_cards(existing)
    if not ok_contract:
        return False, f"上游契约熔断拒写：{msg_contract}", False

    found = find_existing_pair(existing, pair)
    if found is not None:
        return False, (
            f"查重命中已有卡片（name={found.get('name')}, open={found.get('openPosition')}, "
            f"close={found.get('closePosition')}, status={found.get('status')}），禁止静默覆盖"
        ), False

    # 在 list_pairs() 返回后、真正 add_pair() 前以最新时间复核草案有效期与重载禁窗
    ts_pre_add = _cur_ms()
    if plan is not None and int(plan.get("expires_at_ms") or 0) <= ts_pre_add:
        return False, "等待上游核验期间草案已过期，已中止提交", False
    if is_in_reload_blackout(ts_pre_add, deadline_ms) and not force_reload_ack:
        return False, (
            "当前处于关键死线 T-5m~T+2m 重载禁窗，`add` 将触发 astro-core 短暂重载并影响在跑实盘策略；"
            "如确需执行请显式传入 --force-reload-ack（建议 T-1 预建暂停卡）"
        ), False

    try:
        await client.add_pair(pair)
        return True, f"已创建 Astro 安全暂停卡 {pair['name']}（status=False, disableOpen=True）", False
    except Exception as exc:
        # 超时/网络异常必先 list() 全参数回查确认是否已按目标参数落库，状态未明记 uncertain=True 禁盲重
        try:
            after = await client.list_pairs()
            persisted = find_existing_pair(after, pair)
            if persisted is not None:
                if _card_matches_exact_params(persisted, pair):
                    return True, f"add 请求返回异常（{exc}），但回查 list() 确认目标暂停卡已按精确参数落库，已阻止重复重试", False
                return False, (
                    f"add 异常（{exc}）且回查发现同名但参数不同的卡片（open={persisted.get('openPosition')}, "
                    f"status={persisted.get('status')}），状态未知请人工核对"
                ), True
        except Exception as recheck_exc:
            return False, f"add 异常（{exc}）且回查 list() 失败（{recheck_exc}），状态未明请人工核对切勿盲重试", True
        return False, f"add 异常且即时回查暂未见落库（上游可能仍在处理中，禁止盲重试）：{exc}", True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="taoli1 Astro 安全暂停卡受控 CLI（默认 --dry-run）")
    parser.add_argument("--plan", required=True, help="情报端生成的 Base64 零凭据草案")
    parser.add_argument("--dry-run", action="store_true", default=True, help="仅校验并打印权威重算结果（默认）")
    parser.add_argument("--apply", action="store_true", help="显式开启提交（仍需交互输入标的名二次确认）")
    parser.add_argument("--deadline-ms", type=int, default=None, help="事件关键死线 UTC 毫秒，用于重载禁窗校验")
    parser.add_argument("--force-reload-ack", action="store_true", help="显式确认承担 astro-core 重载风险")
    args = parser.parse_args(argv)

    plan = decode_plan_b64(args.plan)
    outcome = validate_and_recompute_plan(plan)
    if not outcome.ok or outcome.authoritative_pair is None:
        print("❌ 草案校验失败，已拒绝：")
        for err in outcome.errors:
            print(f"  - {err}")
        return 2

    print("✅ 草案权威重算校验通过（严格暂停态 status=False, disableOpen=True）：")
    print(json.dumps(outcome.authoritative_pair, ensure_ascii=False, indent=2))
    if not args.apply:
        print("\nℹ️ 当前为 --dry-run 模式，未触碰 Astro SDK。如需落盘请核对后显式添加 --apply。")
        return 0

    expected_name = str(outcome.authoritative_pair["name"])
    typed = input(f"\n⚠️ 即将写入 Astro 暂停卡（`add` 将短暂重载 astro-core）。请输入完整卡片名 [{expected_name}] 确认: ").strip()
    if typed != expected_name:
        print("已取消：输入名称不匹配。")
        return 1

    print("❌ M0/M1 离线安全门禁：当前未注入在线 AstroSdkClient，尚未向 Astro 提交卡片（返回非零码 3）。")
    return 3


if __name__ == "__main__":
    raise SystemExit(main())
