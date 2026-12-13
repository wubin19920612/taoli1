"""Round 8 gateway security and contract tests, using only synthetic sessions/tokens."""
import hashlib
import json
import logging
from dataclasses import replace

import httpx
import pytest
from auth_helpers import TEST_TOTP_SECRET, IsolatedSessionLookup, session_headers
from fastapi.testclient import TestClient

from app.api import routes_live_exec
from app.core.config import Settings, get_settings
from app.main import create_app

READ_TOKEN = "synthetic-read-token"
ADMIN_TOKEN = "synthetic-admin-token"
MACHINE_TOKEN = "a" * 64
MAPPING = "0123456789abcdef01234567"
UNIVERSE_STATUS = "u1:" + "a" * 64
MAPPING_EXPECTED = {"expected_status": "pending", "expected_multiplier": "1000"}
EXTERNAL_STATUS = "x1:" + "a" * 64
EXTERNAL_IDENTITY = {"route": "crossex", "exchange_type": "HYPERLIQUID", "business": "FUTURE",
                     "symbol": "HYPERLIQUID_FUTURE_io:OAI_USDC", "quote": "USDC", "dex": "io"}
EXTERNAL_BODY = {"identity": EXTERNAL_IDENTITY, "expected_status": EXTERNAL_STATUS,
                 "reason": "人工核对 Astro 外部持仓"}
LIABILITY_IDENTITY = {"exchange_type": "HYPERLIQUID", "coin": "USDC"}
LIABILITY_BODY = {**LIABILITY_IDENTITY, "cap": "28.500000000000000001", "reason": "人工确认负债", "expected_revision": 0}
LIABILITY_WRITES = [
    ("POST", "external-liabilities/register", LIABILITY_BODY),
    ("POST", "external-liabilities/unregister", {**LIABILITY_IDENTITY, "expected_revision": 1}),
]
POSITION_ID = "9e0322a9a6764c89afa08d8297a04918"
POSITION_CLOSE_BODY = {"confirm": True, "reason": "人工核对手动平仓"}
READS = ("config", "config/audit", "universe", "mappings", "external-positions", "remote-positions", "external-liabilities")
WRITES = [
    ("PUT", "config", {"order_usd_max": 30, "expected_version": 2}),
    ("POST", "universe/SKHYNIX/exclude", {"expected_status": UNIVERSE_STATUS}),
    ("POST", "universe/SKHYNIX/unexclude", {"expected_status": UNIVERSE_STATUS}),
    ("POST", "universe/SKHYNIX/classify", {"category": "listed_equity", "underlying_market": "KRX",
                                         "markets": ["binance|future|SKHYNIXUSDT"], "expected_status": UNIVERSE_STATUS}),
    ("POST", f"mappings/{MAPPING}/confirm", MAPPING_EXPECTED),
    ("POST", f"mappings/{MAPPING}/reject", MAPPING_EXPECTED),
    ("POST", "external-positions/register", EXTERNAL_BODY),
    ("POST", "external-positions/unregister", EXTERNAL_BODY),
    *LIABILITY_WRITES,
    ("POST", "opening/pause", {"expected_paused": False}),
    ("POST", "opening/resume", {"expected_paused": True}),
    ("POST", f"positions/{POSITION_ID}/close", POSITION_CLOSE_BODY),
]
CSRF = {"Origin": "https://radar.test", "X-Live-Exec-CSRF": "1"}
REAL_CLIENT = httpx.AsyncClient
# Explicit contract oracle, independent of the production validator.
BOUNDS = [
    ("min_quote_volume_usd", 100000, None), ("min_venues_with_volume", 2, None),
    ("sampling_min_quote_volume_usd", 0, None), ("order_usd_max", 5, 150),
    ("depth_fraction", .01, .5), ("oi_fraction", .00001, .005),
    ("max_total_open_usd", 0, 600), ("max_open_pairs", 0, 3),
    ("max_equity_drop_usd", 10, 150), ("daily_loss_stop_usd", 1, 20),
    ("total_loss_stop_usd", 1, 100), ("min_excess_bps", 15, None),
    ("max_book_skew_ms", 0, 300), ("max_book_age_seconds", 0, 1),
    ("max_funding_diff_bps_h", 0, .5), ("max_funding_rate_8h", 0, .0005),
    ("max_baseline_bps", 0, 10), ("max_baseline_mad_bps", 0, 10),
    ("max_normal_deviation_bps", 0, 10), ("max_reference_age_seconds", 0, 90),
    ("min_outlier_share", .7, 1), ("min_venues", 3, 6),
]


@pytest.fixture
def audit_capture(caplog):
    logger = logging.getLogger("taoli1.audit.live_exec")
    logger.addHandler(caplog.handler)
    try:
        yield caplog
    finally:
        logger.removeHandler(caplog.handler)


