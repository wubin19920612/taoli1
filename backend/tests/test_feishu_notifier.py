from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.models.alert import AlertRule, AlertSeverity
from app.models.market import MarketType
from app.models.opportunity import Opportunity, OpportunityType
from app.models.settings import AlertMessageTemplateSettings
from app.services.alert_messages import build_alert_message, build_big_spread_message
from app.services.big_spread_alert import BIG_SPREAD_RULE_ID
from app.services.feishu import FeishuConfig, FeishuNotifier


def make_opportunity() -> Opportunity:
    return Opportunity(
        id="opp-1",
        type=OpportunityType.FF,
        symbol="BTCUSDT",
        buy_exchange="binance",
        buy_market_type=MarketType.FUTURE,
        sell_exchange="okx",
        sell_market_type=MarketType.FUTURE,
        open_spread_pct=0.8,
        close_spread_pct=0.5,
        fee_adjusted_open_pct=0.6,
        spread_width_pct=0.3,
        buy_bid=99.0,
        buy_ask=100.0,
        sell_bid=100.8,
        sell_ask=101.0,
        buy_volume_24h_usdt=10_000_000,
        sell_volume_24h_usdt=12_000_000,
        funding_rate_buy_pct=0.01,
        funding_rate_sell_pct=-0.02,
        funding_next_rate_buy_pct=0.015,
        funding_next_rate_sell_pct=0.025,
        funding_next_time_buy=datetime(2026, 5, 15, 8, 0, tzinfo=UTC),
        funding_next_time_sell=datetime(2026, 5, 15, 8, 0, tzinfo=UTC),
        net_funding_pct=-0.03,
        net_funding_next_pct=0.01,
        buy_funding_interval_hours=8,
        sell_funding_interval_hours=8,
        net_funding_hourly_pct=-0.00375,
        net_funding_daily_pct=-0.09,
        net_funding_next_hourly_pct=0.00125,
        net_funding_next_daily_pct=0.03,
        mark_index_diff_buy_pct=0.01,
        mark_index_diff_sell_pct=0.02,
        risk_labels=["FUNDING_AGAINST"],
        last_seen_at=datetime(2026, 5, 15, 2, 0, tzinfo=UTC),
    )


def test_build_payload_explains_rule_parameters() -> None:
    rule = AlertRule(
        name="FF 价差",
        severity=AlertSeverity.WARNING,
        types=["FF"],
        include_exchanges=["binance"],
        exclude_exchanges=["gate"],
        include_symbols=["BTCUSDT"],
        exclude_symbols=["BADUSDT"],
        min_open_spread_pct=0.5,
        min_fee_adjusted_open_pct=0.25,
        min_volume_24h_usdt=1_000_000,
        max_data_age_seconds=600,
        excluded_risk_labels=["LOW_VOLUME"],
        consecutive_hits=3,
        cooldown_seconds=300,
    )
    notifier = FeishuNotifier(FeishuConfig(webhook_url=""))

    observations = [
        SimpleNamespace(
            observed_at=datetime(2026, 5, 15, 1, 59, 44, tzinfo=UTC),
            open_spread_pct=0.72,
            fee_adjusted_open_pct=0.52,
            funding_edge_pct=0.03,
            combined_open_edge_pct=0.55,
            net_funding_pct=-0.03,
            net_funding_next_pct=0.01,
        ),
        SimpleNamespace(
            observed_at=datetime(2026, 5, 15, 1, 59, 52, tzinfo=UTC),
            open_spread_pct=0.80,
            fee_adjusted_open_pct=0.60,
            funding_edge_pct=0.03,
            combined_open_edge_pct=0.63,
            net_funding_pct=-0.03,
            net_funding_next_pct=0.01,
        ),
    ]

    payload = notifier._build_payload(
        rule,
        make_opportunity(),
        "https://example.com",
        observations=observations,
    )
    text = payload["content"]["text"]
    assert text == build_alert_message(rule, make_opportunity(), "https://example.com", observations=observations)

    assert "【告警触发】" in text
    assert "规则：FF 价差" in text
    assert "等级：warning（普通告警）" in text
    assert "套利类型：FF（永续买入 / 永续卖出）" in text
    assert "包含交易所：binance" in text
    assert "排除交易所：gate" in text
    assert "包含标的：BTCUSDT" in text
    assert "排除标的：继承实时机会页隐藏黑名单" in text
    assert "开仓阈值：>= 0.500%" in text
    assert "综合开仓阈值：>= 0.250%" in text
    assert "最低成交额：>= 1000K USDT" in text
    assert "数据时效：<= 600s" in text
    assert "排除风险：LOW_VOLUME" in text
    assert "连续命中：3 次" in text
    assert "冷却时间：300s" in text
    assert "【行情快照】" in text
    assert "买入腿：binance 合约" in text
    assert "卖出腿：okx 合约" in text
    assert "价差对：BTCUSDT | binance 合约 -> okx 合约" in text
    assert "方向：买入 binance 合约 BTCUSDT，卖出 okx 合约 BTCUSDT" in text
    assert "价差：开仓 0.800% / 平仓 0.500%" in text
    assert "资金费率差（周期）：当前 -0.03% / 预测 0.01%" in text
    assert "结算周期：8h / 8h" in text
    assert "综合开仓：0.610%" in text
    assert "资金费率：0.01% / -0.02%" in text
    assert "【连续监测】" in text
    assert "1. 09:59:44 | 价差 0.720% | 净估算 0.520% | 资金差（周期） 0.03% | 综合 0.550%" in text
    assert "2. 09:59:52 | 价差 0.800% | 净估算 0.600% | 资金差（周期） 0.03% | 综合 0.630%" in text
    assert "风险：FUNDING_AGAINST" in text


