"""#T077 /api/mobile/summary 零 I/O 建卡时间元数据透传与单调后缀包络单测。"""
from __future__ import annotations

from collections import OrderedDict
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.models.market import MarketSnapshot, MarketType
from app.models.settings import RiskSettings
from app.services.mobile_summary import _attach_card_time_meta_readonly, summary
from app.services.web_astro_cards import WebAstroCardService


def _make_pair(card_id: str, name: str, *, status: bool = False) -> dict:
    return {
        "id": card_id,
        "name": name,
        "type": "FF",
        "buyEx": "binance",
        "sellEx": "bybit",
        "status": status,
        "disableOpen": not status,
        "disableClose": False,
        "openPosition": "0.01",
        "closePosition": "0.002",
        "aExPosition": "0",
        "bExPosition": "0",
    }


class _FakeSnapshotStore:
    def get_all_markets(self):
        now = datetime.now(UTC)
        return [
            MarketSnapshot(
                exchange="binance",
                market_type=MarketType.FUTURE,
                symbol="BTCUSDT",
                base="BTC",
                quote="USDT",
                raw_symbol="BTCUSDT",
                bid=100.0,
                ask=100.1,
                timestamp=now,
            ),
            MarketSnapshot(
                exchange="bybit",
                market_type=MarketType.FUTURE,
                symbol="BTCUSDT",
                base="BTC",
                quote="USDT",
                raw_symbol="BTCUSDT",
                bid=101.0,
                ask=101.1,
                timestamp=now,
            ),
        ]


def _make_request(web_svc):
    return SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                astro_client=SimpleNamespace(_pairs_cached_at=None),
                snapshot_store=_FakeSnapshotStore(),
                market_validation=None,
                mobile_pins_repo=SimpleNamespace(list=AsyncMock(return_value={})),
                settings_repo=SimpleNamespace(get_risk_settings=AsyncMock(return_value=RiskSettings())),
                web_astro_card_service=web_svc,
            )
        )
    )


@pytest.mark.asyncio
async def test_mobile_summary_attaches_time_meta_zero_io_and_monotonic_envelope():
    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    db_called = False

    class _FailOnDb:
        def execute(self, *args, **kwargs):
            nonlocal db_called
            db_called = True
            raise AssertionError("mobile_summary 绝不可触发任何 SQL 查询")

    fake_web_svc = SimpleNamespace(
        db=_FailOnDb(),
        _seen_times=OrderedDict(
            {
                "boot-old": (now_ms - 86_400_000 * 10, 1),
                "web-new": (now_ms - 60_000, 0),
                "native-idx0": (now_ms - 86_400_000 * 10, 1),  # 重启空窗原生新卡，靠单调包络不沉底
            }
        ),
        _time_meta_cache=(
            100.0,
            {"web-new": now_ms - 65_000, "touched-old": now_ms - 86_400_000 * 5},
            {"touched-old": (now_ms - 10_000, "params")},  # 仅改参绝不可污染前面卡片的 sort_created_key_ms
        ),
        _mobile_touches=OrderedDict(
            {
                "mob-new": (now_ms - 5_000, "created"),
            }
        ),
    )

    pairs = [
        _make_pair("native-idx0", "BTC", status=False),
        _make_pair("web-new", "BTC", status=True),
        _make_pair("touched-old", "BTC", status=False),
        _make_pair("mob-new", "BTC", status=False),
        _make_pair("boot-old", "BTC", status=False),
    ]
    res = await summary(_make_request(fake_web_svc), pairs)
    assert db_called is False

    by_id = {c.id: c for c in res.cards}
    assert by_id["native-idx0"].upstream_order == 0
    assert by_id["web-new"].upstream_order == 1
    assert by_id["touched-old"].upstream_order == 2
    assert by_id["mob-new"].upstream_order == 3
    assert by_id["boot-old"].upstream_order == 4

    # 手机刚建暂停卡即使 _time_meta_cache 未含它也通过 _mobile_touches 即时透出
    assert by_id["mob-new"].created_at_ms == now_ms - 5_000
    assert by_id["mob-new"].last_touch_kind == "created"
    assert by_id["mob-new"].sort_created_key_ms == now_ms - 5_000

    # 电脑建卡从 _time_meta_cache 透出
    assert by_id["web-new"].created_at_ms == now_ms - 65_000
    assert by_id["web-new"].last_touch_kind == "created"
    assert by_id["web-new"].sort_created_key_ms == now_ms - 5_000

    # native-idx0 与 touched-old 受到后面 mob-new 的创建时间单调后缀包络保护，且不混入 params 改参时间
    assert by_id["native-idx0"].created_at_ms is None
    assert by_id["native-idx0"].sort_created_key_ms == now_ms - 5_000
    assert by_id["touched-old"].last_touch_kind == "params"
    assert by_id["touched-old"].created_at_ms == now_ms - 86_400_000 * 5

    # 最底部冷基线老卡优雅降级
    assert by_id["boot-old"].created_at_ms is None
    assert by_id["boot-old"].sort_created_key_ms is None
    assert by_id["boot-old"].last_touch_kind is None