@pytest.fixture
def context(monkeypatch, audit_capture):
    app = create_app(settings=Settings(environment="test", database_url="sqlite:///:memory:",
        dashboard_password="test-password", dashboard_totp_secret=TEST_TOTP_SECRET,
        dashboard_api_token=MACHINE_TOKEN, crossex_exec_url="http://exec.test:8795/",
        crossex_exec_api_key=READ_TOKEN))
    # The fixture still starts before the new Settings field exists (TDD red phase).
    object.__setattr__(app.state.settings, "crossex_exec_admin_token", ADMIN_TOKEN)
    app.state.auth_store = IsolatedSessionLookup()
    calls = []

    def install(handler):
        def factory(**kwargs):
            assert kwargs == {"timeout": 3.0, "trust_env": False, "follow_redirects": False}
            return REAL_CLIENT(**kwargs, transport=httpx.MockTransport(handler))
        monkeypatch.setattr(routes_live_exec.httpx, "AsyncClient", factory)

    def success(request):
        calls.append(request)
        if request.url.path.startswith("/api/v1/positions/") and request.url.path.endswith("/close"):
            pid = request.url.path.split("/")[4]
            return httpx.Response(202, json={
                "pair_id": pid, "request_id": "req-ok", "accepted": True,
                "idempotent": False, "state": "CLOSING", "exit_reason": "manual_close",
                "execution_status": "pending",
            })
        return httpx.Response(200, json={"example": None, "market_key": "hyperliquid|future|xyz:XYZ"})

    install(success)
    client = TestClient(app, base_url="https://radar.test", headers={**session_headers("secret"), **CSRF})
    return app, client, calls, install


@pytest.mark.parametrize("method,path,body", WRITES)
@pytest.mark.parametrize("auth", ("anonymous", "machine", "development", "invalid_session"))
def test_write_requires_real_session(context, method, path, body, auth):
    app, _, calls, _ = context
    headers = dict(CSRF)
    if auth == "machine": headers["X-Api-Token"] = MACHINE_TOKEN
    if auth == "invalid_session": headers["Cookie"] = "taoli1_session=" + "f" * 64
    if auth == "development":
        app.state.settings = replace(app.state.settings, dashboard_auth_disabled=True)
    client = TestClient(app, base_url="https://radar.test", headers=headers)
    assert client.request(method, f"/api/live-exec/{path}", json=body).status_code == 401
    assert not calls


@pytest.mark.parametrize("method,path,body", [WRITES[0], *LIABILITY_WRITES, *WRITES[-2:]])
@pytest.mark.parametrize("headers", [
    {}, {"Origin": CSRF["Origin"]}, {"X-Live-Exec-CSRF": "1"},
    {**CSRF, "Origin": "https://evil.test"}, {**CSRF, "Origin": "null"},
    {**CSRF, "Origin": "http://radar.test"}, {**CSRF, "Origin": "https://radar.test:444"},
    {**CSRF, "Origin": "https://radar.test.evil.test"},
    {**CSRF, "Origin": "https://radar.test/path"},
    {**CSRF, "Origin": "https://radar.test", "Sec-Fetch-Site": "cross-site"},
    {**CSRF, "X-Live-Exec-CSRF": "wrong"},
    {**CSRF, "Origin": "https://evil.test", "X-Forwarded-Host": "evil.test"},
])
def test_csrf_is_required(context, headers, method, path, body):
    app, _, calls, _ = context
    client = TestClient(app, base_url="https://radar.test", headers=session_headers("secret"))
    response = client.request(method, f"/api/live-exec/{path}", headers=headers, json=body)
    assert response.status_code == 403
    assert "来源" in response.json()["detail"]
    assert not calls


def test_production_https_origin_behind_plain_http_proxy(context):
    app, _, calls, _ = context
    app.state.settings = replace(app.state.settings, environment="production")
    client = TestClient(app, base_url="http://radar.test", headers={**session_headers("secret"), **CSRF})
    assert client.put("/api/live-exec/config", json={"order_usd_max": 30, "expected_version": 2}).status_code == 200
    assert len(calls) == 1
    assert client.put("/api/live-exec/config", json={"order_usd_max": 30, "expected_version": 2},
                      headers={"Origin": "http://radar.test"}).status_code == 403


@pytest.mark.parametrize("method,path,body", WRITES)
def test_write_passes_exact_path_body_admin_token_and_audits(context, caplog, method, path, body):
    _, client, calls, _ = context
    response = client.request(method, f"/api/live-exec/{path}", json=body)
    if path.startswith("positions/") and path.endswith("/close"):
        assert response.status_code == 202
        assert response.json()["data"]["accepted"] is True
    else:
        assert response.status_code == 200
        assert response.json()["data"]["market_key"] == "hyperliquid|future|xyz:XYZ"
    sent = calls[0]
    assert sent.url.path == f"/api/v1/{path}"
    assert sent.method == method
    assert json.loads(sent.content) == body
    assert sent.headers["X-Api-Token"] == ADMIN_TOKEN
    assert sent.headers["Content-Type"] == "application/json"
    assert int(sent.headers["Content-Length"]) == len(sent.content)
    assert "cookie" not in sent.headers
    assert "live_exec_admin" in caplog.text
    assert "actor=session:" in caplog.text
    assert "parameters=" in caplog.text
    for secret in (ADMIN_TOKEN, READ_TOKEN, MACHINE_TOKEN, session_headers("secret")["Cookie"]):
        assert secret not in caplog.text + response.text