def test_build_payload_can_use_prebuilt_alert_text() -> None:
    rule = AlertRule(name="FF spread")
    notifier = FeishuNotifier(FeishuConfig(webhook_url=""))

    payload = notifier._build_payload(
        rule,
        make_opportunity(),
        "",
        prebuilt_text="custom alert\n\nAstro: 已创建暂停卡片 BTC FF binance->okx，禁开=true",
    )

    assert payload["content"]["text"] == (
        "custom alert\n\nAstro: 已创建暂停卡片 BTC FF binance->okx，禁开=true"
    )


@pytest.mark.asyncio
async def test_notifier_raises_without_creating_http_client_when_webhook_is_missing() -> None:
    notifier = FeishuNotifier(FeishuConfig(webhook_url=""))

    with pytest.raises(RuntimeError, match="webhook is not configured"):
        await notifier.send_text("fail")

    assert notifier._client is None


def test_alert_message_falls_back_to_current_cycle_when_next_funding_is_missing() -> None:
    rule = AlertRule(name="interval adjusted")
    opportunity = make_opportunity().model_copy(
        update={
            "funding_rate_buy_pct": 0.08,
            "funding_rate_sell_pct": 0.02,
            "funding_next_rate_buy_pct": None,
            "funding_next_rate_sell_pct": None,
            "net_funding_pct": -0.06,
            "net_funding_next_pct": None,
            "buy_funding_interval_hours": 8,
            "sell_funding_interval_hours": 1,
            "net_funding_hourly_pct": 0.01,
            "net_funding_daily_pct": 0.24,
            "net_funding_next_hourly_pct": None,
            "net_funding_next_daily_pct": None,
        }
    )

    text = build_alert_message(rule, opportunity)

    assert "资金费率差（异周期原值相减）：当前 -0.06% / 各腿下次结算估算 -0.06%" in text
    assert "买入腿、卖出腿缺预测，按当前费率代入" in text
    assert "同口径资金差（按小时线性估算）：当前 +0.010%/h / 下期 +0.010%/h" in text
    assert "结算周期：买入 8h / 卖出 1h" in text
    assert "综合开仓（含异周期原值资金差）：0.540%" in text
    assert "资金费率差（日化）" not in text


