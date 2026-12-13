"""Offline tests for the manual-open gateway and independent auto pause."""

import ast
import asyncio
import hashlib
import json
import logging
import re
from copy import deepcopy
from dataclasses import replace
from inspect import isawaitable
from pathlib import Path

import httpx
import pytest
from auth_helpers import IsolatedSessionLookup, TEST_TOTP_SECRET, session_headers
from fastapi.testclient import TestClient

from app.api import live_exec_manual_open, routes_live_exec
from app.core.config import Settings
from app.db.auth import session_hash
from app.main import create_app

READ = "offline-private-read-token"
ADMIN = "offline-private-admin-token"
MACHINE = "a" * 64
CID = "0123456789abcdef" * 2
TOKEN = "offline-private-preflight-token"
ROOT = "/api/live-exec"
MANUAL = ROOT + "/manual-open"
PREFLIGHT = {
    "client_request_id": CID, "pair_ref": "crossex|HL:io/BTC-binance", "catalog_revision": "目录:1",
    "entry_mode": "taker_taker", "size": {"kind": "notional_usdt", "value": "12.345"},
    "max_slippage_bps": "30", "min_net_spread_bps": "0", "reason": "private-operator-note",
}
SUBMIT = {"client_request_id": CID, "preflight_token": TOKEN, "quote_hash": "a" * 16, "confirm": True}
CSRF = {"Origin": "https://radar.test", "X-Live-Exec-CSRF": "1", "Sec-Fetch-Site": "same-origin"}
PENDING = {"client_request_id": CID, "state": "PREFLIGHTING", "preflight_token": TOKEN}
QUEUED = {"client_request_id": CID, "state": "QUEUED"}
REAL_CLIENT = httpx.AsyncClient


@pytest.fixture
def context(monkeypatch, caplog):
    app = create_app(settings=Settings(
        environment="test", database_url="sqlite:///:memory:", dashboard_password="test-password",
        dashboard_totp_secret=TEST_TOTP_SECRET, dashboard_api_token=MACHINE,
        crossex_exec_url="http://exec.test:8795/", crossex_exec_api_key=READ, crossex_exec_admin_token=ADMIN,
    ))
    app.state.auth_store = IsolatedSessionLookup()
    client = TestClient(app, base_url="https://radar.test", headers=session_headers("secret"))
    calls = []
    clock = [100.0]
    logger = logging.getLogger("taoli1.audit.live_exec")
    logger.addHandler(caplog.handler)
    live_exec_manual_open.reset_rate_limits()
    monkeypatch.setattr(live_exec_manual_open, "monotonic", lambda: clock[0])

    def install(handler):
        async def transport(request):
            calls.append(request)
            response = handler(request)
            return await response if isawaitable(response) else response

        def factory(**kwargs):
            assert kwargs == {"timeout": 3.0, "trust_env": False, "follow_redirects": False}
            return REAL_CLIENT(**kwargs, transport=httpx.MockTransport(transport))

        monkeypatch.setattr(live_exec_manual_open.httpx, "AsyncClient", factory)

    def success(request):
        if request.method == "POST" and request.url.path.endswith("/preflight"):
            return httpx.Response(202, json=PENDING)
        if request.method == "POST" and request.url.path.endswith("/requests"):
            return httpx.Response(202, json=QUEUED)
        return httpx.Response(200, json=QUEUED, headers={"Set-Cookie": "upstream=private", "X-Private": ADMIN})

    install(success)
    try:
        yield app, client, calls, install, clock
    finally:
        live_exec_manual_open.reset_rate_limits()
        logger.removeHandler(caplog.handler)


def post(client, operation="preflight", body=PREFLIGHT, **kwargs):
    headers = kwargs.pop("headers", None)
    if headers is None:
        headers = {**CSRF, "Idempotency-Key": CID}
    return client.post(f"{MANUAL}/{operation}", headers=headers, json=body, **kwargs)


@pytest.mark.parametrize("method,path", [
    ("GET", "/candidates"), ("GET", f"/requests/{CID}"), ("POST", "/preflight"), ("POST", "/requests"),
])
@pytest.mark.parametrize("auth", ["anonymous", "machine", "dev", "mobile", "missing_2fa"])
def test_each_route_requires_full_2fa_session(context, method, path, auth):
    app, _, calls, _, _ = context
    headers = {**CSRF, "Idempotency-Key": CID}
    if auth == "machine":
        headers["X-Api-Token"] = MACHINE
    if auth == "dev":
        app.state.settings = replace(app.state.settings, dashboard_auth_disabled=True)
    if auth == "mobile":
        async def authenticate(token, now):
            return session_hash(token), "mobile"
        app.state.auth_store.authenticate = authenticate
    if auth == "missing_2fa":
        app.state.settings = replace(app.state.settings, dashboard_totp_secret="")
    if auth in {"mobile", "missing_2fa"}:
        headers.update(session_headers("secret"))
    response = TestClient(app, base_url="https://radar.test", headers=headers).request(method, MANUAL + path)
    assert response.status_code == (403 if auth == "mobile" else 401)
    assert not calls


