"""一屏研判五所资费公式校准、OKX 指数价、Bybit 原生溢价与五大主所现货充提专项单测。"""
from __future__ import annotations

import asyncio
import base64
from datetime import UTC, datetime, timedelta
import hashlib
import hmac
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

from cryptography.fernet import Fernet
import httpx
import pytest

from app.exchanges.bybit import BybitAdapter
from app.exchanges.okx import OKXAdapter
from app.models.account_connection import (
    AccountConnectionExchange,
    AccountConnectionSecretPayload,
    StoredAccountConnection,
)
from app.models.account_position import AccountPositionAccountState
from app.models.market import MarketSnapshot, MarketType
from app.models.trade_availability import TransferAvailabilityState
from app.services.account_connections import AccountConnectionService
from app.services.arb_regime_analyzer import RollingPremiumFundingMemory
from app.services.event_intel_context import EventIntelContextReader
from app.services.hyperliquid_trade_status import HyperliquidTradeStatusService
from app.services.semi_signal_engine import RollingSpreadBaseline
from app.services.snapshot_store import SnapshotStore
from app.services.trade_availability import (
    TRIAGE_TRANSFER_EXCHANGES,
    TradeAvailabilityService,
    _extract_symbol_base_candidates,
)
from app.services.triage_dossier import DossierRouteSpec, TriageDossierService
from app.services.triage_equilibrium import project_leg_funding


def _mk_snap(
    exchange: str,
    *,
    symbol: str = "JELLYJELLYUSDT",
    raw_symbol: str | None = None,
    market_type: MarketType = MarketType.FUTURE,
    bid: float = 0.0700,
    ask: float = 0.0701,
    funding_rate_pct: float | None = 0.14,
    funding_interval_hours: int | None = 4,
    funding_next_time: datetime | None = None,
    funding_cap_pct: float | None = 2.5,
    funding_floor_pct: float | None = -2.5,
    premium_index_pct: float | None = None,
    funding_formula_type: str | None = None,
    mark_price: float | None = None,
    index_price: float | None = None,
    now: datetime | None = None,
    dex: str | None = None,
    tradfi_underlying_type: str | None = None,
    asset_id: str | None = None,
) -> MarketSnapshot:
    ts = now or datetime(2026, 12, 18, 5, 46, 0, tzinfo=UTC)
    sym_up = symbol.upper()
    base = sym_up.removesuffix("USDT")
    return MarketSnapshot(
        symbol=sym_up,
        base=base,
        quote="USDT",
        exchange=exchange,
        market_type=market_type,
        bid=bid,
        ask=ask,
        bid_size=50_000.0,
        ask_size=50_000.0,
        volume_24h_usdt=10_000_000.0,
        funding_rate_pct=funding_rate_pct,
        funding_interval_hours=funding_interval_hours,
        funding_next_time=funding_next_time,
        funding_cap_pct=funding_cap_pct,
        funding_floor_pct=funding_floor_pct,
        premium_index_pct=premium_index_pct,
        funding_formula_type=funding_formula_type,
        mark_price=mark_price,
        index_price=index_price,
        timestamp=ts,
        raw_symbol=raw_symbol or sym_up,
        dex=dex,
        tradfi_underlying_type=tradfi_underlying_type,
        asset_id=asset_id or f"asset:{sym_up}",
        identity_status="verified",
        unit_status="verified",
        identity_checked=True,
        binding_valid_until=ts + timedelta(hours=24),
    )