def test_alert_message_explains_mixed_settlement_cycles_and_observations() -> None:
    opportunity = make_opportunity().model_copy(
        update={
            "symbol": "CVCUSDT",
            "buy_exchange": "bitget",
            "sell_exchange": "gate",
            "fee_adjusted_open_pct": 0.896,
            "funding_rate_buy_pct": -0.83,
            "funding_rate_sell_pct": -0.17,
            "funding_next_rate_buy_pct": None,
            "funding_next_rate_sell_pct": -0.17,
            "net_funding_pct": 0.66,
            "net_funding_next_pct": None,
            "buy_funding_interval_hours": 4,
            "sell_funding_interval_hours": 1,
            "funding_next_time_buy": datetime(2026, 9, 15, 12, 0, tzinfo=UTC),
            "funding_next_time_sell": datetime(2026, 9, 15, 9, 0, tzinfo=UTC),
        }
    )
    observations = [
        SimpleNamespace(
            observed_at=datetime(2026, 9, 15, 8, 7, tzinfo=UTC),
            open_spread_pct=1.044,
            fee_adjusted_open_pct=0.896,
            funding_edge_pct=0.66,
            combined_open_edge_pct=1.556,
        )
    ]

    text = build_alert_message(AlertRule(name="CVC FF"), opportunity, observations=observations)

    assert "当前资金费率（每腿每次结算）：买入 bitget -0.83%/4h；卖出 gate -0.17%/1h" in text
    assert "预测资金费率（每腿每次结算）：买入 bitget -/4h；卖出 gate -0.17%/1h" in text
    assert "资金费率差（异周期原值相减）：当前 +0.66% / 各腿下次结算估算 +0.66%" in text
    assert "买入腿缺预测，按当前费率代入" in text
    assert "同口径资金差（按小时线性估算）：当前 +0.038%/h / 下期 +0.038%/h" in text
    assert "下一次结算：买入 20:00 / 卖出 17:00" in text
    assert "结算周期：买入 4h / 卖出 1h" in text
    assert "综合开仓（含异周期原值资金差）：1.556%" in text
    assert "资金差（异周期原值） 0.66% | 综合（含异周期原值差） 1.556%" in text
    assert "不代表同一持仓时长的实际收益" in text


def test_alert_message_formats_market_times_in_utc_plus_8() -> None:
    rule = AlertRule(name="local time alert")
    observations = [
        SimpleNamespace(
            observed_at=datetime(2026, 5, 15, 1, 59, 44, tzinfo=UTC),
            open_spread_pct=0.72,
            fee_adjusted_open_pct=0.52,
            funding_edge_pct=0.03,
            combined_open_edge_pct=0.55,
            net_funding_pct=-0.03,
            net_funding_next_pct=0.01,
        )
    ]

    text = build_alert_message(rule, make_opportunity(), observations=observations)

    assert "下一次结算：16:00 / 16:00" in text
    assert "1. 09:59:44 |" in text
    assert "下一次结算：08:00 / 08:00" not in text
    assert "1. 01:59:44 |" not in text


def test_build_payload_honors_alert_message_template_blocks() -> None:
    rule = AlertRule(
        name="compact alert",
        severity=AlertSeverity.WARNING,
        types=["FF"],
        min_open_spread_pct=0.5,
        min_fee_adjusted_open_pct=0.25,
        min_volume_24h_usdt=1_000_000,
    )
    template = AlertMessageTemplateSettings(
        format="detailed",
        include_rule_details=False,
        include_funding=False,
        include_volume=False,
        include_risk=False,
        include_observations=False,
        include_dashboard_link=False,
    )
    observations = [
        SimpleNamespace(
            observed_at=datetime(2026, 5, 15, 1, 59, 44, tzinfo=UTC),
            open_spread_pct=0.72,
            fee_adjusted_open_pct=0.52,
            funding_edge_pct=0.01,
            combined_open_edge_pct=0.53,
            net_funding_pct=-0.03,
            net_funding_next_pct=0.01,
        )
    ]
    notifier = FeishuNotifier(FeishuConfig(webhook_url=""))

    payload = notifier._build_payload(
        rule,
        make_opportunity(),
        "https://example.com",
        observations=observations,
        template=template,
    )

    text = payload["content"]["text"]
    assert "【告警触发】" in text
    assert "compact alert" in text
    assert "价差对：BTCUSDT | binance 合约 -> okx 合约" in text
    assert "开仓 0.800%" in text
    assert "【规则参数】" not in text
    assert "资金费率" not in text
    assert "成交额" not in text
    assert "风险" not in text
    assert "【连续监测】" not in text
    assert "Dashboard" not in text


class FakeFeishuOpenClient:
    def __init__(
        self,
        token_payload: dict | None = None,
        message_payload: dict | None = None,
        urgent_payload: dict | None = None,
    ):
        self.requests: list[tuple[str, str, dict | None, dict | None]] = []
        self.token_payload = token_payload or {
            "code": 0,
            "tenant_access_token": "tenant-token",
            "expire": 7200,
        }
        self.message_payload = message_payload or {
            "code": 0,
            "data": {"message_id": "om-message-id"},
        }
        self.urgent_payload = urgent_payload or {
            "code": 0,
            "data": {"invalid_user_id_list": []},
        }

    async def post(self, url: str, **kwargs):
        self.requests.append(("POST", url, kwargs.get("json"), kwargs.get("headers")))
        if url.endswith("/auth/v3/tenant_access_token/internal"):
            return FakeFeishuResponse(self.token_payload)
        if "/im/v1/messages" in url:
            return FakeFeishuResponse(self.message_payload)
        return FakeFeishuResponse({"code": 0})

    async def patch(self, url: str, **kwargs):
        self.requests.append(("PATCH", url, kwargs.get("json"), kwargs.get("headers")))
        return FakeFeishuResponse(self.urgent_payload)


