"""HTTP listener auth and bind policy."""
from __future__ import annotations

import pytest

from crm_mcp.http_auth import (
    BearerAuthMiddleware,
    bearer_matches,
    resolve_http_binding,
)


def test_non_loopback_without_token_fails_closed():
    with pytest.raises(SystemExit, match="CRM_MCP_TOKEN"):
        resolve_http_binding(host="100.1.2.3", token=None)


def test_missing_host_does_not_default_to_wildcard():
    with pytest.raises(SystemExit, match="CRM_MCP_HOST"):
        resolve_http_binding(host=None, token="a" * 32)


def test_wildcard_bind_refused_without_explicit_opt_in():
    with pytest.raises(SystemExit, match="0.0.0.0"):
        resolve_http_binding(host="0.0.0.0", token="a" * 32)


def test_wildcard_bind_still_requires_token():
    with pytest.raises(SystemExit, match="CRM_MCP_TOKEN"):
        resolve_http_binding(host="0.0.0.0", token=None, allow_insecure_bind=True)


def test_wildcard_bind_allowed_only_with_token_and_flag():
    binding = resolve_http_binding(
        host="0.0.0.0", token="a" * 32, allow_insecure_bind=True
    )
    assert binding.host == "0.0.0.0"
    assert binding.token == "a" * 32


def test_short_token_rejected():
    with pytest.raises(SystemExit, match="16"):
        resolve_http_binding(host="127.0.0.1", token="short")


def test_loopback_unauthenticated_requires_explicit_opt_in():
    with pytest.raises(SystemExit, match="CRM_MCP_TOKEN"):
        resolve_http_binding(host="127.0.0.1", token=None)
    binding = resolve_http_binding(
        host="127.0.0.1", token=None, allow_unauthenticated_local=True
    )
    assert binding.allow_unauthenticated is True
    assert binding.token is None


def test_tailnet_bind_with_token():
    binding = resolve_http_binding(host="100.64.0.2", token="b" * 32)
    assert binding.host == "100.64.0.2"
    assert binding.allow_unauthenticated is False


def test_bearer_match_is_exact():
    token = "c" * 32
    assert bearer_matches(f"Bearer {token}", token)
    assert not bearer_matches(f"Bearer {token} ", token)
    assert not bearer_matches("bearer " + token[:-1] + "d", token)
    assert not bearer_matches(None, token)
    assert not bearer_matches(f"Basic {token}", token)


@pytest.mark.asyncio
async def test_middleware_rejects_missing_and_wrong_token():
    import httpx

    seen = {}

    async def app(scope, receive, send):
        seen["path"] = scope.get("path")
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    wrapped = BearerAuthMiddleware(app, "d" * 32)
    transport = httpx.ASGITransport(app=wrapped)
    async with httpx.AsyncClient(transport=transport, base_url="http://cirm") as client:
        missing = await client.post("/mcp", json={"jsonrpc": "2.0"})
        wrong = await client.post("/mcp", headers={"Authorization": "Bearer nope-nope-nope-nope"})
        ok = await client.post("/mcp", headers={"Authorization": "Bearer " + "d" * 32})
    assert missing.status_code == 401
    assert wrong.status_code == 401
    assert "unauthorized" in missing.text
    assert ok.status_code == 200
    assert seen["path"] == "/mcp"
    assert "d" * 32 not in missing.text


@pytest.mark.asyncio
async def test_streamable_mcp_app_rejects_unauthenticated_calls():
    """The real MCP ASGI app, not a stand-in, fails closed without a bearer token."""
    import httpx

    from crm_mcp.http_auth import build_streamable_app, resolve_http_binding
    from crm_mcp.mcp_server import mcp

    token = "e" * 32
    binding = resolve_http_binding(host="127.0.0.1", port=8765, token=token)
    app = build_streamable_app(mcp, binding)
    transport = httpx.ASGITransport(app=app)
    body = {
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "0"},
        },
    }
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765", timeout=5.0) as client:
        denied = await client.post("/mcp", json=body)
        assert denied.status_code == 401
        # A valid token passes the middleware. Without a running server lifespan the
        # session manager raises; that is past authentication, which is what we check.
        try:
            allowed = await client.post(
                "/mcp",
                json=body,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/json, text/event-stream",
                },
            )
        except RuntimeError as exc:
            assert "Task group" in str(exc)
        else:
            assert allowed.status_code != 401