@pytest.mark.parametrize("operation,body", [("preflight", PREFLIGHT), ("requests", SUBMIT)])
@pytest.mark.parametrize("headers", [
    [], [("Sec-Fetch-Site", "same-origin")],
    [("Origin", "https://radar.test"), ("X-Live-Exec-CSRF", "1")],
    [*CSRF.items(), ("Sec-Fetch-Site", "same-origin")],
    [*CSRF.items(), ("Sec-Fetch-Site", "cross-site")],
    list({**CSRF, "Sec-Fetch-Site": "same-site"}.items()),
    list({**CSRF, "Origin": "https://evil.test"}.items()),
    list({**CSRF, "X-Live-Exec-CSRF": "0"}.items()),
    [*CSRF.items(), ("Origin", "https://radar.test")],
    [*CSRF.items(), ("Host", "radar.test"), ("Host", "radar.test")],
])
def test_strict_write_source(context, operation, body, headers):
    _, client, calls, _, _ = context
    response = post(client, operation, body, headers=[*headers, ("Idempotency-Key", CID)])
    assert response.status_code == 403
    assert response.json() == {"error": "csrf_failed", "detail": "请求来源校验失败，请从本站实盘页面操作"}
    assert not calls


def test_read_uses_read_token_no_write_headers_and_no_store(context):
    _, client, calls, _, _ = context
    for path, query in (("/candidates", {"q": "BTC 合约", "cursor": "rev:12-a_1.0", "limit": "200"}),
                        (f"/requests/{CID}", {})):
        response = client.get(MANUAL + path, params=query)
        assert response.status_code == 200 and response.json() == {"available": True, "data": QUEUED}
        assert response.headers["cache-control"] == "no-store"
        assert "set-cookie" not in response.headers and "x-private" not in response.headers
        request = calls[-1]
        assert request.url.path == "/api/v1/manual-open" + path
        assert dict(request.url.params) == query
        assert request.headers["x-api-token"] == READ
        assert all(name not in request.headers for name in ("cookie", "origin", "idempotency-key"))


@pytest.mark.parametrize("query", [
    "extra=1", "q=a&q=b", "cursor=a&cursor=a", "limit=1&limit=2", "q=%00", "q=" + "a" * 65,
    "cursor=../x", "cursor=" + "a" * 129, "limit=0", "limit=201", "limit=-1", "limit=1.0", "limit=no",
])
def test_invalid_candidate_query(context, query):
    _, client, calls, _, _ = context
    response = client.get(f"{MANUAL}/candidates?{query}")
    assert response.status_code in {400, 422}
    assert response.json()["error"] == "invalid_query"
    assert response.headers["cache-control"] == "no-store"
    assert not calls


def test_status_id_query_and_404_contract(context):
    _, client, calls, install, _ = context
    for request_id in ("abc", CID.upper(), CID + "1", "bad.id"):
        response = client.get(f"{MANUAL}/requests/{request_id}")
        assert response.status_code == 400 and response.json()["error"] == "invalid_idempotency_key"
    for operation in (f"requests/{CID}", "preflight", "requests"):
        response = (client.get(f"{MANUAL}/{operation}?q=a") if "/" in operation
                    else post(client, f"{operation}?q=a"))
        assert response.status_code == 400 and response.json()["error"] == "invalid_query"
    assert not calls
    install(lambda request: httpx.Response(404, json={"error": "private", "detail": ADMIN}))
    response = client.get(f"{MANUAL}/requests/{CID}")
    assert response.status_code == 404
    assert response.json() == {"error": "request_not_found", "detail": "未找到该手动开仓请求"}
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("operation,body", [("preflight", PREFLIGHT), ("requests", SUBMIT)])
def test_distinct_admin_token_required(context, operation, body):
    app, client, calls, _, _ = context
    for token in (READ, ""):
        app.state.settings = replace(app.state.settings, crossex_exec_admin_token=token)
        assert post(client, operation, body).status_code == 503
    assert not calls