class FakeFeishuResponse:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return self.payload


class FakeFeishuWebhookClient:
    def __init__(self, payload):
        self.payload = payload
        self.requests: list[tuple[str, dict]] = []

    async def post(self, url: str, **kwargs):
        self.requests.append((url, kwargs["json"]))
        return FakeFeishuResponse(self.payload)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "title,kind",
    [
        ("[BINANCE] 上币公告", "announcement"),
        ("[OKX] 上币快到时间提醒", "announcement"),
        ("【方程式·方程式新闻】消息", "eqn_news"),
        ("[Phone price alert] BTC 资金费率提醒", "price"),
        ("【价格提醒】BTCUSDT", "price"),
        ("【资金费率提醒】BTCUSDT", "funding"),
        ("taoli1 登录成功", "auth"),
        ("[交易可用性恢复] gate / futures / BTC_USDT", "trade_status"),
        ("[Hyperliquid 增仓恢复] xyz:ANT (xyz)", "trade_status"),
        ("⚠️ [BINANCE] BTCUSDT 指数成分变更", "index_component"),
        ("【溢价】BTCUSDT · 3所", "premium"),
        ("[Astro 预建] 已创建暂停卡片", "general"),
        ("【价格提醒】BTCUSDT 出现大价差", "price"),
        ("大价差提醒", "general"),
        ("市场监控 【大价差】BTC", "general"),
    ],
)
async def test_send_text_records_category_and_queues_redacted_copy(title, kind):
    client = FakeFeishuWebhookClient({"code": 0})
    notifier = FeishuNotifier(FeishuConfig(webhook_url="https://test.invalid/hook"), client)
    notifier.event_repo = SimpleNamespace(record=AsyncMock())
    notifier.mobile_push = SimpleNamespace(queue_feishu=Mock())
    message = f"{title}\n链接: https://test.invalid/signed"
    redacted = message if kind in ("announcement", "eqn_news") else f"{title}\n链接: [链接]"

    await notifier.send_text(message)
    await notifier.aclose()

    assert client.requests[0][1]["content"]["text"] == message
    notifier.event_repo.record.assert_awaited_once_with(
        kind=kind, title=title, body=redacted, symbol=None, level="normal",
    )
    notifier.mobile_push.queue_feishu.assert_called_once_with(kind, title, redacted, urgent=False)


@pytest.mark.asyncio
@pytest.mark.parametrize(("heading", "kind", "title"), [
    ("[GATE] 公告", "announcement", "[GATE] " + "测试公告" * 50),
    ("[BINANCE（eqn.news）] 上币公告", "announcement", "[BINANCE] " + "测试公告" * 50),
    ("【方程式·方程式新闻】消息", "eqn_news", "【方程式·方程式新闻】消息"),
])
async def test_news_journal_and_push_preserve_public_link_and_hide_credentials(heading, kind, title):
    webhook_url = "https://test.invalid/hook?token=private-webhook"
    client = FakeFeishuWebhookClient({"code": 0})
    notifier = FeishuNotifier(FeishuConfig(webhook_url=webhook_url, app_secret="private-app"), client)
    notifier.event_repo = SimpleNamespace(record=AsyncMock())
    notifier.mobile_push = SimpleNamespace(queue_feishu=Mock())
    article = (
        "https://test.invalid/article?lang=zh&sign=private-sign&Signature=private-sig"
        "&%74oken=private-token&key=private-key&secret=private-secret&auth=private-auth"
        "&X-Amz-Signature=private-amz&apiKey=private-api&from=mobile#article"
    )
    expected_article = (
        "https://test.invalid/article?lang=zh&sign=[已隐藏]&Signature=[已隐藏]"
        "&%74oken=[已隐藏]&key=[已隐藏]&secret=[已隐藏]&auth=[已隐藏]"
        "&X-Amz-Signature=[已隐藏]&apiKey=[已隐藏]&from=mobile#article"
    )
    content = f"{heading}\n标题: {'测试公告' * 50}\n链接: "
    message = f"{content}{article}\n{webhook_url}\nprivate-app"
    expected_body = f"{content}{expected_article}\n[已隐藏]\n[已隐藏]"

    await notifier.send_text(message)
    await notifier.aclose()

    assert client.requests[0][1]["content"]["text"] == message
    notifier.event_repo.record.assert_awaited_once_with(
        kind=kind, title=title[:160], body=expected_body, symbol=None, level="normal",
    )
    notifier.mobile_push.queue_feishu.assert_called_once_with(kind, title[:160], expected_body, urgent=False)