@pytest.mark.parametrize("path", READS)
def test_new_reads_keep_read_token_and_work_without_admin(context, path):
    app, client, calls, _ = context
    object.__setattr__(app.state.settings, "crossex_exec_admin_token", "")
    assert client.get(f"/api/live-exec/{path}").json()["available"] is True
    assert calls[-1].headers["X-Api-Token"] == READ_TOKEN
    assert calls[-1].url.path == f"/api/v1/{path}"
    assert TestClient(app).get(f"/api/live-exec/{path}").status_code == 401
    assert client.get(f"/api/live-exec/{path}?unexpected=1").status_code == 422
    machine = TestClient(app, headers={"X-Api-Token": MACHINE_TOKEN})
    assert machine.get(f"/api/live-exec/{path}").status_code == 200


@pytest.mark.parametrize("method,path,body", WRITES)
def test_unconfigured_admin_returns_explicit_503(context, method, path, body):
    app, client, calls, _ = context
    object.__setattr__(app.state.settings, "crossex_exec_admin_token", "")
    response = client.request(method, f"/api/live-exec/{path}", json=body)
    assert response.status_code == 503
    assert "未配置" in response.json()["detail"]
    assert not calls


@pytest.mark.parametrize("field,value", [("crossex_exec_url", ""),
    ("crossex_exec_url", "http://user:password@exec.test"),
    ("crossex_exec_admin_token", READ_TOKEN)])
def test_bad_write_configuration_is_closed(context, field, value):
    app, client, calls, _ = context
    object.__setattr__(app.state.settings, field, value)
    assert client.put("/api/live-exec/config", json={"order_usd_max": 30, "expected_version": 2}).status_code == 503
    assert not calls


@pytest.mark.parametrize("body", [
    {}, {"unexpected": 1}, {"order_usd_max": 30, "token": "secret"},
    {"order_usd_max": 151}, {"order_usd_max": 4}, {"order_usd_max": True},
    {"order_usd_max": "30"}, {"min_venues": 3.5}, {"min_venues": 3.0},
    {"order_usd_max": None}, {"order_usd_max": []},
])
def test_config_whitelist_and_strict_types(context, body):
    _, client, calls, _ = context
    body = {**body, "expected_version": 2}
    assert client.put("/api/live-exec/config", json=body).status_code == 400
    assert not calls


@pytest.mark.parametrize("name,low,high", BOUNDS)
def test_all_parameter_bounds_are_atomic_and_unclamped(context, name, low, high):
    _, client, calls, _ = context
    for value in (low, high if high is not None else max(1000000, low * 2)):
        response = client.put("/api/live-exec/config", json={name: value, "expected_version": 2})
        assert response.status_code == 200
        assert json.loads(calls[-1].content) == {name: value, "expected_version": 2}
    before = len(calls)
    for value in (low - 1, high + 1 if high is not None else False):
        assert client.put("/api/live-exec/config", json={"order_usd_max": 30, name: value, "expected_version": 2}).status_code == 400
    assert len(calls) == before


@pytest.mark.parametrize("header,value", [("Origin", "https://radar.test"), ("X-Live-Exec-CSRF", "1")])
def test_duplicate_csrf_headers_are_rejected(context, header, value):
    _, client, calls, _ = context
    response = client.put("/api/live-exec/config", json={"order_usd_max": 30, "expected_version": 2}, headers=[(header, value), (header, value)])
    assert response.status_code == 403
    assert not calls


def test_rejected_update_is_audited_without_untrusted_field_values(context, caplog):
    _, client, calls, _ = context
    response = client.put("/api/live-exec/config", json={"unknown": ADMIN_TOKEN})
    assert response.status_code == 400
    assert "live_exec_admin" in caplog.text and "status=400" in caplog.text
    assert ADMIN_TOKEN not in caplog.text + response.text
    assert not calls


@pytest.mark.parametrize("body", [b'[]', b'null', b'{', b'{"order_usd_max":NaN}',
    b'{"order_usd_max":1e999}', b'{"order_usd_max":30,"order_usd_max":40}',
    b'{"order_usd_max":"\xff"}', b' ' * 8193, b'[' * 1500, b''])
def test_bounded_strict_json(context, body):
    _, client, calls, _ = context
    response = client.put("/api/live-exec/config", content=body, headers={"Content-Type": "application/json"})
    assert response.status_code in (400, 413)
    assert not calls


@pytest.mark.parametrize("headers", [
    {"Content-Type": "text/plain"}, {"Content-Type": "application/json", "Transfer-Encoding": "chunked"},
    [("Content-Type", "application/json"), ("Content-Length", "2"), ("Content-Length", "2")],
    {"Content-Type": "application/json", "Content-Length": "99999"},
    {"Content-Type": "application/json", "Content-Length": "1"},
])
def test_bad_body_framing(context, headers):
    _, client, calls, _ = context
    assert client.put("/api/live-exec/config", content=b'{}', headers=headers).status_code in (400, 413)
    assert not calls