def test_five_cex_non_8h_funding_formulas_and_no_double_counting() -> None:
    """实盘校准：验证 5 大主所 1h/4h/8h 周期按 N/8 缩放、Bybit 不再进度条双倍虚高及 1h 自适应爬升预警。"""
    now = datetime(2026, 12, 18, 5, 46, 0, tzinfo=UTC)
    next_4h = now + timedelta(minutes=134)  # alpha = 106/240 = 0.4417, alpha^2 = 0.1951

    # 1) 精确复现用户截图 JELLYJELLYUSDT Bybit 4h（旧公式错算 +0.447%，校准后应约 +0.249% / 原生溢价 +0.189%）
    bybit_approx = _mk_snap(
        "bybit",
        funding_rate_pct=0.140,
        funding_interval_hours=4,
        funding_next_time=next_4h,
        funding_cap_pct=2.5,
        funding_floor_pct=-2.5,
        mark_price=0.07042,
        index_price=0.07000,  # +0.60%
        now=now,
    )
    p_by_approx = project_leg_funding(bybit_approx, side="long", now=now)
    assert p_by_approx.steady_rate_pct == pytest.approx(0.275, abs=0.005)
    assert p_by_approx.projected_current_rate_pct == pytest.approx(0.249, abs=0.005)
    assert p_by_approx.twap_ramping_warning is False

    bybit_native = bybit_approx.model_copy(update={"premium_index_pct": 0.4519})
    p_by_native = project_leg_funding(bybit_native, side="long", now=now)
    assert p_by_native.premium_source == "exchange_premium"
    assert p_by_native.projected_current_rate_pct == pytest.approx(0.189, abs=0.005)

    # 2) Bybit 1h BTWUSDT（premium = -0.93% → 稳态 (-0.93% + 0.05%)/8 = -0.110%，绝不是 -0.88%）
    bybit_1h = _mk_snap(
        "bybit",
        symbol="BTWUSDT",
        funding_rate_pct=-0.1105,
        funding_interval_hours=1,
        funding_next_time=now + timedelta(minutes=11),
        premium_index_pct=-0.93,
        now=now,
    )
    p_by_1h = project_leg_funding(bybit_1h, side="short", now=now)
    assert p_by_1h.steady_rate_pct == pytest.approx(-0.11, abs=0.005)
    assert p_by_1h.projected_current_rate_pct == pytest.approx(-0.1105, abs=0.005)

    # 3) Bitget 1h & Gate 4h 均按 N/8 缩放且无进度条二次累加
    bitget_1h = _mk_snap(
        "bitget",
        symbol="BTWUSDT",
        funding_rate_pct=-0.155,
        funding_interval_hours=1,
        funding_next_time=now + timedelta(minutes=11),
        premium_index_pct=-1.20,
        now=now,
    )
    p_bg_1h = project_leg_funding(bitget_1h, side="short", now=now)
    assert p_bg_1h.steady_rate_pct == pytest.approx((-1.20 + 0.05) / 8.0, abs=0.005)

    gate_4h = _mk_snap(
        "gate",
        symbol="BTWUSDT",
        funding_rate_pct=-0.65,
        funding_interval_hours=4,
        funding_next_time=next_4h,
        premium_index_pct=-1.30,
        now=now,
    )
    p_gt_4h = project_leg_funding(gate_4h, side="short", now=now)
    assert p_gt_4h.steady_rate_pct == pytest.approx((-1.30 + 0.05) / 2.0, abs=0.005)

    # 4) P1-1：1h 合约周期自适应爬升预警（低估 >= 0.10% 阈值即亮警）及 1h 反弹预警 (>=0.20%)
    bn_1h_ramp = _mk_snap(
        "binance",
        symbol="BTWUSDT",
        funding_rate_pct=-0.02,
        funding_interval_hours=1,
        funding_next_time=now + timedelta(minutes=52),
        premium_index_pct=-2.05,  # steady = (-2.05+0.05)/8 = -0.25% -> projected ≈ -0.219%
        now=now,
    )
    p_ramp = project_leg_funding(bn_1h_ramp, side="short", now=now)
    assert p_ramp.projected_current_rate_pct <= -0.18
    assert p_ramp.twap_ramping_warning is True
    p_recv = project_leg_funding(bn_1h_ramp, side="long", now=now)
    assert p_recv.interval_rebound_warning is True