@pytest.mark.asyncio
async def test_send_alert_queues_spread_and_isolates_push_error(caplog):
    client = FakeFeishuWebhookClient({"code": 0})
    notifier = FeishuNotifier(FeishuConfig(webhook_url="https://test.invalid/hook"), client)
    notifier.event_repo = SimpleNamespace(record=AsyncMock())
    notifier.mobile_push = SimpleNamespace(queue_feishu=Mock(side_effect=RuntimeError("private")))

    await notifier.send_alert(AlertRule(name="FF spread"), make_opportunity())
    await notifier.aclose()

    message = client.requests[0][1]["content"]["text"]
    title = message.splitlines()[0]
    notifier.event_repo.record.assert_awaited_once_with(
        kind="spread", title=title, body=message, symbol="BTCUSDT", level="normal",
    )
    notifier.mobile_push.queue_feishu.assert_called_once_with(
        "spread", title, message, urgent=False,
    )
    assert "Failed to record mobile alert event" in caplog.text
    assert "private" not in caplog.text


@pytest.mark.asyncio
async def test_send_alert_big_spread_rule_classifies_title_without_prefix():
    client = FakeFeishuWebhookClient({"code": 0})
    notifier = FeishuNotifier(FeishuConfig(webhook_url="https://test.invalid/hook"), client)
    notifier.event_repo = SimpleNamespace(record=AsyncMock())
    notifier.mobile_push = SimpleNamespace(queue_big_spread=Mock(), queue_feishu=Mock())
    title = "BTC 开平价差提醒"

    await notifier.send_alert(
        AlertRule(id=BIG_SPREAD_RULE_ID, name="FF spread"), make_opportunity(), prebuilt_text=title,
    )
    await notifier.aclose()

    notifier.event_repo.record.assert_awaited_once_with(
        kind="big_spread", title=title, body=title, symbol="BTCUSDT", level="normal",
    )
    notifier.mobile_push.queue_big_spread.assert_called_once_with(title, title, "BTCUSDT")
    notifier.mobile_push.queue_feishu.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        {"code": 0, "msg": "success"},
        {"StatusCode": 0, "StatusMessage": "success"},
    ],
)
async def test_send_text_accepts_successful_webhook_business_response(payload: dict) -> None:
    client = FakeFeishuWebhookClient(payload)
    notifier = FeishuNotifier(
        FeishuConfig(webhook_url="https://open.feishu.cn/open-apis/bot/v2/hook/test"),
        client=client,
    )

    await notifier.send_text("test message")

    assert client.requests[0][1] == {
        "msg_type": "text",
        "content": {"text": "test message"},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        {"code": 19002, "msg": "sign match fail"},
        {"StatusCode": 9499, "StatusMessage": "Bad Request"},
    ],
)
async def test_send_text_raises_on_webhook_business_error(payload: dict) -> None:
    client = FakeFeishuWebhookClient(payload)
    notifier = FeishuNotifier(
        FeishuConfig(webhook_url="https://open.feishu.cn/open-apis/bot/v2/hook/test"),
        client=client,
    )

    with pytest.raises(RuntimeError, match="Feishu webhook send text failed"):
        await notifier.send_text("test message")