@pytest.mark.parametrize("path,body", [
    ("universe/BTC/exclude", {"category": "crypto"}),
    (f"mappings/{MAPPING}/confirm", {"status": "confirmed"}),
    ("universe/BTC/classify", {"category": "invalid", "markets": ["a|future|BTCUSDT"]}),
    ("universe/BTC/classify", {"category": "listed_equity", "markets": ["a|future|BTCUSDT"]}),
    ("universe/BTC/classify", {"category": "listed_equity", "underlying_market": "CN", "markets": ["a|future|BTCUSDT"]}),
    ("universe/BTC/classify", {"category": "crypto", "underlying_market": "US", "markets": ["a|future|BTCUSDT"]}),
    ("universe/BTC/classify", {"category": "crypto", "markets": []}),
    ("universe/BTC/classify", {"category": "crypto", "markets": ["same", "same"]}),
    ("universe/BTC/classify", {"category": "crypto", "markets": [123]}),
    ("universe/BTC/classify", {"category": "crypto", "markets": ["a|future|BTCUSDT"], "token": "secret"}),
    ("universe/BTC/exclude?unexpected=1", {}),
])
def test_action_body_whitelists(context, path, body):
    _, client, calls, _ = context
    body = {**({"expected_status": UNIVERSE_STATUS} if path.startswith("universe/") else MAPPING_EXPECTED), **body}
    assert client.post(f"/api/live-exec/{path}", json=body).status_code in (400, 422)
    assert not calls


@pytest.mark.parametrize("path", ["universe/btc/exclude", "universe/BTC/enable", "mappings/xyz/confirm",
                                  f"mappings/{MAPPING}/enable", "summary", "orders"])
def test_no_arbitrary_write_routes(context, path):
    _, client, calls, _ = context
    assert client.post(f"/api/live-exec/{path}", json={}).status_code in (400, 404, 405)
    assert not calls


@pytest.mark.parametrize("method,path,body", [WRITES[0], *LIABILITY_WRITES, *WRITES[-2:]])
@pytest.mark.parametrize("status,code,chinese", [
    (400, "invalid_update", "更新无效"), (401, "unauthorized", "认证失败"),
    (403, "admin_required", "管理权限"), (503, "temporarily_unavailable", "暂不可用"),
    (302, "unknown", "异常"),
])
def test_upstream_errors_keep_status_and_translate_without_secrets(context, caplog, status, code, chinese, method, path, body):
    _, client, _, install = context
    install(lambda r: httpx.Response(status, json={"error": code, "detail": ADMIN_TOKEN, "token": READ_TOKEN}))
    response = client.request(method, f"/api/live-exec/{path}", json=body)
    assert response.status_code == (status if status != 302 else 502)
    assert chinese in response.json()["detail"]
    assert ADMIN_TOKEN not in response.text + caplog.text
    assert READ_TOKEN not in response.text + caplog.text


@pytest.mark.parametrize("method,path,body", [WRITES[0], *LIABILITY_WRITES, *WRITES[-2:]])
@pytest.mark.parametrize("kind,status", [("timeout", 504), ("connect", 502), ("invalid_json", 502)])
def test_write_transport_errors_are_safe_and_not_retried(context, caplog, kind, status, method, path, body):
    _, client, _, install = context
    requests = []
    def fail(request):
        requests.append(request)
        if kind == "timeout": raise httpx.ReadTimeout(ADMIN_TOKEN, request=request)
        if kind == "connect": raise httpx.ConnectError(ADMIN_TOKEN, request=request)
        return httpx.Response(200, text=ADMIN_TOKEN)
    install(fail)
    response = client.request(method, f"/api/live-exec/{path}", json=body)
    assert response.status_code == status
    assert len(requests) == 1
    assert "live_exec_admin" in caplog.text
    assert ADMIN_TOKEN not in response.text + caplog.text


def test_admin_token_environment_and_redacted_repr(monkeypatch):
    assert getattr(Settings(), "crossex_exec_admin_token", None) == ""
    monkeypatch.setenv("CROSSEX_EXEC_ADMIN_TOKEN", ADMIN_TOKEN)
    get_settings.cache_clear()
    try:
        settings = get_settings()
        assert settings.crossex_exec_admin_token == ADMIN_TOKEN
        assert ADMIN_TOKEN not in repr(settings)
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize("value", [None, True, "2", 2.0, [], {}, -1])
def test_config_requires_strict_expected_version(context, value):
    _, client, calls, _ = context
    body = {"order_usd_max": 30, "expected_version": value}
    assert client.put("/api/live-exec/config", json=body).status_code == 400
    assert not calls


def test_config_missing_precondition_cannot_write(context):
    _, client, calls, _ = context
    assert client.put("/api/live-exec/config", json={"order_usd_max": 30}).status_code == 400
    assert not calls


def test_config_conflict_is_forwarded_unchanged_without_retry(context, caplog):
    _, client, _, install = context
    calls = []
    payload = b'{"error":"version_conflict","current_version":3}'

    def conflict(request):
        calls.append(request)
        assert json.loads(request.content) == {"expected_version": 2, "order_usd_max": 30}
        return httpx.Response(409, content=payload, headers={"content-type": "application/json"})

    install(conflict)
    response = client.put("/api/live-exec/config", json={"expected_version": 2, "order_usd_max": 30})
    assert response.status_code == 409
    assert response.content == payload
    assert len(calls) == 1
    assert "status=409" in caplog.text


