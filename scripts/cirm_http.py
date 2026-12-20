#!/usr/bin/env python3
"""Serve the CRM MCP over StreamableHTTP on a private interface.

The stdio server (cirm_stdio.py) serves local clients. This launcher imports
the SAME mcp object from mcp_server.py and exposes it over HTTP so a remote
client on a private network (for example a tailnet or VPN) can connect.

Security:
- CRM_MCP_HOST is required. The default is never 0.0.0.0.
- CRM_MCP_TOKEN is required except for an explicit loopback opt-in
  (CRM_MCP_ALLOW_UNAUTHENTICATED_LOCAL=1).
- A container may listen on 0.0.0.0 only with CRM_MCP_ALLOW_INSECURE_BIND=1
  and a token. The published host port must stay on a private or loopback IP.
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")

from crm_mcp.compat import ensure_utf8_stdio  # noqa: E402
from crm_mcp.http_auth import (  # noqa: E402
    build_streamable_app,
    resolve_http_binding_from_env,
)
from crm_mcp.mcp_server import mcp  # noqa: E402


def main() -> None:
    import uvicorn

    ensure_utf8_stdio()
    binding = resolve_http_binding_from_env()
    app = build_streamable_app(mcp, binding)
    auth = "bearer" if binding.token else "disabled (loopback opt-in)"
    print(
        f"CRM MCP (StreamableHTTP) listening on http://{binding.host}:{binding.port}/mcp "
        f"(auth={auth})",
        flush=True,
    )
    uvicorn.run(app, host=binding.host, port=binding.port, log_level="info")


if __name__ == "__main__":
    main()