@pytest.mark.asyncio
async def test_send_phone_urgent_alert_posts_message_then_phone_urgent() -> None:
    client = FakeFeishuOpenClient()
    notifier = FeishuNotifier(
        FeishuConfig(
            webhook_url="",
            app_id="cli_xxx",
            app_secret="secret",
            alert_chat_id="oc_chat",
            phone_user_ids=["ou_user_1", "ou_user_2"],
            phone_enabled=True,
        ),
        client=client,
    )
    notifier.event_repo = SimpleNamespace(record=AsyncMock())
    notifier.mobile_push = SimpleNamespace(queue_feishu=Mock())

    message = "BTCUSDT reached 110000"
    await notifier.send_phone_urgent_text(message)
    await notifier.aclose()
    notifier.mobile_push.queue_feishu.assert_called_once_with(
        "general", message, message, urgent=True,
    )

    assert client.requests[0] == (
        "POST",
        "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
        {"app_id": "cli_xxx", "app_secret": "secret"},
        None,
    )
    assert client.requests[1][0] == "POST"
    assert client.requests[1][1] == (
        "https://open.feishu.cn/open-apis/im/v1/messages?receive_id_type=chat_id"
    )
    assert client.requests[1][2] == {
        "receive_id": "oc_chat",
        "msg_type": "text",
        "content": "{\"text\":\"BTCUSDT reached 110000\"}",
    }
    assert client.requests[1][3] == {"Authorization": "Bearer tenant-token"}
    assert client.requests[2] == (
        "PATCH",
        "https://open.feishu.cn/open-apis/im/v1/messages/om-message-id/urgent_phone?user_id_type=open_id",
        {"user_id_list": ["ou_user_1", "ou_user_2"]},
        {"Authorization": "Bearer tenant-token"},
    )


@pytest.mark.asyncio
async def test_feishu_phone_urgent_big_spread_uses_rendered_headline():
    notifier = FeishuNotifier(
        FeishuConfig(
            webhook_url="", app_id="cli_xxx", app_secret="secret", alert_chat_id="oc_chat",
            phone_user_ids=["ou_user_1"], phone_enabled=True,
        ),
        client=FakeFeishuOpenClient(),
    )
    notifier.event_repo = SimpleNamespace(record=AsyncMock())
    notifier.mobile_push = SimpleNamespace(queue_big_spread=Mock(), queue_feishu=Mock())
    rule = AlertRule(id=BIG_SPREAD_RULE_ID, name="FF spread")
    lines = build_big_spread_message(rule, make_opportunity()).splitlines()
    title = lines[0]
    message = "\n".join([f"  {title}", lines[1], lines[-1]])

    await notifier.send_phone_urgent_text(message)
    await notifier.aclose()

    notifier.event_repo.record.assert_awaited_once_with(
        kind="big_spread", title=title, body=message, symbol=None, level="urgent",
    )
    notifier.mobile_push.queue_big_spread.assert_called_once_with(title, message, "")
    notifier.mobile_push.queue_feishu.assert_not_called()


@pytest.mark.asyncio
async def test_send_phone_urgent_alert_skips_when_disabled() -> None:
    client = FakeFeishuOpenClient()
    notifier = FeishuNotifier(
        FeishuConfig(
            webhook_url="",
            app_id="cli_xxx",
            app_secret="secret",
            alert_chat_id="oc_chat",
            phone_user_ids=["ou_user_1"],
            phone_enabled=False,
        ),
        client=client,
    )

    await notifier.send_phone_urgent_text("BTCUSDT reached 110000")

    assert client.requests == []


@pytest.mark.asyncio
async def test_send_phone_urgent_alert_raises_on_feishu_business_error() -> None:
    client = FakeFeishuOpenClient(
        message_payload={
            "code": 99991672,
            "msg": "Access denied",
            "error": {"log_id": "2026052723345945709A75F6A8ECEFF41B"},
        }
    )
    notifier = FeishuNotifier(
        FeishuConfig(
            webhook_url="",
            app_id="cli_xxx",
            app_secret="secret",
            alert_chat_id="oc_chat",
            phone_user_ids=["ou_user_1"],
            phone_enabled=True,
        ),
        client=client,
    )

    with pytest.raises(RuntimeError, match="99991672.*Access denied.*2026052723345945709A75F6A8ECEFF41B"):
        await notifier.send_phone_urgent_text("BTCUSDT reached 110000")


@pytest.mark.asyncio
async def test_send_phone_urgent_alert_raises_on_invalid_phone_user_ids() -> None:
    client = FakeFeishuOpenClient(
        urgent_payload={
            "code": 0,
            "data": {"invalid_user_id_list": ["ou_bad_user"]},
        }
    )
    notifier = FeishuNotifier(
        FeishuConfig(
            webhook_url="",
            app_id="cli_xxx",
            app_secret="secret",
            alert_chat_id="oc_chat",
            phone_user_ids=["ou_bad_user"],
            phone_enabled=True,
        ),
        client=client,
    )

    with pytest.raises(RuntimeError, match="invalid phone user IDs.*ou_bad_user"):
        await notifier.send_phone_urgent_text("BTCUSDT reached 110000")


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [404, 500])
async def test_webhook_http_status_error_redacts_secret_url_and_severs_cause(status_code: int) -> None:
    import httpx

    secret_token = "hook-secret-path-9f8e7d6c"
    webhook_url = f"https://open.feishu.cn/open-apis/bot/v2/hook/{secret_token}"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, text=f"upstream failed for {webhook_url}", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        notifier = FeishuNotifier(FeishuConfig(webhook_url=webhook_url), client=client)
        with pytest.raises(RuntimeError, match=f"Feishu webhook send text failed: HTTP {status_code}") as exc_info:
            await notifier.send_text("hello")

    err = exc_info.value
    assert secret_token not in str(err)
    assert webhook_url not in str(err)
    assert err.__cause__ is None
    assert err.__context__ is None
    assert err.__suppress_context__ is True


