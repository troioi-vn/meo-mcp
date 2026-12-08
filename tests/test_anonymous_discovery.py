"""MCP directories list the catalog without an account; nothing else opens.

The handshakes (`initialize`, `server/discover`) and tool calls without a token
must keep the exact 401 challenge OAuth clients start from, and a request that carries any credential must be
judged by the bearer check as before.
"""

import base64
from datetime import timedelta
from uuid import uuid4

import httpx
import pytest
import respx
from mcp_types import (
    CLIENT_CAPABILITIES_META_KEY,
    CLIENT_INFO_META_KEY,
    LATEST_PROTOCOL_VERSION,
    PROTOCOL_VERSION_META_KEY,
)

from meo_mcp.config import Settings
from meo_mcp.database import AccessTokenRecord, Base, Grant, make_session_factory
from meo_mcp.main import create_app
from meo_mcp.oauth import ALLOWED_SCOPES
from meo_mcp.security import TokenCipher, digest, now

KEY = base64.urlsafe_b64encode(b"x" * 32).rstrip(b"=").decode()
LEGACY = {"Accept": "application/json, text/event-stream"}
MODERN_META = {
    PROTOCOL_VERSION_META_KEY: LATEST_PROTOCOL_VERSION,
    CLIENT_CAPABILITIES_META_KEY: {},
    CLIENT_INFO_META_KEY: {"name": "directory-crawler", "version": "1.0"},
}


def settings_for(tmp_path, **overrides) -> Settings:
    return Settings(
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'anonymous.db'}",
        token_encryption_key=KEY,
        meo_connector_hmac_secret="hmac",
        meo_connector_api_key="key",
        **overrides,
    )


async def seed_token(settings: Settings, access_token: str) -> None:
    engine, sessions = make_session_factory(settings.database_url)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    grant = Grant(
        id=uuid4(),
        client_id="client-id",
        subject="42",
        scopes=ALLOWED_SCOPES,
        delegated_token_ciphertext=TokenCipher(KEY).encrypt("1|delegated-pat"),
        expires_at=now() + timedelta(days=1),
    )
    async with sessions() as session:
        session.add(grant)
        await session.flush()
        session.add(
            AccessTokenRecord(
                token_hash=digest(access_token),
                grant_id=grant.id,
                client_id=grant.client_id,
                scopes=grant.scopes,
                subject=grant.subject,
                resource=settings.resource,
                expires_at=now() + timedelta(hours=1),
            )
        )
        await session.commit()
    await engine.dispose()


def rpc(method: str, request_id: int | None = 1, params: dict | None = None) -> dict:
    message = {"jsonrpc": "2.0", "method": method}
    if request_id is not None:
        message["id"] = request_id
    if params is not None:
        message["params"] = params
    return message


def modern(method: str) -> dict[str, str]:
    return {**LEGACY, "Mcp-Protocol-Version": LATEST_PROTOCOL_VERSION, "Mcp-Method": method}


def assert_oauth_challenge(response: httpx.Response) -> None:
    assert response.status_code == 401
    challenge = response.headers["www-authenticate"]
    assert challenge.startswith("Bearer ")
    assert (
        'resource_metadata="https://mcp.example.com/.well-known/oauth-protected-resource/mcp"'
        in (challenge)
    )
    assert f'scope="{" ".join(ALLOWED_SCOPES)}"' in challenge


INITIALIZE = rpc(
    "initialize",
    params={
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "oauth-client", "version": "1.0"},
    },
)


@pytest.mark.asyncio
async def test_anonymous_initialize_gets_the_oauth_challenge(tmp_path) -> None:
    """Clients start OAuth only when their first request is refused."""
    settings = settings_for(tmp_path)
    app = create_app(settings)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=str(settings.public_base_url)
        ) as client,
    ):
        valid = await client.post("/mcp", headers=LEGACY, json=INITIALIZE)
        no_params = await client.post("/mcp", headers=LEGACY, json=rpc("initialize"))

    assert_oauth_challenge(valid)
    assert_oauth_challenge(no_params)


