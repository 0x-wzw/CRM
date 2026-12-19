# Remote access

Run CIRM and Postgres on one host. Remote MCP clients reach the server over
**streamable HTTP on a private interface**: a Tailscale or WireGuard address,
a VPN, or loopback behind a tunnel. No public port and no SSH are needed. Data
stays on the server; clients only call tools.

## Server

```bash
# .env
CRM_MCP_HOST=<private-ip>          # required; never 0.0.0.0 outside a container
CRM_MCP_PORT=8765
CRM_MCP_TOKEN=<openssl rand -hex 32>

uv run python scripts/cirm_http.py
```

`scripts/cirm_http.py` serves the same 15 tools as the stdio launcher and loads
`.env`, so secrets never enter a client's config. To keep it running on macOS,
render the launchd agent (see the README); on Linux, use a systemd unit.

Check it from the server:

```bash
curl -s -X POST "http://${CRM_MCP_HOST}:8765/mcp" \
  -H "Authorization: Bearer ${CRM_MCP_TOKEN}" \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"probe","version":"1"}}}'
# expect HTTP 200, an mcp-session-id header and serverInfo name "crm"
# the same call without Authorization must return HTTP 401
```

## Client

On the client machine:

```bash
export CRM_MCP_URL=http://<private-ip>:8765/mcp
export CRM_MCP_TOKEN=<shared secret from the server .env>
bash scripts/remote/crm_test.sh            # reachability, 401 check, handshake, tool list
python3 scripts/remote/crm_client.py list-tools
```

Any MCP client that supports streamable HTTP with custom headers works. Add
the bearer header; the URL alone is rejected:

```json
{
  "mcpServers": {
    "crm": {
      "type": "streamable-http",
      "url": "http://PRIVATE_IP:8765/mcp",
      "headers": {"Authorization": "Bearer ${CRM_MCP_TOKEN}"}
    }
  }
}
```

SSE is not supported. Do not start `mcp.run(transport="sse")` by hand: that
path is not wrapped with the bearer check.

## Troubleshooting

- **HTTP `000`:** the network path is blocked. Use curl, not ping (many private
  networks drop ICMP). On Tailscale, allow the client to reach the port:

  ```json
  {"action": "accept", "src": ["<client-node>"], "dst": ["<server-node>:8765"]}
  ```

- **HTTP `401`:** the token is missing or wrong.
- **Server exits at start:** `CRM_MCP_HOST` or `CRM_MCP_TOKEN` is unset, or the
  host is `0.0.0.0` without the container opt-in. This is intended.

## Notes

- **Ingest stays on the server.** Remote clients read and submit writes; they
  do not feed the ledger.
- **Writes still need human approval** in Notion. The Notion token lives only
  in the server's `.env`; a remote client cannot bypass the gate.
- **Defense in depth.** Network ACLs are a second layer, not a substitute for
  the bearer token.