@pytest.mark.parametrize("keys", [[], [CID, CID], [CID.upper()], ["f" * 32], ["bad"]])
def test_idempotency_header_matches_unique_body_id(context, keys):
    _, client, calls, _, _ = context
    response = post(client, headers=[*CSRF.items(), *(("Idempotency-Key", key) for key in keys)])
    assert response.status_code == 400 and response.json()["error"] == "invalid_idempotency_key"
    assert not calls


def test_body_id_must_be_a_lowercase_hex_string(context):
    _, client, calls, _, _ = context
    for value in (CID.upper(), "", 123, None):
        response = post(client, body={**PREFLIGHT, "client_request_id": value})
        assert response.status_code == 400 and response.json()["error"] == "invalid_idempotency_key"
    assert not calls


@pytest.mark.parametrize("content,extra,status", [
    (b'{"size":{"value":"1","value":"2"}}', [], 400),
    (b'{"client_request_id":0,"client_request_id":1}', [], 400),
    (b'{"value":NaN}', [], 400), (b'{"value":Infinity}', [], 400),
    (b'{"value":-Infinity}', [], 400), (b'[]', [], 400), (b' ' * 8193, [], 413),
    (b'{}', [("Content-Type", "application/json")], 400),
    (b'{}', [("Content-Length", "2"), ("Content-Length", "2")], 400),
    (b'{}', [("Transfer-Encoding", "chunked")], 400),
    (b'{}', [("Content-Length", "3")], 400),
])
def test_strict_json_transport(context, content, extra, status):
    _, client, calls, _, _ = context
    headers = [*CSRF.items(), ("Idempotency-Key", CID), ("Content-Type", "application/json"), *extra]
    response = client.post(f"{MANUAL}/preflight", headers=headers, content=content)
    assert response.status_code == status
    assert response.json()["error"] == ("body_too_large" if status == 413 else "invalid_body")
    assert not calls


@pytest.mark.parametrize("value", ["0", "0.00", "1e2", "-0", "+1", " 1", "01", "1.", "0.1234567890123", 1, 1.5, True])
def test_preflight_rejects_noncanonical_or_nonpositive_size(context, value):
    _, client, calls, _, _ = context
    response = post(client, body={**PREFLIGHT, "size": {"kind": "notional_usdt", "value": value}})
    assert response.status_code == 400 and response.json()["error"] == "invalid_size"
    assert not calls


@pytest.mark.parametrize("field,value,error", [
    ("size", {"kind": "notional_usdt", "value": "1", "leverage": 3}, "invalid_size"),
    ("size", {"kind": [], "value": "4"}, "invalid_size"),
    ("market", "spoofed", "invalid_body"), ("entry_mode", "maker_taker", "unsupported_entry_mode"),
    ("pair_ref", "bad\nmarket", "invalid_body"), ("pair_ref", "ab", "invalid_body"),
    ("catalog_revision", True, "invalid_body"), ("catalog_revision", 1.0, "invalid_body"),
    ("catalog_revision", -1, "invalid_body"), ("catalog_revision", "", "invalid_body"),
    ("reason", "   ", "invalid_body"), ("reason", "unsafe\x00", "invalid_body"),
    ("reason", "a" * 201, "invalid_body"),
    ("min_net_spread_bps", "-0.01", "invalid_protection"), ("min_net_spread_bps", "-0", "invalid_protection"),
    ("min_net_spread_bps", "301", "invalid_protection"), ("max_slippage_bps", "0.999", "invalid_protection"),
    ("max_slippage_bps", "30.001", "invalid_protection"), ("max_slippage_bps", "1e1", "invalid_protection"),
    ("max_slippage_bps", 10.0, "invalid_protection"),
])
def test_preflight_rejects_invalid_fields(context, field, value, error):
    _, client, calls, _, _ = context
    response = post(client, body={**PREFLIGHT, field: value})
    assert response.status_code == 400 and response.json()["error"] == error
    assert not calls


@pytest.mark.parametrize("override", [
    {"confirm": False}, {"confirm": 1}, {"pair_ref": PREFLIGHT["pair_ref"]},
    {"size": PREFLIGHT["size"]}, {"reason": PREFLIGHT["reason"]}, {"min_net_spread_bps": "0"},
    {"preflight_token": "too-short"}, {"preflight_token": TOKEN + "/not-a-token"},
    {"quote_hash": "F" * 16}, {"acks": {"extra": True}}, {"acks": {"oi_missing": 1}}, {"acks": []},
])
def test_submit_rejects_unfrozen_parameters_and_bad_confirmations(context, override):
    _, client, calls, _, _ = context
    response = post(client, "requests", {**SUBMIT, **override})
    assert response.status_code == 400 and response.json()["error"] == "invalid_body"
    assert not calls


