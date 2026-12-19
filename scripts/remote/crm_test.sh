#!/usr/bin/env bash
# Pure-curl connectivity + authenticated MCP handshake test (no Python deps).
# Run on the client machine:
#   export CRM_MCP_URL=http://<private-ip>:8765/mcp
#   export CRM_MCP_TOKEN=<shared secret from the server .env>
#   bash crm_test.sh
set -euo pipefail

: "${CRM_MCP_URL:?Set CRM_MCP_URL to the private MCP endpoint}"
: "${CRM_MCP_TOKEN:?Set CRM_MCP_TOKEN to the shared bearer secret}"

echo "=== CRM MCP connectivity test ==="
echo "Target: $CRM_MCP_URL"
echo

AUTH=(-H "Authorization: Bearer ${CRM_MCP_TOKEN}")

echo "[1] TCP/HTTP reachability"
CODE=$(curl -s --max-time 10 -o /dev/null -w '%{http_code}' "$CRM_MCP_URL" || true)
echo "  HTTP $CODE"
[ "$CODE" = "000" ] && { echo "  FAIL — network ACL or firewall likely blocks the MCP port"; exit 1; }

echo "[2] Unauthenticated handshake must fail closed"
UNAUTH=$(curl -s --max-time 15 -o /dev/null -w '%{http_code}' -X POST "$CRM_MCP_URL" \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"cirm-remote-test","version":"1.0"}}}' \
  || true)
echo "  HTTP $UNAUTH"
[ "$UNAUTH" = "401" ] || { echo "  FAIL — expected 401 without a bearer token"; exit 1; }

echo "[3] MCP initialize handshake"
HEADERS=$(mktemp)
BODY=$(curl -s --max-time 15 -X POST "$CRM_MCP_URL" \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  "${AUTH[@]}" \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"cirm-remote-test","version":"1.0"}}}' \
  -D "$HEADERS")
SID=$(grep -i 'mcp-session-id' "$HEADERS" | tr -d '\r' | awk '{print $2}')
echo "  session-id: ${SID:-<none>}"
echo "$BODY" | grep -o 'serverInfo[^}]*' | head -1
[ -z "$SID" ] && { echo "  FAIL — no session id"; rm -f "$HEADERS"; exit 1; }

echo "[4] tools/list"
curl -s --max-time 15 -X POST "$CRM_MCP_URL" \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  "${AUTH[@]}" \
  -H "mcp-session-id: $SID" \
  -d '{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}' \
  | grep -o '"name":"[^"]*"' | sed 's/"name":"/  - /;s/"$//'

rm -f "$HEADERS"
echo
echo "=== PASS ==="