@pytest.mark.asyncio
async def test_mobile_summary_gracefully_handles_missing_web_service_and_empty_cache():
    pairs = [_make_pair("c-1", "BTC"), _make_pair("c-2", "BTC")]
    res_none = await summary(_make_request(None), pairs)
    for idx, c in enumerate(res_none.cards):
        assert c.created_at_ms is None
        assert c.sort_created_key_ms is None
        assert c.last_touch_kind is None
        assert c.upstream_order == idx

    # _time_meta_cache 失效窗口（None）时，仍可零 I/O 从 _mobile_touches 与 _seen_times(is_bootstrap=0) 读出新卡
    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    svc_invalidated = SimpleNamespace(
        _seen_times=OrderedDict({"c-2": (now_ms - 3_000, 0)}),
        _time_meta_cache=None,
        _mobile_touches=OrderedDict({"c-1": (now_ms - 1_000, "created")}),
    )
    res_mem = await summary(_make_request(svc_invalidated), pairs)
    by_id = {c.id: c for c in res_mem.cards}
    assert by_id["c-1"].created_at_ms == now_ms - 1_000
    assert by_id["c-1"].last_touch_kind == "created"
    assert by_id["c-2"].created_at_ms == now_ms - 3_000
    assert by_id["c-2"].last_touch_kind == "seen"
    assert by_id["c-1"].sort_created_key_ms == now_ms - 1_000


def test_web_astro_record_mobile_touch_accepts_created_kind():
    svc = WebAstroCardService.__new__(WebAstroCardService)
    svc._mobile_touches = OrderedDict()
    svc._time_meta_seq = 0
    svc._time_meta_cache = (1.0, {}, {})
    svc._last_draft_created_ro = {"old-web": 1234567000000}
    svc.record_mobile_touch("new-card-1", "created", 1234567890000)
    assert svc._mobile_touches["new-card-1"] == (1234567890000, "created", 1234567890000)
    assert svc._time_meta_cache is None

    # 仅改参不启动（params）绝不可抹除既有 created_ms
    svc.record_mobile_touch("new-card-1", "params", 1234567895000)
    assert svc._mobile_touches["new-card-1"] == (1234567895000, "params", 1234567890000)

    # mobile_summary 即使在 _time_meta_cache 为 None 时也能零 I/O 保留 created_ms 与旧 _last_draft_created_ro
    from app.models.mobile import MobileCard

    def _card(cid: str) -> MobileCard:
        return MobileCard(
            id=cid, name="BTC", type="FF", buy_ex="binance", sell_ex="bybit",
            symbol_a="BTCUSDT", symbol_b="BTCUSDT", raw_symbol_a="BTCUSDT", raw_symbol_b="BTCUSDT",
            dex_a=None, dex_b=None, enabled=False, disable_open=True, disable_close=False,
            state="paused", holding=False, open_condition=1.0, close_condition=0.1,
            open_auto=True, close_auto=True, qty_a=0.0, qty_b=0.0, avg_open_a=None, avg_open_b=None,
            leg_a_notional=None, leg_b_notional=None, leg_imbalance=False, notional_usdt=0.0,
            astro_profit=None, realized_profit=None, funding_a=None, funding_b=None, funding_diff=None,
            funding_interval_h_a=None, funding_interval_h_b=None, next_funding_at_a=None, next_funding_at_b=None,
            metric_error="", quote_age_s=1.0,
        )

    c1, c2 = _card("new-card-1"), _card("old-web")
    _attach_card_time_meta_readonly(SimpleNamespace(web_astro_card_service=svc), [c1, c2], 2)
    assert c1.created_at_ms == 1234567890000
    assert c1.last_touch_kind == "params"
    assert c2.created_at_ms == 1234567000000

    # 非法 kind 仍被忽略
    svc._time_meta_cache = (2.0, {}, {})
    svc.record_mobile_touch("new-card-2", "unknown_kind", 1234567890001)
    assert "new-card-2" not in svc._mobile_touches
    assert svc._time_meta_cache is not None


def test_mobile_summary_envelope_ignores_params_touch_time():
    now_ms = 1_760_000_000_000
    svc = SimpleNamespace(
        _seen_times=OrderedDict(),
        _time_meta_cache=(
            10.0,
            {"c-old": now_ms - 10_000_000},
            {"c-old": (now_ms - 1_000, "params")},
        ),
        _mobile_touches=OrderedDict(),
    )
    from app.models.mobile import MobileCard

    def _card(cid: str) -> MobileCard:
        return MobileCard(
            id=cid, name="BTC", type="FF", buy_ex="binance", sell_ex="bybit",
            symbol_a="BTCUSDT", symbol_b="BTCUSDT", raw_symbol_a="BTCUSDT", raw_symbol_b="BTCUSDT",
            dex_a=None, dex_b=None, enabled=False, disable_open=True, disable_close=False,
            state="paused", holding=False, open_condition=1.0, close_condition=0.1,
            open_auto=True, close_auto=True, qty_a=0.0, qty_b=0.0, avg_open_a=None, avg_open_b=None,
            leg_a_notional=None, leg_b_notional=None, leg_imbalance=False, notional_usdt=0.0,
            astro_profit=None, realized_profit=None, funding_a=None, funding_b=None, funding_diff=None,
            funding_interval_h_a=None, funding_interval_h_b=None, next_funding_at_a=None, next_funding_at_b=None,
            metric_error="", quote_age_s=1.0,
        )

    cards = [_card("c-top"), _card("c-old")]
    _attach_card_time_meta_readonly(SimpleNamespace(web_astro_card_service=svc), cards, 2)
    assert cards[0].sort_created_key_ms == now_ms - 10_000_000
    assert cards[1].sort_created_key_ms == now_ms - 10_000_000