@pytest.mark.parametrize("method,path,body", WRITES[1:])
def test_action_preconditions_required_and_conflicts_preserved(context, caplog, method, path, body):
    _, client, calls, install = context
    for field in (key for key in body if key.startswith("expected_")):
        missing = {key: value for key, value in body.items() if key != field}
        assert client.request(method, f"/api/live-exec/{path}", json=missing).status_code == 400
    assert not calls
    if path.startswith("opening/"):
        payload = {"error": "status_conflict", "paused": not body["expected_paused"]}
    elif path.startswith("external-positions/"):
        payload = {"error": "external_conflict", "current_status": "x1:" + "b" * 64}
    elif path.startswith("external-liabilities/"):
        payload = {"error": "revision_conflict", "revision": body["expected_revision"] + 1}
    elif path.startswith("universe/"):
        payload = {"error": "status_conflict", "current_status": "u1:" + "b" * 64}
    elif path.startswith("positions/"):
        payload = {"error": "pair_not_active"}
    else:
        payload = {"error": "mapping_conflict", "current_status": "rejected", "current_multiplier": "0.001"}
    raw = json.dumps(payload, separators=(",", ":")).encode()

    def conflict(request):
        calls.append(request)
        assert json.loads(request.content) == body
        return httpx.Response(409, content=raw)

    install(conflict)
    response = client.request(method, f"/api/live-exec/{path}", json=body)
    assert response.status_code == 409
    assert response.content == raw
    assert len(calls) == 1
    assert "status=409" in caplog.text


@pytest.mark.parametrize("path,body", [
    ("universe/BTC/exclude", {"expected_status": value})
    for value in (None, True, 1, {}, [], "excluded", "u1:" + "A" * 64, "u1:" + "a" * 63, "u1:" + "a" * 64 + "\n")
] + [
    (f"mappings/{MAPPING}/confirm", {**MAPPING_EXPECTED, "expected_status": value})
    for value in (None, True, 1, {}, [], "unknown", "confirmed\n")
] + [
    (f"mappings/{MAPPING}/reject", {**MAPPING_EXPECTED, "expected_multiplier": value})
    for value in (None, True, 1000, {}, [], "", "NaN", "Infinity", "secret", "1" * 81, "1000\n")
])
def test_action_precondition_types_and_bounds(context, path, body):
    _, client, calls, _ = context
    assert client.post(f"/api/live-exec/{path}", json=body).status_code == 400
    assert not calls


@pytest.mark.parametrize("multiplier", ["1000", "0.001", "1000.00", "1e3"])
def test_mapping_multiplier_is_never_converted_to_number(context, multiplier):
    _, client, calls, _ = context
    body = {**MAPPING_EXPECTED, "expected_multiplier": multiplier}
    assert client.post(f"/api/live-exec/mappings/{MAPPING}/confirm", json=body).status_code == 200
    assert json.loads(calls[0].content) == body


@pytest.mark.parametrize("action", ["register", "unregister"])
@pytest.mark.parametrize("headers", [
    {}, {"Origin": CSRF["Origin"]}, {"X-Live-Exec-CSRF": "1"},
    {**CSRF, "Origin": "https://radar.test:8443"},
    {**CSRF, "Origin": "https://evil.test", "X-Forwarded-Host": "evil.test"},
    {**CSRF, "Sec-Fetch-Site": "cross-site"},
])
def test_external_actions_keep_csrf_boundary(context, action, headers):
    app, _, calls, _ = context
    client = TestClient(app, base_url="https://radar.test", headers=session_headers("secret"))
    assert client.post(f"/api/live-exec/external-positions/{action}", json=EXTERNAL_BODY,
                       headers=headers).status_code == 403
    assert not calls


@pytest.mark.parametrize("action", ["register", "unregister"])
@pytest.mark.parametrize("body", [
    {k: v for k, v in EXTERNAL_BODY.items() if k != missing} for missing in EXTERNAL_BODY
] + [
    {**EXTERNAL_BODY, "unexpected": 1}, {**EXTERNAL_BODY, "side": "long"},
    *({**EXTERNAL_BODY, "expected_status": v} for v in
      (None, True, 2, [], {}, "", "x1:" + "A" * 64, "x1:" + "a" * 63, EXTERNAL_STATUS + "\n")),
    *({**EXTERNAL_BODY, "reason": v} for v in (None, True, [], {}, "", "   ", "a" * 201, "reason\nnew")),
    *({**EXTERNAL_BODY, "identity": v} for v in (None, [], True, "OAI", {})),
    *({**EXTERNAL_BODY, "identity": {k: v for k, v in EXTERNAL_IDENTITY.items() if k != missing}}
      for missing in EXTERNAL_IDENTITY),
    *({**EXTERNAL_BODY, "identity": {**EXTERNAL_IDENTITY, k: v}} for k, v in (
        ("route", "bitget"), ("business", "SPOT"), ("quote", "USDT"), ("dex", "xyz"),
        ("exchange_type", "BINANCE"), ("symbol", "OAI"), ("symbol", "HYPERLIQUID_FUTURE_io:OAI_USDC\n"),
        ("symbol", "HYPERLIQUID_FUTURE_io:OAI_USDC/../../config"), ("dex", None), ("dex", []),
        ("symbol", "HYPERLIQUID_FUTURE_io:" + "A" * 160 + "_USDC"), ("token", ADMIN_TOKEN))),
])
def test_external_exact_identity_and_update_whitelist(context, action, body):
    _, client, calls, _ = context
    assert client.post(f"/api/live-exec/external-positions/{action}", json=body).status_code == 400
    assert not calls