@pytest.mark.asyncio
async def test_webhook_connect_error_and_invalid_json_redact_secret_url() -> None:
    import httpx

    secret_token = "hook-secret-connect-1a2b3c4d"
    webhook_url = f"https://open.feishu.cn/open-apis/bot/v2/hook/{secret_token}"

    def connect_fail(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"Failed to connect to {request.url}", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(connect_fail)) as client:
        notifier = FeishuNotifier(FeishuConfig(webhook_url=webhook_url), client=client)
        with pytest.raises(RuntimeError, match="Feishu webhook send alert request failed: ConnectError") as exc_info:
            await notifier.send_alert(AlertRule(name="FF spread"), make_opportunity())

    err = exc_info.value
    assert secret_token not in str(err)
    assert webhook_url not in str(err)
    assert err.__cause__ is None
    assert err.__context__ is None
    assert err.__suppress_context__ is True

    def invalid_json(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=f"not-json {secret_token}", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(invalid_json)) as client:
        notifier = FeishuNotifier(FeishuConfig(webhook_url=webhook_url), client=client)
        with pytest.raises(RuntimeError, match="Feishu webhook send text response is not valid JSON") as json_exc:
            await notifier.send_text("hello")

    assert secret_token not in str(json_exc.value)
    assert json_exc.value.__cause__ is None
    assert json_exc.value.__suppress_context__ is True