@pytest.mark.asyncio
async def test_anonymous_legacy_client_gets_the_same_catalog_as_a_full_grant(tmp_path) -> None:
    settings = settings_for(tmp_path)
    await seed_token(settings, "full-grant-token")
    app = create_app(settings)
    versioned = {**LEGACY, "Mcp-Protocol-Version": "2025-06-18"}
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=str(settings.public_base_url)
        ) as client,
    ):
        initialized = await client.post(
            "/mcp",
            headers={**LEGACY, "Authorization": "Bearer full-grant-token"},
            json=INITIALIZE,
        )
        notified = await client.post(
            "/mcp", headers=versioned, json=rpc("notifications/initialized", None)
        )
        pinged = await client.post("/mcp", headers=versioned, json=rpc("ping", 2))
        anonymous = await client.post("/mcp", headers=versioned, json=rpc("tools/list", 3))
        prompts = await client.post("/mcp", headers=versioned, json=rpc("prompts/list", 4))
        resources = await client.post("/mcp", headers=versioned, json=rpc("resources/list", 5))
        templates = await client.post(
            "/mcp", headers=versioned, json=rpc("resources/templates/list", 6)
        )
        authenticated = await client.post(
            "/mcp",
            headers={**versioned, "Authorization": "Bearer full-grant-token"},
            json=rpc("tools/list", 3),
        )

    assert initialized.status_code == 200
    assert initialized.json()["result"]["serverInfo"]["name"] == "Meo Mai Moi"
    assert notified.status_code == 202
    assert pinged.json()["result"] == {}
    assert prompts.json()["result"]["prompts"] == []
    assert resources.json()["result"]["resources"] == []
    assert templates.json()["result"]["resourceTemplates"] == []
    assert anonymous.status_code == 200
    tools = anonymous.json()["result"]["tools"]
    assert {tool["name"] for tool in tools} >= {"list_pets", "delete_pet"}
    assert all("inputSchema" in tool and "annotations" in tool for tool in tools)
    # No per-scope filtering exists to preserve: every caller sees one catalog.
    assert anonymous.json() == authenticated.json()


@pytest.mark.asyncio
async def test_anonymous_modern_client_lists_tools_but_cannot_discover(tmp_path) -> None:
    """`server/discover` decides "connected"; the catalog needs no handshake."""
    settings = settings_for(tmp_path)
    app = create_app(settings)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=str(settings.public_base_url)
        ) as client,
    ):
        discovered = await client.post(
            "/mcp",
            headers=modern("server/discover"),
            json=rpc("server/discover", params={"_meta": MODERN_META}),
        )
        listed = await client.post(
            "/mcp",
            headers=modern("tools/list"),
            json=rpc("tools/list", 2, {"_meta": MODERN_META}),
        )

    assert_oauth_challenge(discovered)
    assert listed.status_code == 200
    assert listed.json()["result"]["tools"][0]["name"] == "list_pets"