@pytest.mark.parametrize("identity", [EXTERNAL_IDENTITY,
    {**EXTERNAL_IDENTITY, "symbol": "HYPERLIQUID_FUTURE_xyz:OAI_USDC", "dex": "xyz"},
    {**EXTERNAL_IDENTITY, "symbol": "BINANCE_FUTURE_BTC_USDT", "exchange_type": "BINANCE", "quote": "USDT", "dex": ""},
])
def test_external_exact_identity_round_trips_without_sensitive_audit_strings(context, caplog, identity):
    _, client, calls, _ = context
    body = {**EXTERNAL_BODY, "identity": identity, "reason": "synthetic-private-reason"}
    response = client.post("/api/live-exec/external-positions/register", json=body)
    assert response.status_code == 200
    assert json.loads(calls[0].content) == body
    fingerprint = hashlib.sha256(json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:16]
    assert fingerprint in caplog.text
    assert "POST /external-positions/register" in caplog.text
    assert "synthetic-private-reason" not in caplog.text
    assert identity["symbol"] not in caplog.text


@pytest.mark.parametrize("action", ["register", "unregister"])
@pytest.mark.parametrize("error", ["external_conflict", "program_ownership", "external_remote_position",
    "external_remote_order", "external_identity_unverifiable", "external_catalog_unavailable", "account_snapshot_stale"])
def test_external_business_409_is_byte_preserved_without_headers_or_retry(context, caplog, action, error):
    _, client, _, install = context
    calls = []
    payload = json.dumps({"error": error, "current_status": "x1:" + "b" * 64}, indent=2).encode()

    def conflict(request):
        calls.append(request)
        return httpx.Response(409, content=payload, headers={"Set-Cookie": "unsafe=1", "X-Secret": ADMIN_TOKEN})

    install(conflict)
    response = client.post(f"/api/live-exec/external-positions/{action}", json=EXTERNAL_BODY)
    assert response.status_code == 409 and response.content == payload
    assert "set-cookie" not in response.headers and "x-secret" not in response.headers
    assert len(calls) == 1
    assert "status=409" in caplog.text and ADMIN_TOKEN not in caplog.text


@pytest.mark.parametrize("action", ["register", "unregister"])
def test_external_duplicate_nested_keys_and_unsupported_routes(context, action):
    _, client, calls, _ = context
    raw = json.dumps(EXTERNAL_BODY).replace('"dex": "io"', '"dex": "io", "dex": "xyz"')
    assert client.post(f"/api/live-exec/external-positions/{action}", content=raw,
                       headers={"Content-Type": "application/json"}).status_code == 400
    assert client.post(f"/api/live-exec/external-positions/{action}?token=anything", json=EXTERNAL_BODY).status_code == 422
    assert client.put(f"/api/live-exec/external-positions/{action}", json=EXTERNAL_BODY).status_code == 405
    assert client.post("/api/live-exec/external-positions/unlock", json=EXTERNAL_BODY).status_code in (400, 404)
    assert not calls


@pytest.mark.parametrize("action", ["pause", "resume"])
@pytest.mark.parametrize("body", [{}, {"paused": True}, {"expected_paused": False, "mode": "live"},
    *({"expected_paused": value} for value in (None, 0, 1, 0.0, 1.0, "false", "true", [], {})),
])
def test_opening_requires_only_a_strict_boolean_precondition(context, action, body):
    _, client, calls, _ = context
    assert client.post(f"/api/live-exec/opening/{action}", json=body).status_code == 400
    assert not calls


@pytest.mark.parametrize("action", ["stop", "start", "PAUSE", "live", "shadow", "pause/extra"])
def test_opening_action_whitelist(context, action):
    _, client, calls, _ = context
    assert client.post(f"/api/live-exec/opening/{action}", json={"expected_paused": False}).status_code in (404, 422)
    assert not calls


@pytest.mark.parametrize("action", ["pause", "resume"])
@pytest.mark.parametrize("raw", [b'[]', b'null', b'{', b'{"expected_paused":NaN}',
    b'{"expected_paused":true,"expected_paused":false}', b' ' * 8193])
def test_opening_reuses_strict_json_validation(context, action, raw):
    _, client, calls, _ = context
    response = client.post(f"/api/live-exec/opening/{action}", content=raw,
                           headers={"Content-Type": "application/json"})
    assert response.status_code in (400, 413)
    assert not calls