@pytest.mark.asyncio
async def test_journal_only_mode_skips_feishu_http_but_records_mobile_and_pingdeck_events() -> None:
    """FEISHU_WEBHOOK_ENABLED=false（journal_only=True）时跳过飞书 HTTP POST，照常落库供 PingDeck 桥接与 App 推送消费。"""
    import httpx
    from app.services.eqn_news import EqnNewsMonitor

    recorded: list[dict] = []
    pushed: list[tuple] = []

    class _FakeRepo:
        async def record(self, **kwargs):
            recorded.append(kwargs)

    class _FakePush:
        def queue_big_spread(self, title, body, symbol):
            pushed.append(("big_spread", title, symbol))

        def queue_feishu(self, kind, title, body, urgent=False):
            pushed.append(("feishu", kind, title, urgent))

    def _forbid_http(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"journal_only 模式下严禁向飞书发起 HTTP 请求: {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(_forbid_http)) as client:
        notifier = FeishuNotifier(
            FeishuConfig(webhook_url="", journal_only=True),
            client=client,
        )
        notifier.event_repo = _FakeRepo()
        notifier.mobile_push = _FakePush()  # type: ignore[attr-defined]
        assert notifier.can_send_text is True

        await notifier.send_alert(AlertRule(name="FF spread"), make_opportunity(), prebuilt_text="价差告警正文")
        await notifier.send_text("[币安] 公告\n标题：下架公告", kind="announcement", symbol="PNUTUSDT")

        # EqnNewsMonitor 在 journal_only 模式下也不得请求飞书 Webhook，但仍落库
        eqn = EqnNewsMonitor(None, notifier)  # type: ignore[arg-type]
        await eqn._deliver("【方程式·价格异动】BTC 60s 涨 3%")
        await notifier.aclose()

    assert len(recorded) == 3
    assert {r["kind"] for r in recorded} == {"spread", "announcement", "eqn_news"}
    assert len(pushed) == 3


def test_settings_feishu_webhook_enabled_flag_and_app_wiring(monkeypatch: pytest.MonkeyPatch) -> None:
    """FEISHU_WEBHOOK_ENABLED=false 与 FEISHU_LIVE_SEND_ENABLED 组合语义校验（默认关闭时绝不误开 journal_only）。"""
    from app.core.config import get_settings
    from app.main import create_app

    get_settings.cache_clear()
    try:
        # 1) LIVE=true + WEBHOOK=false -> journal_only=True, webhook_url="", can_send_text=True
        monkeypatch.setenv("FEISHU_LIVE_SEND_ENABLED", "true")
        monkeypatch.setenv("FEISHU_WEBHOOK_ENABLED", "false")
        monkeypatch.setenv("FEISHU_WEBHOOK_URL", "https://open.feishu.cn/open-apis/bot/v2/hook/secret-demo")
        s_journal = get_settings()
        assert s_journal.feishu_live_send_enabled is True
        assert s_journal.feishu_webhook_enabled is False
        app_journal = create_app(settings=s_journal, start_collector=False, start_background_workers=False)
        assert app_journal.state.feishu_notifier.config.journal_only is True
        assert app_journal.state.feishu_notifier.config.webhook_url == ""
        assert app_journal.state.feishu_notifier.can_send_text is True

        # 2) LIVE=false + WEBHOOK=false -> journal_only=False, can_send_text=False
        get_settings.cache_clear()
        monkeypatch.setenv("FEISHU_LIVE_SEND_ENABLED", "false")
        monkeypatch.setenv("FEISHU_WEBHOOK_ENABLED", "false")
        s_off = get_settings()
        app_off = create_app(settings=s_off, start_collector=False, start_background_workers=False)
        assert app_off.state.feishu_notifier.config.journal_only is False
        assert app_off.state.feishu_notifier.can_send_text is False
    finally:
        get_settings.cache_clear()



@pytest.mark.asyncio
async def test_journal_only_redacts_configured_secrets_and_options_monitor_gates_record_mobile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """二轮红队 P1-2 / P2-3 回归：journal_only 仍脱敏 .env 飞书密钥，且 OptionsRadarMonitor 诚实报告未配 Webhook 并按 record_mobile 门控。"""
    from app.core.config import get_settings
    from app.main import create_app
    from app.models.options_monitor import OptionsMonitorSettings
    from app.services.options.monitor_service import OptionsRadarMonitor

    secret_hook = "https://open.feishu.cn/open-apis/bot/v2/hook/secret-journal-998877"
    secret_sign = "super-feishu-sign-secret-xyz"
    get_settings.cache_clear()
    try:
        monkeypatch.setenv("FEISHU_LIVE_SEND_ENABLED", "true")
        monkeypatch.setenv("FEISHU_WEBHOOK_ENABLED", "false")
        monkeypatch.setenv("FEISHU_WEBHOOK_URL", secret_hook)
        monkeypatch.setenv("FEISHU_SECRET", secret_sign)
        s = get_settings()
        app = create_app(settings=s, start_collector=False, start_background_workers=False)
        notifier = app.state.feishu_notifier
        assert notifier.config.webhook_url == ""
        assert notifier.config.journal_only is True

        captured: list[dict] = []

        class _CaptureRepo:
            async def record(self, **kwargs):
                captured.append(kwargs)

        notifier.event_repo = _CaptureRepo()
        # 即使 announcement 保留普通外链（keep_links=True），也必须彻底脱敏配置里的 Webhook URL 与签名密钥
        await notifier.send_text(
            f"[币安] 公告\n标题：测试脱敏\n回调 {secret_hook} 密钥 {secret_sign}",
            kind="announcement",
        )
        await notifier.aclose()
        assert len(captured) == 1
        assert secret_hook not in captured[0]["body"]
        assert secret_sign not in captured[0]["body"]

        # OptionsRadarMonitor 在 journal_only=True, webhook_configured=False 下：
        # 1) record_mobile=False -> shadow；record_mobile=True -> live
        # 2) send_test_notify 明确拦截不伪造发送成功
        mon = OptionsRadarMonitor(
            repo=None,  # type: ignore[arg-type]
            put_service=None,  # type: ignore[arg-type]
            radar_service=None,  # type: ignore[arg-type]
            feishu_notifier=notifier,
            env_monitor_enabled=True,
            env_notify_enabled=True,
            feishu_live_send_enabled=True,
            feishu_webhook_configured=False,
            feishu_journal_only=True,
        )
        assert mon.effective_mode(OptionsMonitorSettings(enabled=True, record_mobile=False), settings_corrupted=False) == "shadow"
        assert mon.effective_mode(OptionsMonitorSettings(enabled=True, record_mobile=True), settings_corrupted=False) == "live"
        test_res = await mon.send_test_notify()
        assert test_res.ok is False and test_res.delivery_status == "failed"
    finally:
        get_settings.cache_clear()
