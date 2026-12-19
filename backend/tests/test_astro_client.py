import hashlib
import hmac

import httpx
import pytest

from app.services.astro_client import AstroClientError, AstroSdkClient, AstroSdkConfig


@pytest.mark.asyncio
async def test_list_pairs_sends_signed_raw_body_request() -> None:
    captured: dict[str, object] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["body"] = request.content.decode("utf-8")
        captured["headers"] = dict(request.headers)
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": [
                    {
                        "id": "Ab12Cd34Ef",
                        "name": "BTC",
                        "type": "FF",
                    }
                ],
            },
        )

    client = AstroSdkClient(
        AstroSdkConfig(
            base_url="https://astro.example",
            admin_prefix="admin",
            api_key="secret-key",
            verify_tls=False,
        ),
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    client._timestamp = lambda: 1234567890000  # type: ignore[method-assign]
    client._nonce = lambda: "nonce-1234567890"  # type: ignore[method-assign]

    pairs = await client.list_pairs()

    assert pairs[0]["name"] == "BTC"
    assert captured["path"] == "/admin/api/config/sdk-update-pair"
    assert captured["body"] == '{"action":"list"}'
    headers = captured["headers"]
    assert isinstance(headers, dict)
    assert headers["x-timestamp"] == "1234567890000"
    assert headers["x-nonce"] == "nonce-1234567890"
    canonical = "\n".join(
        [
            "1234567890000",
            "nonce-1234567890",
            "POST",
            "/admin/api/config/sdk-update-pair",
            '{"action":"list"}',
        ]
    )
    expected_sign = hmac.new(
        b"secret-key",
        canonical.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    assert headers["x-sign"] == expected_sign


@pytest.mark.asyncio
async def test_list_pairs_raises_bad_gateway_when_success_response_omits_data() -> None:
    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"code": 0})

    config = AstroSdkConfig(
        base_url="https://astro.example",
        admin_prefix="admin",
        api_key="secret-key",
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = AstroSdkClient(config, client=http_client)

        with pytest.raises(AstroClientError, match="did not contain a list") as exc_info:
            await client.list_pairs()

    assert exc_info.value.status_code == 502


@pytest.mark.asyncio
async def test_add_pair_sends_signed_add_payload() -> None:
    captured: dict[str, object] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["body"] = request.content.decode("utf-8")
        return httpx.Response(200, json={"code": 0, "message": "ok"})

    client = AstroSdkClient(
        AstroSdkConfig(
            base_url="https://astro.example",
            admin_prefix="admin",
            api_key="secret-key",
            verify_tls=False,
        ),
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    pair = {"name": "BTC", "type": "FF", "status": False, "disableOpen": True}

    result = await client.add_pair(pair)

    assert result["code"] == 0
    assert captured["path"] == "/admin/api/config/sdk-update-pair"
    assert captured["body"] == (
        '{"action":"add","pair":{"name":"BTC","type":"FF",'
        '"status":false,"disableOpen":true}}'
    )


@pytest.mark.asyncio
async def test_update_pair_sends_signed_update_payload() -> None:
    captured: dict[str, object] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = request.content.decode("utf-8")
        return httpx.Response(200, json={"code": 0, "message": "ok"})

    client = AstroSdkClient(
        AstroSdkConfig(
            base_url="https://astro.example",
            admin_prefix="admin",
            api_key="secret-key",
            verify_tls=False,
        ),
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    pair = {"name": "BTC", "type": "FF", "openPosition": "0.008000"}

    result = await client.update_pair(pair)

    assert result["code"] == 0
    assert captured["body"] == (
        '{"action":"update","pair":{"name":"BTC","type":"FF",'
        '"openPosition":"0.008000"}}'
    )


@pytest.mark.asyncio
async def test_add_pair_raises_for_nonzero_sdk_response() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"code": 1001, "message": "name already exists"})

    client = AstroSdkClient(
        AstroSdkConfig(
            base_url="https://astro.example",
            admin_prefix="admin",
            api_key="secret-key",
        ),
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    with pytest.raises(AstroClientError) as exc_info:
        await client.add_pair({"name": "BTC"})

    assert "name already exists" in exc_info.value.message


def test_paths_normalize_admin_prefix_slashes() -> None:
    config = AstroSdkConfig(
        base_url="https://astro.example",
        admin_prefix="/admin/",
        api_key="secret-key",
    )

    assert config.list_path == "/admin/api/config/sdk-update-pair"
    assert config.message_path == "/admin/api/config/sdk-send-message"


def test_httpx_verify_uses_tls_switch_and_custom_ca_bundle() -> None:
    assert (
        AstroSdkConfig(
            base_url="https://astro.example",
            admin_prefix="admin",
            api_key="secret-key",
        ).httpx_verify
        is True
    )
    assert (
        AstroSdkConfig(
            base_url="https://astro.example",
            admin_prefix="admin",
            api_key="secret-key",
            verify_tls=False,
            ca_bundle="/certs/astro-ca.pem",
        ).httpx_verify
        is False
    )
    assert (
        AstroSdkConfig(
            base_url="https://astro.example",
            admin_prefix="admin",
            api_key="secret-key",
            ca_bundle=" /certs/astro-ca.pem ",
        ).httpx_verify
        == "/certs/astro-ca.pem"
    )


@pytest.mark.asyncio
async def test_status_and_close_do_not_create_http_client() -> None:
    client = AstroSdkClient(
        AstroSdkConfig(
            base_url="",
            admin_prefix="",
            api_key="",
            verify_tls=False,
            ca_bundle="/certs/astro-ca.pem",
        )
    )

    status = client.status(dry_run_only=True)
    await client.aclose()

    assert status["configured"] is False
    assert status["verify_tls"] is False
    assert status["ca_bundle_configured"] is True
    assert client._client is None


@pytest.mark.asyncio
async def test_list_pairs_wraps_http_errors() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="bad signature")

    client = AstroSdkClient(
        AstroSdkConfig(
            base_url="https://astro.example",
            admin_prefix="admin",
            api_key="secret-key",
        ),
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    with pytest.raises(AstroClientError) as exc_info:
        await client.list_pairs()

    assert exc_info.value.status_code == 401
    assert "bad signature" in exc_info.value.message


@pytest.mark.asyncio
async def test_list_pairs_explains_ssl_certificate_errors() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(
            "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: self-signed certificate",
            request=request,
        )

    client = AstroSdkClient(
        AstroSdkConfig(
            base_url="https://astro.example",
            admin_prefix="admin",
            api_key="secret-key",
        ),
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    with pytest.raises(AstroClientError) as exc_info:
        await client.list_pairs()

    assert exc_info.value.status_code == 502
    assert "Astro TLS 证书校验失败" in exc_info.value.message
    assert "ASTRO_VERIFY_TLS=false" in exc_info.value.message
    assert "ASTRO_CA_BUNDLE" in exc_info.value.message


@pytest.mark.asyncio
async def test_delete_pair_sends_minimal_signed_payload_and_clears_cache() -> None:
    captured: dict[str, object] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["body"] = request.content.decode("utf-8")
        return httpx.Response(200, json={"code": 0, "message": "pair deleted"})

    client = AstroSdkClient(
        AstroSdkConfig(
            base_url="https://astro.example",
            admin_prefix="admin",
            api_key="secret-key",
            verify_tls=False,
        ),
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    client._pairs_cache = [{"id": "Ab12Cd34Ef", "name": "BTC"}]

    result = await client.delete_pair("  Ab12Cd34Ef  ")

    assert result["code"] == 0
    assert captured["path"] == "/admin/api/config/sdk-update-pair"
    assert captured["body"] == '{"action":"delete","pair":{"id":"Ab12Cd34Ef"}}'
    assert client._pairs_cache is None


@pytest.mark.asyncio
async def test_delete_pair_rejects_empty_id_without_network_call() -> None:
    called = 0

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal called
        called += 1
        return httpx.Response(200, json={"code": 0})

    client = AstroSdkClient(
        AstroSdkConfig(
            base_url="https://astro.example",
            admin_prefix="admin",
            api_key="secret-key",
        ),
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    for bad_id in ("", "   ", None):
        with pytest.raises(ValueError, match="non-empty"):
            await client.delete_pair(bad_id)  # type: ignore[arg-type]
    assert called == 0


@pytest.mark.asyncio
async def test_mutate_pair_http200_negative_code_sets_astro_code_without_breaking_explicitly_rejected() -> None:
    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"code": -1, "message": "pair id not found for delete"})

    client = AstroSdkClient(
        AstroSdkConfig(
            base_url="https://astro.example",
            admin_prefix="admin",
            api_key="secret-key",
        ),
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    with pytest.raises(AstroClientError) as exc_del:
        await client.delete_pair("card-404")
    assert exc_del.value.astro_code == -1
    assert exc_del.value.status_code == 502
    assert exc_del.value.has_response_body is False
    assert exc_del.value.explicitly_rejected is False

    # update_pair 遇到同响应保持原 explicitly_rejected=False 语义
    with pytest.raises(AstroClientError) as exc_upd:
        await client.update_pair({"id": "card-404", "name": "BTC"})
    assert exc_upd.value.astro_code == -1
    assert exc_upd.value.explicitly_rejected is False