@pytest.mark.parametrize("action", ["pause", "resume"])
def test_opening_rejects_queries_and_other_methods(context, action):
    _, client, calls, _ = context
    body = {"expected_paused": False}
    assert client.post(f"/api/live-exec/opening/{action}?mode=live", json=body).status_code == 422
    assert client.put(f"/api/live-exec/opening/{action}", json=body).status_code == 405
    assert not calls


@pytest.mark.parametrize("action,paused", [("pause", True), ("resume", False)])
def test_opening_conflict_preserves_paused_without_headers_or_retry(context, caplog, action, paused):
    _, client, _, install = context
    calls = []
    payload = json.dumps({"error": "status_conflict", "paused": paused}, indent=2).encode()

    def conflict(request):
        calls.append(request)
        return httpx.Response(409, content=payload, headers={"Set-Cookie": "unsafe=1", "X-Secret": ADMIN_TOKEN})

    install(conflict)
    response = client.post(f"/api/live-exec/opening/{action}", json={"expected_paused": not paused})
    assert response.status_code == 409 and response.content == payload
    assert "set-cookie" not in response.headers and "x-secret" not in response.headers
    assert len(calls) == 1
    assert "status=409" in caplog.text and ADMIN_TOKEN not in caplog.text


@pytest.mark.parametrize("method,path,valid", LIABILITY_WRITES)
def test_liability_required_fields_and_body_whitelist(context, method, path, valid):
    _, client, calls, _ = context
    for missing in valid:
        assert client.post(f"/api/live-exec/{path}", json={k: v for k, v in valid.items() if k != missing}).status_code == 400
    extras = {"token": "private", "identity": {}, "route": "crossex"}
    if path.endswith("unregister"):
        extras.update(cap="20", reason="not accepted")
    for key, value in extras.items():
        assert client.post(f"/api/live-exec/{path}", json={**valid, key: value}).status_code == 400
    assert not calls


@pytest.mark.parametrize("field,value", [
    *( ("cap", value) for value in (None, True, 1, [], {}, "", "0", "-1", "1000.000000000000000001",
        "1001", "NaN", "Infinity", "1_0", "1e999999", " 20", "20\n", "1" * 81)),
    *( ("expected_revision", value) for value in (None, True, -1, 1.0, "1", [], {})),
    *( ("exchange_type", value) for value in (None, True, "", "hyperliquid", "BAD/EXCHANGE", "A\n", "A" * 41)),
    *( ("coin", value) for value in (None, [], "", "USDC/../../config", "USDC\n", "A" * 41)),
    *( ("reason", value) for value in (None, True, [], "", "   ", "x" * 201, "reason\nnew")),
])
def test_liability_strict_types_and_ranges(context, field, value):
    _, client, calls, _ = context
    body = {**LIABILITY_BODY, field: value}
    assert client.post("/api/live-exec/external-liabilities/register", json=body).status_code == 400
    if field in {*LIABILITY_IDENTITY, "expected_revision"}:
        body.pop("cap")
        body.pop("reason")
        assert client.post("/api/live-exec/external-liabilities/unregister", json=body).status_code == 400
    assert not calls