@pytest.mark.asyncio
async def test_okx_adapter_fetches_index_prices_with_cache_and_backoff() -> None:
    """P1-5：OKX 并发辅拉 index-tickers 补齐 index_price，具备 10s 缓存与失败静默退避。"""
    calls: dict[str, int] = {}
    fail_index = False

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        calls[url] = calls.get(url, 0) + 1
        if "market/tickers?instType=SWAP" in url:
            return httpx.Response(
                200,
                json={
                    "code": "0",
                    "data": [
                        {
                            "instId": "JELLYJELLY-USDT-SWAP",
                            "bidPx": "0.0702",
                            "askPx": "0.0703",
                            "bidSz": "1000",
                            "askSz": "1000",
                            "volCcyQuote24h": "5000000",
                        }
                    ],
                },
            )
        if "public/mark-price" in url:
            return httpx.Response(200, json={"code": "0", "data": [{"instId": "JELLYJELLY-USDT-SWAP", "markPx": "0.0704"}]})
        if "public/open-interest" in url:
            return httpx.Response(200, json={"code": "0", "data": [{"instId": "JELLYJELLY-USDT-SWAP", "oiUsd": "1000000"}]})
        if "market/index-tickers" in url:
            if fail_index:
                return httpx.Response(503, json={"code": "50001"})
            return httpx.Response(200, json={"code": "0", "data": [{"instId": "JELLYJELLY-USDT", "idxPx": "0.07001"}]})
        if "public/funding-rate" in url:
            return httpx.Response(
                200,
                json={
                    "code": "0",
                    "data": [
                        {
                            "instId": "JELLYJELLY-USDT-SWAP",
                            "fundingRate": "0.00183",
                            "premium": "0.006664",
                            "formulaType": "withRate",
                            "method": "current_period",
                            "fundingTime": "1797580800000",
                            "nextFundingTime": "1797595200000",
                            "maxFundingRate": "0.01",
                            "minFundingRate": "-0.01",
                        }
                    ],
                },
            )
        if "public/instruments" in url:
            return httpx.Response(200, json={"code": "0", "data": [{"instId": "JELLYJELLY-USDT-SWAP", "ctVal": "1", "ctMult": "1", "state": "live"}]})
        raise AssertionError(f"unexpected url: {url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter = OKXAdapter(client=client)
        rows1 = await adapter.fetch_future_tickers()
        assert len(rows1) == 1
        assert rows1[0].index_price == pytest.approx(0.07001, abs=1e-7)
        assert rows1[0].premium_index_pct == pytest.approx(0.6664, abs=1e-4)

        idx_url = "https://www.okx.com/api/v5/market/index-tickers?quoteCcy=USDT"
        assert calls[idx_url] == 1
        # 10s 内二次采集命中缓存不再重复拉 1,453 条全量指数
        rows2 = await adapter.fetch_future_tickers()
        assert calls[idx_url] == 1
        assert rows2[0].index_price == pytest.approx(0.07001, abs=1e-7)

        # 上游失败时静默降级绝不阻断主 ticker
        fail_index = True
        adapter._index_refreshed_at = None
        rows3 = await adapter.fetch_future_tickers()
        assert len(rows3) == 1
        assert rows3[0].index_price is None


@pytest.mark.asyncio
async def test_bybit_live_premium_probe_shield_and_four_way_dossier_sync() -> None:
    """P0-2/P0-3：Bybit 原生实时溢价探针并发合并 + 取消隔离，并同步更新 venue_anchor / regime / equilibrium / premium_series_60m。"""
    started = asyncio.Event()
    release = asyncio.Event()
    hits: list[str] = []

    async def fake_get_json(url: str) -> dict:
        hits.append(url)
        started.set()
        await release.wait()
        return {
            "retCode": 0,
            "result": {
                "symbol": "1000PEPEUSDT",
                "list": [["1797572760000", "0.0040", "0.0050", "0.0040", "0.004519"]],
            },
        }

    adapter = BybitAdapter()
    adapter.get_json = fake_get_json  # type: ignore[method-assign]

    # 1) 两路并发，第一路 0.25s 超时退出不得打断第二路共享任务（asyncio.shield）
    t1 = asyncio.create_task(adapter.fetch_live_premium_index_pct("1000PEPEUSDT", timeout_seconds=0.25))
    t2 = asyncio.create_task(adapter.fetch_live_premium_index_pct("1000PEPEUSDT", timeout_seconds=2.0))
    await started.wait()
    res1 = await t1
    assert res1 is None
    release.set()
    res2 = await t2
    assert res2 == pytest.approx(0.4519, abs=1e-5)
    assert len(hits) == 1

    # 2) 接入 TriageDossierService：四处消费点全部同步至 Bybit 原生 0.4519%（而非 mark/index 估算 +0.60%）
    now = datetime(2026, 12, 18, 5, 46, 0, tzinfo=UTC)
    next_4h = now + timedelta(minutes=134)
    bybit_leg = _mk_snap(
        "bybit",
        symbol="PEPEUSDT",
        raw_symbol="1000PEPEUSDT",
        bid=0.0700,
        ask=0.07006,
        funding_rate_pct=0.140,
        funding_interval_hours=4,
        funding_next_time=next_4h,
        mark_price=0.07042,
        index_price=0.07000,  # mark/index 估算为 +0.60%
        now=now,
    )
    okx_leg = _mk_snap(
        "okx",
        symbol="PEPEUSDT",
        raw_symbol="PEPE-USDT-SWAP",
        bid=0.07029,
        ask=0.07035,
        funding_rate_pct=0.183,
        funding_interval_hours=4,
        funding_next_time=next_4h,
        funding_cap_pct=1.0,
        funding_floor_pct=-1.0,
        premium_index_pct=0.6664,
        funding_formula_type="withRate",
        mark_price=0.07045,
        index_price=0.07001,
        now=now,
    )
    store = SnapshotStore()
    store.set_all_markets([bybit_leg, okx_leg])

    ta_svc = SimpleNamespace(adapters={"bybit": adapter})
    app_state = SimpleNamespace(
        snapshot_store=store,
        trade_availability_service=ta_svc,
        premium_funding_memory=RollingPremiumFundingMemory(),
    )
    dossier_svc = TriageDossierService(
        baseline=RollingSpreadBaseline(),
        event_intel=EventIntelContextReader(None),
    )
    spec = DossierRouteSpec(
        symbol="PEPEUSDT",
        pair_type="FF",
        buy_exchange="bybit",
        buy_market_type=MarketType.FUTURE,
        sell_exchange="okx",
        sell_market_type=MarketType.FUTURE,
    )
    dossier = await dossier_svc.build_dossier(app_state, spec, now=now)

    # 校验四处同源一致（且请求的是真实 raw_symbol 1000PEPEUSDT）
    assert any("symbol=1000PEPEUSDT" in u for u in hits)
    bybit_anchor_row = next(r for r in dossier["venue_anchor"]["ladder"] if r["exchange"] == "bybit")
    assert bybit_anchor_row["premium_pct"] == pytest.approx(0.4519, abs=1e-3)
    assert dossier["regime_analysis"]["buy_leg"]["premium_pct"] == pytest.approx(0.4519, abs=1e-3)
    assert dossier["regime_analysis"]["buy_leg"]["premium_source"] == "exchange_premium"
    assert dossier["equilibrium_analysis"]["buy_leg_funding"]["premium_index_pct"] == pytest.approx(0.4519, abs=1e-3)
    assert dossier["equilibrium_analysis"]["buy_leg_funding"]["premium_source"] == "exchange_premium"
    assert dossier["equilibrium_analysis"]["buy_leg_funding"]["projected_current_rate_pct"] == pytest.approx(0.189, abs=0.005)
    assert dossier["premium_series_60m"]["points"][-1]["buy_premium_pct"] == pytest.approx(0.4519, abs=1e-3)


class _FakeConnRepo:
    def __init__(self, items: list[StoredAccountConnection]) -> None:
        self.items = items

    async def list(self) -> list[StoredAccountConnection]:
        return list(self.items)


@pytest.mark.asyncio
async def test_spot_transfers_5_exchanges_hmac_backoff_shield_and_no_secret_leak() -> None:
    """P0-3/P0-4/P1-3/P1-4：5 所充提并发、BN 精简缓存与 shield、OKX/Bybit HMAC 签名与鉴权 60s 退避、改 Key 失效、零密钥泄漏。"""
    master_key = Fernet.generate_key().decode("ascii")
    cipher = Fernet(master_key.encode("ascii"))
    now = datetime(2026, 12, 18, 6, 0, 0, tzinfo=UTC)

    okx_secret = "OKX_TOP_SECRET_999"
    okx_key = "OKX_API_KEY_888"
    okx_pass = "OKX_PASS_777"
    bybit_secret = "BYBIT_TOP_SECRET_666"
    bybit_key = "BYBIT_API_KEY_555"

    def _enc(payload: AccountConnectionSecretPayload) -> str:
        return cipher.encrypt(payload.model_dump_json().encode("utf-8")).decode("ascii")

    # 故意在 OKX 放一条损坏的旧连接 + 一条 PERMISSION_DENIED 期货连接 + 一条健康现货连接，验多连接择优容错
    conns = [
        StoredAccountConnection(
            id="okx_corrupt",
            exchange=AccountConnectionExchange.OKX,
            account_label="corrupt",
            enabled=True,
            include_spot=True,
            include_futures=False,
            credential_hint="****0000",
            encrypted_credentials="not-valid-fernet",
            created_at=now,
            updated_at=now + timedelta(minutes=2),
        ),
        StoredAccountConnection(
            id="okx_bad",
            exchange=AccountConnectionExchange.OKX,
            account_label="bad",
            enabled=True,
            include_spot=False,
            include_futures=True,
            credential_hint="****1111",
            encrypted_credentials=_enc(
                AccountConnectionSecretPayload(api_key="BAD", api_secret="BAD", passphrase="BAD")
            ),
            last_test_state=AccountPositionAccountState.PERMISSION_DENIED,
            created_at=now,
            updated_at=now + timedelta(minutes=1),
        ),
        StoredAccountConnection(
            id="okx_good",
            exchange=AccountConnectionExchange.OKX,
            account_label="good",
            enabled=True,
            include_spot=True,
            include_futures=True,
            credential_hint="****888",
            encrypted_credentials=_enc(
                AccountConnectionSecretPayload(api_key=okx_key, api_secret=okx_secret, passphrase=okx_pass)
            ),
            last_test_state=AccountPositionAccountState.OK,
            created_at=now,
            updated_at=now,
        ),
        StoredAccountConnection(
            id="bybit_good",
            exchange=AccountConnectionExchange.BYBIT,
            account_label="bybit",
            enabled=True,
            include_spot=True,
            include_futures=True,
            credential_hint="****555",
            encrypted_credentials=_enc(
                AccountConnectionSecretPayload(api_key=bybit_key, api_secret=bybit_secret)
            ),
            last_test_state=AccountPositionAccountState.OK,
            created_at=now,
            updated_at=now,
        ),
    ]
    repo = _FakeConnRepo(conns)
    conn_svc = AccountConnectionService(
        repo,  # type: ignore[arg-type]
        master_key=master_key,
        dashboard_password="pw",
    )

    store = SnapshotStore()
    store.set_all_markets([
        _mk_snap("binance", symbol="BTWUSDT", raw_symbol="BTWUSDT", market_type=MarketType.SPOT, now=now),
        _mk_snap("okx", symbol="BTWUSDT", raw_symbol="BTW-USDT", market_type=MarketType.SPOT, now=now),
        _mk_snap("bybit", symbol="BTWUSDT", raw_symbol="BTWUSDT", market_type=MarketType.SPOT, now=now),
        _mk_snap("bitget", symbol="BTWUSDT", raw_symbol="BTWUSDT", market_type=MarketType.SPOT, now=now),
        _mk_snap("gate", symbol="BTWUSDT", raw_symbol="BTW_USDT", market_type=MarketType.SPOT, now=now),
    ])

    call_counts: dict[str, int] = {}
    okx_auth_fail = False
    verified_okx_sig = False
    verified_bybit_sig = False

    def transport_handler(request: httpx.Request) -> httpx.Response:
        nonlocal verified_okx_sig, verified_bybit_sig
        url = str(request.url)
        host = urlparse(url).netloc
        call_counts[host] = call_counts.get(host, 0) + 1

        if "getNetworkCoinAll" in url:
            assert not svc._cache_lock.locked()
            return httpx.Response(
                200,
                json={
                    "code": "000000",
                    "data": [
                        {
                            "coin": "BTW",
                            "trading": True,
                            "depositAllEnable": True,
                            "withdrawAllEnable": True,
                            "hugeUnusedBlob": "X" * 4096,
                            "networkList": [
                                {"network": "BSC", "depositEnable": True, "withdrawEnable": True},
                            ],
                        }
                    ],
                },
            )
        if "okx.com/api/v5/asset/currencies" in url:
            if request.headers.get("OK-ACCESS-KEY") == "BAD":
                return httpx.Response(401, json={"code": "50111", "msg": "Invalid OK-ACCESS-KEY"})
            ts = request.headers["OK-ACCESS-TIMESTAMP"]
            assert ts.endswith("Z")
            assert request.headers["OK-ACCESS-KEY"] == okx_key
            assert request.headers["OK-ACCESS-PASSPHRASE"] == okx_pass
            expected_path = f"{request.url.path}?{request.url.query.decode('ascii')}"
            expected_sig = base64.b64encode(
                hmac.new(okx_secret.encode("utf-8"), f"{ts}GET{expected_path}".encode("utf-8"), hashlib.sha256).digest()
            ).decode("ascii")
            assert request.headers["OK-ACCESS-SIGN"] == expected_sig
            verified_okx_sig = True
            if okx_auth_fail:
                return httpx.Response(401, json={"code": "50113", "msg": "Invalid sign"})
            return httpx.Response(
                200,
                json={
                    "code": "0",
                    "data": [
                        {"ccy": "BTW", "chain": "BTW-ERC20", "canDep": True, "canWd": False},
                    ],
                },
            )
        if "bybit.com/v5/asset/coin/query-info" in url:
            ts = request.headers["X-BAPI-TIMESTAMP"]
            rw = request.headers["X-BAPI-RECV-WINDOW"]
            qs = request.url.query.decode("ascii")
            expected_sig = hmac.new(
                bybit_secret.encode("utf-8"),
                f"{ts}{bybit_key}{rw}{qs}".encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()
            assert request.headers["X-BAPI-KEY" if False else "X-BAPI-API-KEY"] == bybit_key
            assert request.headers["X-BAPI-SIGN"] == expected_sig
            verified_bybit_sig = True
            # P1-3：chainWithdraw="" 必须识别为 unknown(None)，严禁误判为 False(disabled)
            return httpx.Response(
                200,
                json={
                    "retCode": 0,
                    "result": {
                        "rows": [
                            {
                                "coin": "BTW",
                                "chains": [
                                    {"chain": "SOL", "chainType": "SOL", "chainDeposit": "1", "chainWithdraw": ""},
                                ],
                            }
                        ]
                    },
                },
            )
        if "bitget.com/api/v2/spot/public/coins" in url:
            return httpx.Response(
                200,
                json={
                    "code": "00000",
                    "data": [
                        {
                            "coin": "BTW",
                            "chains": [
                                {"chain": "BSC", "rechargeable": "true", "withdrawable": "true"},
                                {"chain": "ETH", "rechargeable": "true", "withdrawable": "false"},
                            ],
                        }
                    ],
                },
            )
        if "gateio.ws/api/v4/spot/currencies" in url:
            return httpx.Response(
                200,
                json={
                    "currency": "BTW",
                    "delisted": False,
                    "chains": [
                        {"name": "BSC", "deposit_disabled": True, "withdraw_disabled": True},
                    ],
                },
            )
        raise AssertionError(f"unexpected url: {url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport_handler)) as client:
        svc = TradeAvailabilityService(
            store,
            [],
            HyperliquidTradeStatusService(store),
            client=client,
            account_connection_service=conn_svc,
        )
        summary = await svc.fetch_spot_transfers_summary("BTWUSDT")
        assert summary["status"] == "ok"
        assert summary["asset"] == "BTW"
        assert verified_okx_sig and verified_bybit_sig
        assert [v["exchange"] for v in summary["venues"]] == list(TRIAGE_TRANSFER_EXCHANGES)

        by_ex = {v["exchange"]: v for v in summary["venues"]}
        assert by_ex["binance"]["deposit_state"] == "enabled"
        assert by_ex["binance"]["withdraw_state"] == "enabled"
        assert by_ex["okx"]["deposit_state"] == "enabled"
        assert by_ex["okx"]["withdraw_state"] == "disabled"
        assert by_ex["okx"]["networks"][0]["network"] == "ERC20"
        # Bybit 空串为 unknown 而非 disabled
        assert by_ex["bybit"]["deposit_state"] == "enabled"
        assert by_ex["bybit"]["withdraw_state"] == "unknown"
        assert by_ex["bitget"]["withdraw_state"] == "partial"
        assert by_ex["gate"]["deposit_state"] == "disabled"
        assert by_ex["gate"]["withdraw_state"] == "disabled"
        assert summary["any_suspended"] is True
        assert set(summary["suspended_exchanges"]) == {"okx", "gate"}

        # Binance 缓存仅存精简 dict（不含 4KB hugeUnusedBlob 原 JSON）
        cached_bn = svc._cache["binance:spot:transfer-assets"][2]
        assert isinstance(cached_bn, dict)
        assert "BTW" in cached_bn
        assert "hugeUnusedBlob" not in repr(cached_bn)

        # P1-4：只读 Key 查询的 OKX 必须保持 publicly_queryable=False
        okx_spot_m = _mk_snap("okx", symbol="BTWUSDT", raw_symbol="BTW-USDT", market_type=MarketType.SPOT, now=now)
        okx_direct = await svc._transfer_okx(okx_spot_m)
        assert okx_direct.publicly_queryable is False
        assert okx_direct.withdraw_state == TransferAvailabilityState.DISABLED

        # 鉴权失败 60s 负缓存 + 零密钥泄漏 + 更新连接 updated_at 立即失效缓存
        okx_auth_fail = True
        svc._cache.clear()
        calls_before = call_counts.get("www.okx.com", 0)
        q1, st1 = await svc._query_okx_asset("BTW", has_spot_market=True)
        assert q1 == "auth_error"
        # okx_good(401) + 回退 okx_bad(401) 共 2 次请求后双双进入 60s 退避
        assert call_counts["www.okx.com"] == calls_before + 2
        assert okx_secret not in repr(st1) and okx_key not in repr(st1) and okx_pass not in repr(st1)
        # 冷却期内二次调用不再打网
        q2, _ = await svc._query_okx_asset("BTW", has_spot_market=True)
        assert q2 == "auth_error"
        assert call_counts["www.okx.com"] == calls_before + 2
        # 更新连接时间戳后立即脱离旧冷却并恢复查询
        okx_auth_fail = False
        repo.items[2] = repo.items[2].model_copy(update={"updated_at": now + timedelta(minutes=5)})
        q3, st3 = await svc._query_okx_asset("BTW", has_spot_market=True)
        assert q3 == "ok"
        assert st3.deposit_state == TransferAvailabilityState.ENABLED
        assert call_counts["www.okx.com"] == calls_before + 3


@pytest.mark.asyncio
async def test_spot_transfers_kava_multiplier_no_spot_tradfi_and_soft_warning_only() -> None:
    """P0-1/P1-3/A3：KAVA 不切 AVA、1000SATS 跨所独立解析、Gate 400/未上现货/TradFi 不误报停充提、软提醒绝不阻断建暂停卡。"""
    # 1) 基币解析防串台
    assert _extract_symbol_base_candidates("KAVAUSDT") == ("KAVA", ["KAVA"])
    assert _extract_symbol_base_candidates("1INCHUSDT") == ("1INCH", ["1INCH"])
    assert _extract_symbol_base_candidates("KPEPEUSDT") == ("PEPE", ["KPEPE", "PEPE"])
    assert _extract_symbol_base_candidates("1000SATSUSDT") == ("SATS", ["1000SATS", "SATS"])

    now = datetime(2026, 12, 18, 6, 0, 0, tzinfo=UTC)
    store = SnapshotStore()
    # Binance 现货名为 1000SATSUSDT，Gate 现货名为 SATS_USDT，Bitget 未上现货
    bn_spot = _mk_snap("binance", symbol="1000SATSUSDT", raw_symbol="1000SATSUSDT", market_type=MarketType.SPOT, now=now)
    gt_spot = _mk_snap("gate", symbol="SATSUSDT", raw_symbol="SATS_USDT", market_type=MarketType.SPOT, now=now)
    bn_fut = _mk_snap("binance", symbol="1000SATSUSDT", raw_symbol="1000SATSUSDT", market_type=MarketType.FUTURE, bid=0.0002, ask=0.000201, now=now)
    gt_fut = _mk_snap("gate", symbol="1000SATSUSDT", raw_symbol="1000SATS_USDT", market_type=MarketType.FUTURE, bid=0.000205, ask=0.000206, now=now)
    store.set_all_markets([bn_spot, gt_spot, bn_fut, gt_fut])

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "getNetworkCoinAll" in url:
            return httpx.Response(
                200,
                json={
                    "code": "000000",
                    "data": [
                        {
                            "coin": "1000SATS",
                            "trading": True,
                            "networkList": [{"network": "BTC", "depositEnable": True, "withdrawEnable": False}],
                        },
                        {
                            "coin": "GHOST",
                            "trading": False,
                            "networkList": [{"network": "ERC20", "depositEnable": False, "withdrawEnable": False}],
                        },
                    ],
                },
            )
        if "gateio.ws/api/v4/spot/currencies/" in url:
            if url.endswith("/SATS"):
                return httpx.Response(
                    200,
                    json={"currency": "SATS", "delisted": False, "chains": [{"name": "BTC", "deposit_disabled": False, "withdraw_disabled": False}]},
                )
            return httpx.Response(400, json={"label": "INVALID_CURRENCY"})
        if "bitget.com/api/v2/spot/public/coins" in url:
            coin = parse_qs(urlparse(url).query).get("coin", [""])[0]
            if coin == "SATS":
                return httpx.Response(200, json={"code": "00000", "data": []})
            return httpx.Response(200, json={"code": "00000", "data": []})
        raise AssertionError(f"unexpected url: {url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        svc = TradeAvailabilityService(
            store,
            [],
            HyperliquidTradeStatusService(store),
            client=client,
            account_connection_service=None,
        )
        # 2) 1000SATSUSDT：BN 命中 1000SATS(停提)、Gate 命中 SATS(全开)、Bitget 无现货(no_spot)、OKX/Bybit 未配 Key(needs_key)
        res = await svc.fetch_spot_transfers_summary("1000SATSUSDT", reference_market=bn_fut)
        by_ex = {v["exchange"]: v for v in res["venues"]}
        assert by_ex["binance"]["asset"] == "1000SATS"
        assert by_ex["binance"]["query_status"] == "ok"
        assert by_ex["binance"]["withdraw_state"] == "disabled"
        assert by_ex["gate"]["asset"] == "SATS"
        assert by_ex["gate"]["query_status"] == "ok"
        assert by_ex["gate"]["deposit_state"] == "enabled"
        assert by_ex["bitget"]["query_status"] == "no_spot"
        assert by_ex["okx"]["query_status"] == "needs_key"
        assert by_ex["bybit"]["query_status"] == "needs_key"
        assert res["suspended_exchanges"] == ["binance"]

        # 3) 未上现货的 GHOST（BN trading=False 残壳 + Gate 400）：全返回 no_spot，绝不触发 suspended
        ghost_res = await svc.fetch_spot_transfers_summary("GHOSTUSDT")
        g_by_ex = {v["exchange"]: v for v in ghost_res["venues"]}
        assert g_by_ex["binance"]["query_status"] == "no_spot"
        assert g_by_ex["gate"]["query_status"] == "no_spot"
        assert ghost_res["any_suspended"] is False

        # 4) TradFi / HIP-3 标的（xyz:NVDA）：零网络请求直接返回 no_spot
        nvda_ref = _mk_snap(
            "hyperliquid",
            symbol="NVDAUSDT",
            raw_symbol="xyz:NVDA",
            dex="xyz",
            tradfi_underlying_type="EQUITY",
            now=now,
        )
        nvda_res = await svc.fetch_spot_transfers_summary("NVDAUSDT", reference_market=nvda_ref)
        assert all(v["query_status"] == "no_spot" for v in nvda_res["venues"])
        assert nvda_res["any_suspended"] is False

        # 5) TriageDossierService 软提醒验证：命中套利腿 BN 停提仅进 soft_warnings，绝不进 hard_flags、绝不阻断建卡
        app_state = SimpleNamespace(
            snapshot_store=store,
            trade_availability_service=svc,
            premium_funding_memory=RollingPremiumFundingMemory(),
        )
        dossier_svc = TriageDossierService(
            baseline=RollingSpreadBaseline(),
            event_intel=EventIntelContextReader(None),
        )
        spec = DossierRouteSpec(
            symbol="1000SATSUSDT",
            pair_type="FF",
            buy_exchange="binance",
            buy_market_type=MarketType.FUTURE,
            sell_exchange="gate",
            sell_market_type=MarketType.FUTURE,
        )
        dossier = await dossier_svc.build_dossier(app_state, spec, now=now)
        soft_codes = {f["code"] for f in dossier["verdict"]["soft_warnings"]}
        hard_codes = {f["code"] for f in dossier["verdict"]["hard_flags"]}
        assert "SPOT_TRANSFER_SUSPENDED_ROUTE" in soft_codes
        assert "SPOT_TRANSFER_SUSPENDED_ROUTE" not in hard_codes
        assert dossier["spot_transfers"]["any_suspended"] is True
        assert dossier["astro_context"]["recommended_params"]["can_create_paused"] is True


@pytest.mark.asyncio
async def test_redteam_p1_p2_fixes_signed_sanitize_multi_conn_fallback_gate_neg_cache_and_peer_bybit() -> None:
    """红队 P1-1..4 / P2-1 回归：非 HTTPError 脱敏、多连接回退、Gate 400 负缓存+多候选穿透+trade_disabled 残壳、非 Bybit 路线同币探针。"""
    master_key = Fernet.generate_key().decode("ascii")
    cipher = Fernet(master_key.encode("ascii"))
    now = datetime(2026, 12, 18, 6, 15, 0, tzinfo=UTC)

    def _enc(payload: AccountConnectionSecretPayload) -> str:
        return cipher.encrypt(payload.model_dump_json().encode("utf-8")).decode("ascii")

    # P1-2：OKX 第 1 条连接报 50120 进退避后，必须同次自动回退第 2 条健康连接
    conns = [
        StoredAccountConnection(
            id="okx_primary_no_asset_perm",
            exchange=AccountConnectionExchange.OKX,
            account_label="p1",
            enabled=True,
            include_spot=True,
            include_futures=True,
            credential_hint="****1111",
            encrypted_credentials=_enc(
                AccountConnectionSecretPayload(api_key="KEY_NO_PERM", api_secret="SEC_1", passphrase="PASS_1")
            ),
            last_test_state=AccountPositionAccountState.OK,
            created_at=now,
            updated_at=now + timedelta(minutes=2),
        ),
        StoredAccountConnection(
            id="okx_backup_healthy",
            exchange=AccountConnectionExchange.OKX,
            account_label="p2",
            enabled=True,
            include_spot=True,
            include_futures=True,
            credential_hint="****2222",
            encrypted_credentials=_enc(
                AccountConnectionSecretPayload(api_key="KEY_BACKUP_OK", api_secret="SEC_2", passphrase="PASS_2")
            ),
            last_test_state=AccountPositionAccountState.OK,
            created_at=now,
            updated_at=now + timedelta(minutes=1),
        ),
    ]
    conn_svc = AccountConnectionService(_FakeConnRepo(conns), master_key=master_key, dashboard_password="pw")  # type: ignore[arg-type]
    store = SnapshotStore()
    store.set_all_markets([
        _mk_snap("gate", symbol="1000PEPEUSDT", raw_symbol="1000PEPE_USDT", market_type=MarketType.SPOT, now=now),
    ])

    gate_calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "okx.com/api/v5/asset/currencies" in url:
            if request.headers.get("OK-ACCESS-KEY") == "KEY_NO_PERM":
                return httpx.Response(200, json={"code": "50120", "msg": "Permission denied"})
            return httpx.Response(
                200,
                json={"code": "0", "data": [{"ccy": "PEPE", "chain": "PEPE-ERC20", "canDep": True, "canWd": True}]},
            )
        if "gateio.ws/api/v4/spot/currencies/" in url:
            gate_calls.append(url)
            if url.endswith("/1000PEPE"):
                return httpx.Response(400, json={"label": "INVALID_CURRENCY"})
            if url.endswith("/PEPE"):
                return httpx.Response(
                    200,
                    json={"currency": "PEPE", "delisted": False, "trade_disabled": False, "chains": [{"name": "ERC20", "deposit_disabled": False, "withdraw_disabled": False}]},
                )
            if url.endswith("/DEADCOIN"):
                return httpx.Response(
                    200,
                    json={"currency": "DEADCOIN", "delisted": False, "trade_disabled": True, "chains": [{"name": "ERC20", "deposit_disabled": True, "withdraw_disabled": True}]},
                )
            return httpx.Response(400, json={"label": "INVALID_CURRENCY"})
        raise AssertionError(f"unexpected url: {url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        svc = TradeAvailabilityService(
            store,
            [],
            HyperliquidTradeStatusService(store),
            client=client,
            account_connection_service=conn_svc,
        )
        # P1-1：非 ASCII header 触发 ValueError/UnicodeEncodeError 时必须剥离明文头与 __cause__
        with pytest.raises(RuntimeError) as exc_info:
            await svc._fetch_signed_json(
                "https://www.okx.com/api/v5/asset/currencies?ccy=PEPE",
                headers={"OK-ACCESS-KEY": "中文秘密KEY_999"},
            )
        assert "中文秘密KEY_999" not in str(exc_info.value)
        assert exc_info.value.__cause__ is None

        # P1-2：OKX 首条 50120 自动回退第 2 条健康连接
        q_okx, st_okx = await svc._query_okx_asset("PEPE", has_spot_market=True)
        assert q_okx == "ok"
        assert st_okx.deposit_state == TransferAvailabilityState.ENABLED
        assert any(k[0] == "okx" and "okx_primary_no_asset_perm" in k[1] for k in svc._auth_backoff_until)

        # P1-4：has_spot=True 且首候选 1000PEPE 返回 Gate 400 时，必须穿透到次候选 PEPE 成功，且 1000PEPE 400 进 60s 负缓存不再重打
        res1 = await svc.fetch_spot_transfers_summary("1000PEPEUSDT", exchanges=("gate",))
        assert res1["venues"][0]["query_status"] == "ok"
        assert res1["venues"][0]["asset"] == "PEPE"
        assert res1["venues"][0]["deposit_state"] == "enabled"
        calls_after_first = len(gate_calls)
        res2 = await svc.fetch_spot_transfers_summary("1000PEPEUSDT", exchanges=("gate",))
        assert res2["venues"][0]["asset"] == "PEPE"
        assert len(gate_calls) == calls_after_first  # 1000PEPE 400 与 PEPE 均命中 60s 缓存

        # P2-2：Gate 未上现货且 trade_disabled=True 残壳归类为 no_spot，不触发 suspended
        dead = await svc.fetch_spot_transfers_summary("DEADCOINUSDT", exchanges=("gate",))
        assert dead["venues"][0]["query_status"] == "no_spot"
        assert dead["any_suspended"] is False

    # P2-1：非 Bybit 套利路线（BN -> OKX）查看跨所表时，peer_markets 中的 Bybit 永续行同样刷新原生溢价
    bn_leg = _mk_snap("binance", symbol="JELLYJELLYUSDT", bid=0.0700, ask=0.0701, mark_price=0.0704, index_price=0.0700, now=now)
    okx_leg = _mk_snap("okx", symbol="JELLYJELLYUSDT", raw_symbol="JELLYJELLY-USDT-SWAP", bid=0.0702, ask=0.0703, premium_index_pct=0.66, index_price=0.07001, now=now)
    bybit_peer = _mk_snap("bybit", symbol="JELLYJELLYUSDT", raw_symbol="JELLYJELLYUSDT", bid=0.0701, ask=0.0702, mark_price=0.07042, index_price=0.0700, now=now)
    peer_store = SnapshotStore()
    peer_store.set_all_markets([bn_leg, okx_leg, bybit_peer])
    bybit_adapter = BybitAdapter()

    async def fake_bybit_kline(url: str) -> dict:
        return {"retCode": 0, "result": {"list": [["1797572760000", "0.0045", "0.0045", "0.0045", "0.004519"]]}}

    bybit_adapter.get_json = fake_bybit_kline  # type: ignore[method-assign]
    app_state = SimpleNamespace(
        snapshot_store=peer_store,
        trade_availability_service=SimpleNamespace(adapters={"bybit": bybit_adapter}),
        premium_funding_memory=RollingPremiumFundingMemory(),
    )
    dossier = await TriageDossierService(
        baseline=RollingSpreadBaseline(),
        event_intel=EventIntelContextReader(None),
    ).build_dossier(
        app_state,
        DossierRouteSpec(
            symbol="JELLYJELLYUSDT",
            pair_type="FF",
            buy_exchange="binance",
            buy_market_type=MarketType.FUTURE,
            sell_exchange="okx",
            sell_market_type=MarketType.FUTURE,
        ),
        now=now,
    )
    bybit_row = next(r for r in dossier["venue_anchor"]["ladder"] if r["exchange"] == "bybit")
    assert bybit_row["premium_pct"] == pytest.approx(0.4519, abs=1e-3)

