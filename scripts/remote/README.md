# Remote client bundle

Tools for calling a CIRM MCP server from another machine on a private network
(Tailscale, WireGuard, a VPN, or loopback). The server keeps all data; clients
only call tools, and every call needs the bearer token.

```bash
export CRM_MCP_URL=http://<private-ip>:8765/mcp
export CRM_MCP_TOKEN=<shared secret from the server .env>
```

| File | Purpose |
|---|---|
| `crm_test.sh` | Pure-curl check: reachability, unauthenticated call is refused (401), authenticated handshake, tool list. |
| `crm_client.py` | Stdlib-only Python MCP client. Refuses to send a token-less request to a non-loopback URL. |
| `mcp-config.json` | Config block for any MCP client that supports streamable HTTP with headers. |

```bash
bash crm_test.sh
python3 crm_client.py list-tools
python3 crm_client.py call search_contacts '{"query":"a"}'
python3 crm_client.py call get_briefing '{"person_id":"<uuid>"}'
```

If HTTP returns `000`, the network path is blocked. On Tailscale, allow the
client to reach the server's port in your ACL, for example:

```json
{"action": "accept", "src": ["<client-node>"], "dst": ["<server-node>:8765"]}
```

## Tool surface (15)

Read: `search_contacts`, `get_briefing`, `thread_history`,
`open_commitments`, `person_by_handle`, `graph_neighborhood`.

Approval-gated writes: `log_interaction`, `resolve_commitment`,
`merge_persons`, `correct_memory`, `enrich_contacts`, `export_to_vault`,
`register_entity`, `assert_edge`, `finalize_approval`.

A remote client cannot bypass approval: writes wait for a human decision in
the Notion approvals database.