@pytest.mark.parametrize("cap", ["0.000000000000000001", "28.500000000000000001", "1000", "1000.000", "1e3"])
def test_liability_cap_preserves_native_precision_and_redacts_audit(context, caplog, cap):
    _, client, calls, _ = context
    body = {**LIABILITY_BODY, "cap": cap, "reason": "synthetic-private-liability-note"}
    assert client.post("/api/live-exec/external-liabilities/register", json=body).status_code == 200
    assert json.loads(calls[0].content) == body
    fingerprint = hashlib.sha256(json.dumps(LIABILITY_IDENTITY, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:16]
    assert fingerprint in caplog.text
    assert "synthetic-private-liability-note" not in caplog.text
    assert "HYPERLIQUID" not in caplog.text and "USDC" not in caplog.text


@pytest.mark.parametrize("method,path,body", LIABILITY_WRITES)
def test_liability_conflict_preserves_bytes_without_headers_or_retry(context, caplog, method, path, body):
    _, client, calls, install = context
    payload = b'{ "error": "revision_conflict", "revision": 9 }'

    def conflict(request):
        calls.append(request)
        return httpx.Response(409, content=payload, headers={"Set-Cookie": "unsafe=1", "X-Secret": ADMIN_TOKEN})

    install(conflict)
    response = client.post(f"/api/live-exec/{path}", json=body)
    assert response.status_code == 409 and response.content == payload
    assert "set-cookie" not in response.headers and "x-secret" not in response.headers
    assert len(calls) == 1
    assert "status=409" in caplog.text and ADMIN_TOKEN not in caplog.text


@pytest.mark.parametrize("method,path,body", LIABILITY_WRITES)
def test_liability_strict_json_query_and_method_boundary(context, method, path, body):
    _, client, calls, _ = context
    for raw in [b'[]', b'null', b'{', b'{"cap":NaN}', b' ' * 8193,
                json.dumps(body).replace('"expected_revision":', '"expected_revision": 9, "expected_revision":').encode()]:
        assert client.post(f"/api/live-exec/{path}", content=raw,
                           headers={"Content-Type": "application/json"}).status_code in (400, 413)
    assert client.post(f"/api/live-exec/{path}?token=private", json=body).status_code == 422
    assert client.put(f"/api/live-exec/{path}", json=body).status_code == 405
    for action in ("unlock", "REGISTER", "register/extra"):
        assert client.post(f"/api/live-exec/external-liabilities/{action}", json=body).status_code in (400, 404)
    assert not calls


def test_position_close_forwards_202_and_redacts_audit(context, caplog):
    _, client, calls, install = context
    upstream_data = {
        "pair_id": POSITION_ID, "request_id": "req-123", "accepted": True, "idempotent": False,
        "state": "CLOSING", "exit_reason": "manual_close", "execution_status": "pending",
        "allow_close_position_api": True,
    }

    def accepted(request):
        calls.append(request)
        return httpx.Response(202, json=upstream_data, headers={"Set-Cookie": "bad=1", "X-Upstream": ADMIN_TOKEN})

    install(accepted)
    body = {"confirm": True, "reason": "private-manual-close-note", "allow_close_position_api": True}
    resp = client.post(f"/api/live-exec/positions/{POSITION_ID}/close", json=body)
    assert resp.status_code == 202
    assert resp.json() == {"available": True, "data": upstream_data}
    assert "set-cookie" not in resp.headers and "x-upstream" not in resp.headers
    assert len(calls) == 1
    assert calls[0].url.path == f"/api/v1/positions/{POSITION_ID}/close"
    assert calls[0].headers["X-Api-Token"] == ADMIN_TOKEN
    assert json.loads(calls[0].content) == body
    fingerprint = hashlib.sha256(POSITION_ID.encode()).hexdigest()[:16]
    assert fingerprint in caplog.text
    assert '"allow_close_position_api":true' in caplog.text
    assert "status=202" in caplog.text
    assert POSITION_ID not in caplog.text
    assert "private-manual-close-note" not in caplog.text
    assert ADMIN_TOKEN not in caplog.text


def test_position_close_validation_and_upstream_error_mapping(context):
    _, client, calls, install = context
    for bad_id in ("p1", "9E0322A9A6764C89AFA08D8297A04918", "bad.id", "a" * 33, "bad space", "bad%2fid"):
        assert client.post(f"/api/live-exec/positions/{bad_id}/close", json=POSITION_CLOSE_BODY).status_code in (400, 404)
    for bad_body in (
        {"confirm": False, "reason": "ok"},
        {"confirm": 1, "reason": "ok"},
        {"reason": "ok"},
        {"confirm": True},
        {"confirm": True, "reason": "   "},
        {"confirm": True, "reason": "x" * 201},
        {"confirm": True, "reason": "bad\nline"},
        {"confirm": True, "reason": "ok", "allow_close_position_api": "yes"},
        {"confirm": True, "reason": "ok", "allow_close_position_api": 1},
        {"confirm": True, "reason": "ok", "extra": True},
    ):
        assert client.post(f"/api/live-exec/positions/{POSITION_ID}/close", json=bad_body).status_code == 400
    assert not calls

    # 200 或异常受理体（accepted=false / pair_id 不符 / execution_status 不符）均必须被 502 拦截，绝不伪报成功
    for bad_status, bad_payload in (
        (200, {"pair_id": POSITION_ID, "accepted": True, "execution_status": "pending"}),
        (202, {"pair_id": POSITION_ID, "accepted": False, "execution_status": "pending"}),
        (202, {"pair_id": "0" * 32, "accepted": True, "execution_status": "pending"}),
        (202, {"pair_id": POSITION_ID, "accepted": True, "execution_status": "done"}),
    ):
        install(lambda request, st=bad_status, pl=bad_payload: (calls.append(request), httpx.Response(st, json=pl))[1])
        resp_bad = client.post(f"/api/live-exec/positions/{POSITION_ID}/close", json=POSITION_CLOSE_BODY)
        assert resp_bad.status_code == (200 if False else 502)

    def not_found(request):
        calls.append(request)
        return httpx.Response(404, json={"error": "pair_not_found"})

    install(not_found)
    resp404 = client.post(f"/api/live-exec/positions/{POSITION_ID}/close", json=POSITION_CLOSE_BODY)
    assert resp404.status_code == 404
    assert "未找到该持仓对" in resp404.json()["detail"]

    # 409 仅透传白名单拒绝码，剥离任意上游诊断字段
    install(lambda request: (calls.append(request), httpx.Response(409, json={"error": "pair_not_active", "secret_diag": "leak"}))[1])
    resp409 = client.post(f"/api/live-exec/positions/{POSITION_ID}/close", json=POSITION_CLOSE_BODY)
    assert resp409.status_code == 409 and resp409.json() == {"error": "pair_not_active"}

    install(lambda request: (calls.append(request), httpx.Response(409, json={"error": "raw_internal_error", "detail": "leak"}))[1])
    resp409_unknown = client.post(f"/api/live-exec/positions/{POSITION_ID}/close", json=POSITION_CLOSE_BODY)
    assert resp409_unknown.status_code == 409 and resp409_unknown.json() == {"error": "conflict"}