@pytest.mark.asyncio
async def test_anonymous_tool_call_keeps_the_oauth_challenge_and_never_reaches_meo(
    tmp_path,
) -> None:
    settings = settings_for(tmp_path)
    app = create_app(settings)
    call = {"name": "list_pets", "arguments": {}}
    with respx.mock(assert_all_called=False) as upstream:
        meo = upstream.route(host="app.example.com").mock(return_value=httpx.Response(200))
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url=str(settings.public_base_url)
            ) as client,
        ):
            legacy = await client.post(
                "/mcp",
                headers={**LEGACY, "Mcp-Protocol-Version": "2025-06-18"},
                json=rpc("tools/call", params=call),
            )
            modern_call = await client.post(
                "/mcp",
                headers={**modern("tools/call"), "Mcp-Name": "list_pets"},
                json=rpc("tools/call", params={**call, "_meta": MODERN_META}),
            )
            # The body decides, not a header naming a discovery method.
            disguised = await client.post(
                "/mcp", headers=modern("tools/list"), json=rpc("tools/call", params=call)
            )
            batch = await client.post("/mcp", headers=LEGACY, json=[rpc("tools/list")])
            # Malformed input must not turn the challenge into a server error.
            object_method = await client.post(
                "/mcp", headers=LEGACY, json={"jsonrpc": "2.0", "id": 1, "method": {}}
            )
            array_method = await client.post(
                "/mcp", headers=LEGACY, json={"jsonrpc": "2.0", "id": 1, "method": []}
            )
            wrong_version = await client.post(
                "/mcp", headers=LEGACY, json={"jsonrpc": "1.0", "id": 1, "method": "tools/list"}
            )
            no_id = await client.post(
                "/mcp", headers=LEGACY, json={"jsonrpc": "2.0", "method": "tools/list"}
            )
            bool_id = await client.post(
                "/mcp", headers=LEGACY, json={"jsonrpc": "2.0", "id": True, "method": "tools/list"}
            )
            list_params = await client.post(
                "/mcp",
                headers=LEGACY,
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": []},
            )
            nan_param = await client.post(
                "/mcp",
                headers={**LEGACY, "Content-Type": "application/json"},
                content=b'{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{"x":NaN}}',
            )
            utf16 = await client.post(
                "/mcp",
                headers={**LEGACY, "Content-Type": "application/json"},
                content='{"jsonrpc":"2.0","id":1,"method":"tools/list"}'.encode("utf-16"),
            )
            too_deep = await client.post(
                "/mcp",
                headers={**LEGACY, "Content-Type": "application/json"},
                content=b"[" * 100_000 + b"]" * 100_000,
            )
            not_json = await client.post(
                "/mcp",
                headers={**LEGACY, "Content-Type": "application/json"},
                content=b"{not json",
            )
            stream = await client.get("/mcp", headers={"Accept": "text/event-stream"})
            subscribe = await client.post(
                "/mcp", headers=modern("subscriptions/listen"), json=rpc("subscriptions/listen")
            )

    for response in (
        legacy,
        modern_call,
        disguised,
        batch,
        object_method,
        array_method,
        wrong_version,
        no_id,
        bool_id,
        list_params,
        nan_param,
        utf16,
        too_deep,
        not_json,
        stream,
        subscribe,
    ):
        assert_oauth_challenge(response)
    assert not meo.called


@pytest.mark.asyncio
async def test_any_credential_is_judged_by_the_bearer_check(tmp_path) -> None:
    """An expired or foreign token must still 401 so the client refreshes."""
    settings = settings_for(tmp_path)
    await seed_token(settings, "some-other-token")
    app = create_app(settings)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=str(settings.public_base_url)
        ) as client,
    ):
        invalid = await client.post(
            "/mcp",
            headers={**LEGACY, "Authorization": "Bearer not-a-token"},
            json=rpc("tools/list"),
        )
        empty = await client.post(
            "/mcp", headers={**LEGACY, "Authorization": ""}, json=rpc("tools/list")
        )

    assert_oauth_challenge(invalid)
    assert_oauth_challenge(empty)


@pytest.mark.asyncio
async def test_disabled_anonymous_discovery_refuses_every_discovery_method(tmp_path) -> None:
    settings = settings_for(tmp_path, anonymous_discovery_enabled=False)
    app = create_app(settings)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=str(settings.public_base_url)
        ) as client,
    ):
        listed = await client.post("/mcp", headers=LEGACY, json=rpc("tools/list"))
        pinged = await client.post("/mcp", headers=LEGACY, json=rpc("ping"))
        discovered = await client.post(
            "/mcp",
            headers=modern("server/discover"),
            json=rpc("server/discover", params={"_meta": MODERN_META}),
        )
        notified = await client.post(
            "/mcp", headers=LEGACY, json=rpc("notifications/initialized", None)
        )
        prompts = await client.post("/mcp", headers=LEGACY, json=rpc("prompts/list"))
        resources = await client.post("/mcp", headers=LEGACY, json=rpc("resources/list"))
        templates = await client.post("/mcp", headers=LEGACY, json=rpc("resources/templates/list"))

    for response in (listed, pinged, discovered, notified, prompts, resources, templates):
        assert_oauth_challenge(response)


@pytest.mark.asyncio
async def test_invalid_discovery_params_get_a_protocol_error_without_data(tmp_path) -> None:
    """A well-formed envelope reaches the SDK, which validates the params itself."""
    settings = settings_for(tmp_path)
    app = create_app(settings)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=str(settings.public_base_url)
        ) as client,
    ):
        missing = await client.post(
            "/mcp", headers=modern("tools/list"), json=rpc("tools/list", params={"_meta": {}})
        )
        bad_cursor = await client.post(
            "/mcp", headers=LEGACY, json=rpc("tools/list", params={"cursor": 5})
        )

    for response in (missing, bad_cursor):
        body = response.json()
        assert "result" not in body
        assert body["error"]["code"] == -32602