def test_write_forwarding_session_binding_and_audit_redaction(context, caplog):
    _, client, calls, install, _ = context
    preflight = deepcopy(PREFLIGHT)
    preflight["catalog_revision"] = 0
    preflight["size"] = {"kind": "common_base_qty", "value": "0.000000000001"}
    submit = {**SUBMIT, "acks": {"oi_missing": True, "volume_too_low": False}}
    for operation, body, expected in (("preflight", preflight, PENDING), ("requests", submit, QUEUED)):
        response = post(client, operation, body, headers={
            **CSRF, "Idempotency-Key": CID, "X-Live-Exec-Actor-Hash": "forged", "X-Live-Exec-Session-Hash": "forged",
        })
        assert response.status_code == 202 and response.json() == {"available": True, "data": expected}
        request = calls[-1]
        assert request.url.path == f"/api/v1/manual-open/{operation}" and json.loads(request.content) == body
        assert request.headers["idempotency-key"] == CID and request.headers["x-api-token"] == ADMIN
        assert re.fullmatch(r"[0-9a-f]{64}", request.headers["x-live-exec-actor-hash"])
        cookie = session_headers("secret")["Cookie"].split("=", 1)[-1]
        assert request.headers["x-live-exec-session-hash"] == session_hash(cookie)
        assert all(name not in request.headers for name in ("cookie", "origin", "x-live-exec-csrf"))
    assert calls[0].headers["x-live-exec-actor-hash"] == calls[1].headers["x-live-exec-actor-hash"]
    live_exec_manual_open.reset_rate_limits()
    install(lambda request: httpx.Response(200, json=QUEUED))
    assert post(client, "requests", submit).status_code == 200
    assert "idempotent=True" in caplog.text
    for record in [r for r in caplog.records if r.name == "taoli1.audit.live_exec"]:
        assert re.fullmatch(
            r"actor=session:[0-9a-f]{16} interface=POST:/manual-open/(?:preflight|requests) "
            r"target_sha256=[0-9a-f]{16} request_sha256=[0-9a-f]{16} status=(?:200|202) "
            r"result_code=ok latency_ms=\d+ idempotent=(?:True|False)",
            record.getMessage(),
        )
    assert hashlib.sha256(CID.encode()).hexdigest()[:16] in caplog.text
    for private in ("reason", "preflight_token", TOKEN, ADMIN, READ, CID, "Cookie", cookie, PREFLIGHT["reason"]):
        assert private not in caplog.text


def test_per_session_independent_rate_windows(context):
    _, client, calls, _, clock = context
    assert post(client).status_code == 202
    assert post(client, "requests", SUBMIT).status_code == 202
    for operation, body in (("preflight", PREFLIGHT), ("requests", SUBMIT)):
        response = post(client, operation, body)
        assert response.status_code == 429
        assert response.json() == {"error": "rate_limited", "detail": "操作过于频繁，请稍后再试"}
    assert post(client, headers={**CSRF, **session_headers("pw"), "Idempotency-Key": CID}).status_code == 202
    assert calls[0].headers["x-live-exec-session-hash"] != calls[-1].headers["x-live-exec-session-hash"]
    clock[0] += 1
    assert post(client).status_code == 202
    assert post(client, "requests", SUBMIT).status_code == 429
    clock[0] += 2
    assert post(client, "requests", SUBMIT).status_code == 202
    assert len(calls) == 5


@pytest.mark.parametrize("operation,body,status,data", [
    ("preflight", PREFLIGHT, 200, PENDING),
    ("preflight", PREFLIGHT, 202, {**PENDING, "state": "READY"}),
    ("preflight", PREFLIGHT, 202, {**PENDING, "preflight_token": ""}),
    ("preflight", PREFLIGHT, 202, []),
    ("requests", SUBMIT, 202, {**QUEUED, "client_request_id": "f" * 32}),
    ("requests", SUBMIT, 200, {**QUEUED, "state": "  "}),
    ("requests", SUBMIT, 202, {**QUEUED, "state": 7}),
    ("requests", SUBMIT, 302, QUEUED),
])
def test_malformed_upstream_acceptance_fails_closed(context, operation, body, status, data):
    _, client, calls, install, _ = context
    install(lambda request: httpx.Response(status, json=data, headers={"Location": "http://redirect.test/"}))
    response = post(client, operation, body)
    assert response.status_code == 502 and response.json()["error"] == "invalid_upstream_response"
    assert len(calls) == 1


