"""Bearer auth and bind policy for the streamable-HTTP MCP listener.

The listener fails closed: a non-loopback bind requires ``CRM_MCP_TOKEN``,
and ``0.0.0.0`` is refused unless the operator explicitly opts in for a
container whose published port is already pinned to a tailnet or loopback
address. The token is a shared secret, compared in constant time, and is
never logged.
"""
from __future__ import annotations

import hashlib
import hmac
import os
from dataclasses import dataclass

from starlette.types import ASGIApp, Receive, Scope, Send

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
WILDCARD_HOSTS = frozenset({"0.0.0.0", "::", "[::]", "*"})
MIN_TOKEN_LENGTH = 16


@dataclass(frozen=True)
class HttpBinding:
    host: str
    port: int
    token: str | None
    allow_unauthenticated: bool


def resolve_http_binding(
    *,
    host: str | None,
    port: int = 8765,
    token: str | None = None,
    allow_insecure_bind: bool = False,
    allow_unauthenticated_local: bool = False,
) -> HttpBinding:
    """Validate bind address and shared secret. Raises SystemExit on refusal."""
    host = (host or "").strip()
    if not host:
        raise SystemExit(
            "CRM_MCP_HOST is required. Set it to this machine's private (tailnet/VPN) IP "
            "or to 127.0.0.1. Refusing to default to 0.0.0.0."
        )
    if host in WILDCARD_HOSTS and not allow_insecure_bind:
        raise SystemExit(
            "Refusing to bind the CRM MCP listener on all interfaces "
            f"({host}). Set CRM_MCP_HOST to a tailnet or loopback address. "
            "A container may set CRM_MCP_ALLOW_INSECURE_BIND=1 only when the "
            "published host port is pinned to a tailnet or loopback IP and "
            "CRM_MCP_TOKEN is set."
        )
    secret = (token or "").strip()
    if secret and len(secret) < MIN_TOKEN_LENGTH:
        raise SystemExit(
            f"CRM_MCP_TOKEN must be at least {MIN_TOKEN_LENGTH} characters."
        )
    local = host in LOOPBACK_HOSTS
    if not secret:
        if local and allow_unauthenticated_local:
            return HttpBinding(host=host, port=port, token=None, allow_unauthenticated=True)
        raise SystemExit(
            "CRM_MCP_TOKEN is required (fail closed). Generate one with "
            "`openssl rand -hex 32` and put it in .env. Loopback-only development "
            "may set CRM_MCP_ALLOW_UNAUTHENTICATED_LOCAL=1."
        )
    return HttpBinding(host=host, port=port, token=secret, allow_unauthenticated=False)


def resolve_http_binding_from_env() -> HttpBinding:
    raw_port = (os.environ.get("CRM_MCP_PORT") or "8765").strip()
    try:
        port = int(raw_port)
    except ValueError as exc:
        raise SystemExit(f"CRM_MCP_PORT must be an integer, got {raw_port!r}") from exc
    return resolve_http_binding(
        host=os.environ.get("CRM_MCP_HOST"),
        port=port,
        token=os.environ.get("CRM_MCP_TOKEN"),
        allow_insecure_bind=os.environ.get("CRM_MCP_ALLOW_INSECURE_BIND") == "1",
        allow_unauthenticated_local=os.environ.get("CRM_MCP_ALLOW_UNAUTHENTICATED_LOCAL") == "1",
    )


def bearer_matches(header: str | None, token: str | None) -> bool:
    """Constant-time bearer check. Missing or malformed headers never match."""
    if not header or not token:
        return False
    scheme, sep, presented = header.partition(" ")
    if sep != " " or scheme.lower() != "bearer" or not presented or presented != presented.strip():
        return False
    return hmac.compare_digest(
        hashlib.sha256(presented.encode()).digest(),
        hashlib.sha256(token.encode()).digest(),
    )


class BearerAuthMiddleware:
    """Reject every HTTP request that does not present the shared secret."""

    def __init__(self, app: ASGIApp, token: str):
        if not token or len(token) < MIN_TOKEN_LENGTH:
            raise ValueError("refusing to install bearer auth without a token")
        self.app = app
        self._token = token

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        if scope["type"] != "http":
            # Fail closed: websocket or unknown scopes never bypass the bearer check.
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            return
        header = _authorization_header(scope)
        if not bearer_matches(header, self._token):
            body = b'{"error":"unauthorized"}'
            await send({
                "type": "http.response.start",
                "status": 401,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                    (b"www-authenticate", b"Bearer"),
                ],
            })
            await send({"type": "http.response.body", "body": body})
            return
        await self.app(scope, receive, send)


def _authorization_header(scope: Scope) -> str | None:
    for key, value in scope.get("headers") or []:
        if key.lower() == b"authorization":
            return value.decode("latin-1")
    return None


def _allowed_hosts(binding: HttpBinding) -> tuple[list[str], list[str]]:
    hosts = ["127.0.0.1:*", "localhost:*", "[::1]:*"]
    origins = ["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"]

    def add(host: str) -> None:
        if not host or host in WILDCARD_HOSTS or host in LOOPBACK_HOSTS:
            return
        pattern = host if host.endswith(":*") or ":" in host else f"{host}:*"
        if pattern not in hosts:
            hosts.append(pattern)
        base = pattern[:-2] if pattern.endswith(":*") else pattern
        for origin in (f"http://{base}:*", f"https://{base}:*"):
            if origin not in origins:
                origins.append(origin)

    add(binding.host)
    add((os.environ.get("CIRM_BIND_IP") or "").strip())
    for item in (os.environ.get("CRM_MCP_ALLOWED_HOSTS") or "").split(","):
        add(item.strip())
    return hosts, origins


def build_streamable_app(mcp, binding: HttpBinding):
    """Return the streamable-HTTP ASGI app, wrapped with bearer auth when required."""
    from mcp.server.transport_security import TransportSecuritySettings

    if binding.token is None and not binding.allow_unauthenticated:
        raise SystemExit("CRM_MCP_TOKEN is required")
    allowed_hosts, allowed_origins = _allowed_hosts(binding)
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=allowed_hosts,
        allowed_origins=allowed_origins,
    )
    app = mcp.streamable_http_app(host=binding.host, transport_security=security)
    if binding.token:
        app = BearerAuthMiddleware(app, binding.token)
    return app
