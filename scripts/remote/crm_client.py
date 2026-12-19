#!/usr/bin/env python3
"""Minimal StreamableHTTP MCP client for a remote CIRM server.

Usage (from any client machine on the private network):
  export CRM_MCP_URL=http://<private-ip>:8765/mcp
  export CRM_MCP_TOKEN=<shared secret from the server .env>
  python3 crm_client.py list-tools
  python3 crm_client.py call search_contacts '{"query":"a"}'
  python3 crm_client.py call open_commitments '{}'
  python3 crm_client.py call get_briefing '{"person_id":"<uuid>"}'

No third-party deps required beyond stdlib (uses urllib).
Non-local endpoints fail closed when CRM_MCP_TOKEN is unset.
"""
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

_LOOPBACK = {"127.0.0.1", "localhost", "::1"}


def crm_url() -> str:
    url = (os.environ.get("CRM_MCP_URL") or "").strip()
    if not url:
        raise SystemExit(
            "CRM_MCP_URL is required (example: http://<private-ip>:8765/mcp)"
        )
    return url


def _token_required(url: str) -> bool:
    host = (urllib.parse.urlparse(url).hostname or "").strip("[]")
    return host not in _LOOPBACK


def auth_headers(url: str | None = None) -> dict[str, str]:
    url = url or crm_url()
    token = (os.environ.get("CRM_MCP_TOKEN") or "").strip()
    if _token_required(url) and not token:
        raise SystemExit(
            "CRM_MCP_TOKEN is required for a non-local CRM_MCP_URL. "
            "Copy the shared secret from the server .env. Do not send it in the URL."
        )
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _post(payload, session_id=None):
    url = crm_url()
    headers = auth_headers(url)
    if session_id:
        headers["mcp-session-id"] = session_id
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(), headers=headers, method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            sid = resp.headers.get("mcp-session-id")
            body = resp.read().decode()
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            raise SystemExit("CRM MCP rejected the bearer token (HTTP 401)") from exc
        raise
    for line in body.splitlines():
        line = line.strip()
        if line.startswith("data: "):
            return json.loads(line[6:]), sid
    return (json.loads(body) if body.strip() else {}), sid


def initialize():
    result, sid = _post({
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "cirm-remote", "version": "1.0"},
        },
    })
    if not sid:
        raise SystemExit("ERROR: no mcp-session-id returned; check endpoint, token, and ACL")
    _post({"jsonrpc": "2.0", "method": "notifications/initialized"}, sid)
    return sid


def list_tools():
    sid = initialize()
    result, _ = _post(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}, sid
    )
    tools = result.get("result", {}).get("tools", [])
    print(f"{len(tools)} tools:")
    for tool in tools:
        print(f"  - {tool['name']}: {tool.get('description', '').splitlines()[0]}")
    return tools


def call_tool(name, args):
    sid = initialize()
    result, _ = _post(
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
         "params": {"name": name, "arguments": args}}, sid
    )
    if "error" in result:
        print(json.dumps(result["error"], indent=2))
        return
    content = result.get("result", {}).get("content", [])
    for item in content:
        if item.get("type") == "text":
            try:
                print(json.dumps(json.loads(item["text"]), indent=2, ensure_ascii=False))
            except (ValueError, TypeError):
                print(item["text"])


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)
    cmd = sys.argv[1]
    if cmd == "list-tools":
        list_tools()
    elif cmd == "call":
        if len(sys.argv) < 4:
            print("usage: crm_client.py call <name> '<json-args>'")
            sys.exit(1)
        call_tool(sys.argv[2], json.loads(sys.argv[3]))
    else:
        print(f"unknown command: {cmd}")
        sys.exit(1)