@pytest.mark.parametrize("status,code,expected,blocking", [
    (400, "invalid_size", "invalid_size", None), (403, "session_binding_invalid", "session_binding_invalid", None),
    (404, "request_not_found", "request_not_found", None), (429, "rate_limited", "rate_limited", None),
    (503, "busy", "busy", None), (503, "private_internal_error", "temporarily_unavailable", None),
    (409, "quote_expired", "quote_expired", ["opening_paused", "spread_below_min"]),
    (409, "quote_expired", "quote_expired", ["opening_paused", "private_internal_error"]),
    (409, "private_internal_error", "recovery_required", ["opening_paused"]),
    (409, "invalid_size", "recovery_required", None),
])
def test_upstream_errors_use_status_specific_allowlist(context, caplog, status, code, expected, blocking):
    _, client, calls, install, _ = context
    install(lambda request: httpx.Response(status, json={
        "error": code, "detail": ADMIN, "diagnostic": TOKEN, "blocking_codes": blocking,
    }, headers={"Set-Cookie": "bad=1"}))
    response = post(client)
    assert response.status_code == status and response.json()["error"] == expected
    expected_keys = {"error", "detail"}
    if blocking == ["opening_paused", "spread_below_min"]:
        assert response.json()["blocking_codes"] == blocking
        expected_keys.add("blocking_codes")
    assert response.json().keys() == expected_keys
    assert "set-cookie" not in response.headers
    assert len(calls) == 1
    for private in (ADMIN, TOKEN, "private_internal_error"):
        assert private not in response.text and private not in caplog.text


def test_upstream_401_has_distinct_detail_and_keeps_local_session(context):
    _, client, calls, install, _ = context
    install(lambda request: httpx.Response(401, json={"detail": "Authentication required"},
                                           headers={"Set-Cookie": "taoli1_session=; Max-Age=0"}))
    for response in (post(client), client.get(f"{MANUAL}/requests/{CID}")):
        assert response.status_code == 401
        assert response.json() == {"error": "upstream_auth_failed", "detail": "实盘服务认证失败"}
        assert "set-cookie" not in response.headers
    assert len(calls) == 2


@pytest.mark.parametrize("network_timeout", [True, False])
def test_write_timeout_queries_original_request_without_retry(context, monkeypatch, network_timeout):
    _, client, calls, install, _ = context
    real_timeout = live_exec_manual_open.asyncio.timeout
    deadlines = []

    def timeout(seconds):
        deadlines.append(seconds)
        return real_timeout(seconds if network_timeout else 0.05)

    async def handler(request):
        if request.method == "GET":
            return httpx.Response(200, json=QUEUED)
        if network_timeout:
            raise httpx.ReadTimeout(ADMIN, request=request)
        await asyncio.Future()

    monkeypatch.setattr(live_exec_manual_open.asyncio, "timeout", timeout)
    install(handler)
    response = post(client, "requests", SUBMIT)
    assert response.status_code == 504
    assert response.json() == {"error": "upstream_timeout", "retry_policy": "query_only",
                               "detail": "实盘服务受理超时，结果可能已生效，请按原请求号查态核实"}
    assert len(calls) == 1 and calls[0].headers["idempotency-key"] == CID
    assert client.get(f"{MANUAL}/requests/{CID}").status_code == 200
    assert deadlines == [3.0, 3.0]
    assert [request.method for request in calls] == ["POST", "GET"]


@pytest.mark.parametrize("action,paused", [("auto-pause", False), ("auto-resume", True)])
def test_independent_auto_pause_preserves_admin_contract(context, action, paused):
    _, client, calls, install, _ = context
    path = f"{ROOT}/opening/{action}"
    assert client.post(path, headers=CSRF, json={"expected_paused": int(paused)}).status_code == 400
    assert not calls
    body = {"expected_paused": paused}
    assert client.post(path, headers=CSRF, json=body).status_code == 200
    assert calls[0].url.path == f"/api/v1/opening/{action}"
    assert calls[0].headers["x-api-token"] == ADMIN and json.loads(calls[0].content) == body
    conflict = b'{ "error": "revision_conflict", "auto_opening_paused": true }'
    install(lambda request: httpx.Response(409, content=conflict))
    response = client.post(path, headers=CSRF, json=body)
    assert response.status_code == 409 and response.content == conflict


def test_update_validator_has_no_dead_positions_branch():
    module = ast.parse(Path(routes_live_exec.__file__).read_text(encoding="utf-8"))
    validator = next(node for node in module.body if isinstance(node, ast.FunctionDef) and node.name == "_validate_update")
    assert not any(isinstance(branch, ast.If) and ast.unparse(branch.test) == "resource == 'positions'"
                   for branch in validator.body)
