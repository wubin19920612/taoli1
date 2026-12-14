"""Tests for the unified CrossEx live-exec display catalog endpoints (Web + Mobile)."""
from __future__ import annotations

import time
from unittest.mock import AsyncMock

import httpx
import pytest
from auth_helpers import TEST_TOTP_SECRET
from test_mobile_pins import login

from app.core.config import Settings
from app.db.auth import AuthStore
from app.main import create_app
from app.services.live_exec_display import (
    ALERT_REASONS,
    CANCEL_REASONS,
    EXCHANGES,
    EXIT_REASONS,
    FAILURE_LABELS,
    OPENING_SKIPS,
    POSITION_STATUSES,
    get_display_catalog,
    get_display_catalog_etag,
)

WEB_CATALOG = "/api/live-exec/display-catalog"
MOBILE_CATALOG = "/api/mobile/live-exec/display-catalog"


@pytest.fixture
async def app():
    settings = Settings(
        environment="production",
        database_url="sqlite:///:memory:",
        dashboard_password="fixture",
        dashboard_totp_secret=TEST_TOTP_SECRET,
        crossex_exec_url="",
    )
    app = create_app(settings=settings, start_background_workers=False)
    app.state.auth_store = await AuthStore.open(":memory:")
    app.state.feishu_notifier = AsyncMock()
    try:
        yield app
    finally:
        await app.state.auth_store.close()


@pytest.fixture
async def client(app):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://test",
    ) as local_client:
        yield local_client


async def test_display_catalog_requires_auth(client):
    assert (await client.get(WEB_CATALOG)).status_code == 401
    assert (await client.get(MOBILE_CATALOG)).status_code == 401


async def test_display_catalog_scope_and_parity(client):
    await login(client, "mobile_readonly", int(time.time() // 30))
    assert (await client.get(WEB_CATALOG)).status_code == 403
    mobile_resp = await client.get(MOBILE_CATALOG)
    assert mobile_resp.status_code == 200
    assert mobile_resp.headers["etag"] == get_display_catalog_etag()
    assert mobile_resp.headers["cache-control"] == "private, no-cache"
    vary_tokens = {token.strip().lower() for token in mobile_resp.headers["vary"].split(",")}
    assert "cookie" in vary_tokens

    # Full session (fresh cookies) can read both paths and receives byte-identical canonical JSON & ETag.
    client.cookies.clear()
    await login(client, "full", int(time.time() // 30) + 1)
    web_resp = await client.get(WEB_CATALOG)
    mobile_resp_full = await client.get(MOBILE_CATALOG)
    assert web_resp.status_code == 200
    assert mobile_resp_full.status_code == 200
    assert web_resp.content == mobile_resp_full.content
    assert web_resp.headers["etag"] == mobile_resp_full.headers["etag"]
    assert web_resp.json() == get_display_catalog()
    import json as _json
    assert web_resp.content == _json.dumps(
        web_resp.json(), ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False,
    ).encode("utf-8")


async def test_display_catalog_etag_negotiation_and_query_validation(client):
    await login(client, "full", int(time.time() // 30))
    etag = get_display_catalog_etag()

    for path in (WEB_CATALOG, MOBILE_CATALOG):
        # Exact match, weak ETag, multi-ETag list, and wildcard all return 304.
        for header_val in (etag, f"W/{etag}", f'"other", {etag}', "*"):
            resp = await client.get(path, headers={"If-None-Match": header_val})
            assert resp.status_code == 304
            assert resp.content == b""
            assert resp.headers["etag"] == etag
            assert resp.headers["cache-control"] == "private, no-cache"

        # Repeated If-None-Match headers are merged per RFC 9110.
        repeated = await client.get(path, headers=[("If-None-Match", '"other"'), ("If-None-Match", etag)])
        assert repeated.status_code == 304
        assert repeated.content == b""

        # Quoted commas / wildcards and malformed headers must NOT trigger false 304.
        for bad_inm in ('"stale-version"', '"foo, *, bar"', '"bad tag", ' + etag, f'w/{etag}', f'"other", {etag}, broken'):
            stale = await client.get(path, headers={"If-None-Match": bad_inm})
            assert stale.status_code == 200, bad_inm
            assert stale.json()["catalog_version"] == etag.strip('"')

        # Unknown query parameters are rejected with 422.
        bad = await client.get(path, params={"extra": "1"})
        assert bad.status_code == 422


def test_display_catalog_completeness_and_schema():
    catalog = get_display_catalog()
    assert catalog["schema_version"] == 1
    assert isinstance(catalog["catalog_version"], str) and len(catalog["catalog_version"]) == 12
    assert catalog["exit_reasons"] == EXIT_REASONS
    assert catalog["cancel_reasons"] == CANCEL_REASONS
    assert catalog["alert_reasons"] == ALERT_REASONS
    assert catalog["opening_skips"] == list(OPENING_SKIPS)
    assert catalog["position_statuses"] == POSITION_STATUSES
    assert catalog["failure_labels"] == FAILURE_LABELS
    assert catalog["exchanges"] == EXCHANGES

    # Verify Wave 6.6-6.8 and manual close keys are all present.
    skip_keys = [item["key"] for item in catalog["opening_skips"]]
    assert len(skip_keys) == len(set(skip_keys)) == 15
    assert {"identity_price_mismatch", "tick_too_coarse", "exchange_open_excluded"} <= set(skip_keys)
    assert {"program_income_unverifiable", "wave68_config_invalid", "deployment_cap_exceeded", "fills_pending"} <= set(catalog["alert_reasons"])
    assert catalog["exit_reasons"]["manual_close"]["label"] == "手动平仓"
    assert catalog["cancel_reasons"]["manual_close"] == "手动撤销"
    assert catalog["cancel_reasons"]["maker_status_unavailable"] == "状态不可核实"
    for spec in catalog["exit_reasons"].values():
        assert spec["tone"] in {"positive", "warning", "danger", "neutral"}
