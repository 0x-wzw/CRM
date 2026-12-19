"""Notion REST client for CRM approval cards.

The CRM MCP server is a standalone process; it cannot invoke the separate
``@notionhq/notion-mcp-server`` MCP server directly. Instead it speaks the same
Notion REST API that MCP server wraps, using NOTION_API_TOKEN from this
project's .env (the same integration token that MCP server uses).

Token loading is lazy (pitfall: module-level os.environ.get breaks test
collection and fails before mocks are installed).
"""
from __future__ import annotations

import json
import os
from typing import Any, Optional

import httpx

NOTION_API_BASE = "https://api.notion.com/v1"
NOTION_VERSION = "2022-06-28"


TOOL_OPTIONS = {
    "log_interaction",
    "resolve_commitment",
    "merge_persons",
    "correct_memory",
    "enrich_contacts",
    "export_to_vault",
    "register_entity",
    "assert_edge",
}


def _get_token() -> str:
    token = (
        os.environ.get("NOTION_API_TOKEN")
        or os.environ.get("NOTION_API_KEY")
        or os.environ.get("NOTION_TOKEN")
    )
    if not token:
        raise RuntimeError(
            "NOTION_API_TOKEN (or NOTION_API_KEY) is required for CRM write approvals"
        )
    return token


def _db_id() -> str:
    """The approvals database is deployment-specific; there is no default."""
    db_id = (os.environ.get("NOTION_APPROVALS_DB_ID") or "").strip()
    if not db_id:
        raise RuntimeError(
            "NOTION_APPROVALS_DB_ID is required for CRM write approvals "
            "(the 'CRM Write Approvals' database ID from your Notion workspace)"
        )
    return db_id.replace("-", "")


class NotionError(RuntimeError):
    """Raised on a non-2xx Notion API response."""


class NotionClient:
    """Minimal async Notion client for approval-card CRUD."""

    def __init__(self, token: Optional[str] = None, db_id: Optional[str] = None,
                 client: Optional[httpx.AsyncClient] = None):
        self._token = token
        self._db_id = db_id
        self._client = client

    @property
    def db_id(self) -> str:
        return (self._db_id or _db_id()).replace("-", "")

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._token or _get_token()}",
            "Notion-Version": NOTION_VERSION,
            "Content-Type": "application/json",
        }

    async def _request(self, method: str, path: str, **kwargs) -> dict[str, Any]:
        client = self._client
        owns = client is None
        if owns:
            client = httpx.AsyncClient(timeout=20.0)
        try:
            resp = await client.request(
                method, f"{NOTION_API_BASE}{path}", headers=self._headers(), **kwargs
            )
        finally:
            if owns:
                await client.aclose()
        if resp.status_code >= 300:
            raise NotionError(f"Notion {method} {path}: {resp.status_code} {resp.text[:400]}")
        return resp.json()

    async def create_approval_card(
        self,
        *,
        tool: str,
        agent: str,
        request_id: str,
        payload: dict[str, Any],
        prompt: str,
        before_state: Optional[dict[str, Any]] = None,
        payload_hash: Optional[str] = None,
        precondition_hash: Optional[str] = None,
    ) -> dict[str, str]:
        """Create a pending approval page. Returns page_id + url.

        ``payload`` must already be the redacted card view. Integrity hashes are
        written at the start of the Payload property so they survive the 2000
        character cap and can be checked against the local ledger.
        """
        if tool not in TOOL_OPTIONS:
            raise ValueError(f"unknown approval tool {tool!r}")
        if not payload_hash or not precondition_hash:
            raise ValueError("approval card requires payload_hash and precondition_hash")
        header = f"payload_hash={payload_hash}\nprecondition_hash={precondition_hash}\n"
        body = json.dumps(payload, default=str, sort_keys=True)
        payload_text = (header + body)[:2000]
        props: dict[str, Any] = {
            "Agent": {"title": [{"text": {"content": agent[:2000]}}]},
            "Tool": {"select": {"name": tool}},
            "Status": {"select": {"name": "pending"}},
            "Payload": {"rich_text": [{"text": {"content": payload_text}}]},
            "Request ID": {"rich_text": [{"text": {"content": request_id[:2000]}}]},
            "Prompt": {"rich_text": [{"text": {"content": prompt[:2000]}}]},
        }
        from datetime import datetime, timezone
        props["Created At"] = {"date": {"start": datetime.now(timezone.utc).isoformat()}}
        if before_state is not None:
            props["Prompt"]["rich_text"].append(
                {"text": {"content": "\nBEFORE: " + json.dumps(before_state, default=str, sort_keys=True)[:1900]}}
            )

        page = await self._request(
            "POST", "/pages",
            json={"parent": {"database_id": self.db_id}, "properties": props},
        )
        return {"page_id": page["id"], "url": page.get("url", "")}

    async def get_page(self, page_id: str) -> dict[str, Any]:
        return await self._request("GET", f"/pages/{page_id}")

    @staticmethod
    def _select_name(page: dict[str, Any], prop: str) -> Optional[str]:
        val = page.get("properties", {}).get(prop, {}).get("select")
        return val.get("name") if val else None

    @staticmethod
    def _rich_text(page: dict[str, Any], prop: str) -> str:
        items = page.get("properties", {}).get(prop, {}).get("rich_text", [])
        return "".join(i.get("plain_text", "") for i in items)

    async def bot_user_id(self) -> str:
        """Integration user id. Cached per client; the token cannot impersonate it away."""
        cached = getattr(self, "_bot_user_id", None)
        if cached:
            return cached
        me = await self._request("GET", "/users/me")
        bot_id = me.get("id") or ""
        self._bot_user_id = bot_id
        return bot_id

    @staticmethod
    def _hashes_from_payload_text(text: str) -> tuple[str, str]:
        payload_hash = ""
        precondition_hash = ""
        for line in (text or "").splitlines()[:4]:
            if line.startswith("payload_hash="):
                payload_hash = line.split("=", 1)[1].strip()
            elif line.startswith("precondition_hash="):
                precondition_hash = line.split("=", 1)[1].strip()
        return payload_hash, precondition_hash

    @staticmethod
    def interpret_page(page: dict[str, Any], *, bot_id: str, db_id: str) -> dict[str, Any]:
        """Turn a Notion page into a decision dict the gate can assess.

        ``Approved By`` alone is not proof: the integration token can set
        people properties. A decision counts only when ``last_edited_by`` is a
        person other than this integration. The page must also be one this
        integration created in the approvals database.
        """
        status = (NotionClient._select_name(page, "Status") or "pending").lower()
        people = page.get("properties", {}).get("Approved By", {}).get("people") or []
        approved_by = people[0].get("id") if people else None
        approved_at_prop = page.get("properties", {}).get("Approved At", {}).get("date")
        approved_at = approved_at_prop.get("start") if approved_at_prop else None
        payload_hash, precondition_hash = NotionClient._hashes_from_payload_text(
            NotionClient._rich_text(page, "Payload")
        )
        last = page.get("last_edited_by") or {}
        last_id = last.get("id")
        last_type = last.get("type")
        if bot_id and last_id == bot_id:
            last_type = "bot"
        self_approved = last_type == "bot" or (bool(bot_id) and last_id == bot_id) or last_type in (None, "unknown")
        # A still-pending card is last edited by the bot that created it. That is
        # not a decision. Unknown editors fail closed only once a decision is set.
        if status == "pending" and last_type in (None, "bot", "unknown"):
            self_approved = False
        approver_is_human = last_type == "person" and not (bot_id and last_id == bot_id)
        parent = page.get("parent") or {}
        parent_db = (parent.get("database_id") or "").replace("-", "")
        created_by = (page.get("created_by") or {}).get("id")
        foreign = False
        if parent_db and db_id and parent_db != db_id.replace("-", ""):
            foreign = True
        if bot_id and created_by and created_by != bot_id:
            foreign = True
        return {
            "status": status,
            "approved_by": approved_by,
            "approved_at": approved_at,
            "request_id": NotionClient._rich_text(page, "Request ID"),
            "url": page.get("url", ""),
            "payload_hash": payload_hash,
            "precondition_hash": precondition_hash,
            "last_edited_by": last_id,
            "last_edited_by_type": last_type,
            "approver_is_human": approver_is_human,
            "self_approved": self_approved and status in ("approved", "rejected"),
            "foreign_card": foreign,
        }

    async def read_decision(self, page_id: str) -> dict[str, Any]:
        """Read the human decision from the approval page.

        Status and Approved By are not trusted on their own. The integration
        that holds NOTION_API_TOKEN can patch both. ``last_edited_by`` must be
        a person other than this integration, and that person must match
        Approved By before a write is executed.
        """
        page = await self.get_page(page_id)
        bot_id = await self.bot_user_id()
        last = page.get("last_edited_by") or {}
        last_id = last.get("id")
        if last_id and not last.get("type") and last_id != bot_id:
            try:
                user = await self._request("GET", f"/users/{last_id}")
                page = {**page, "last_edited_by": {**last, "type": user.get("type")}}
            except NotionError:
                page = {**page, "last_edited_by": {**last, "type": "unknown"}}
        return self.interpret_page(page, bot_id=bot_id, db_id=self.db_id)

    async def mark_consumed(self, page_id: str, result: str, note: str = "") -> None:
        """Append a consumption note to the card so humans see the outcome."""
        from datetime import datetime, timezone
        text = f"[{datetime.now(timezone.utc).isoformat()}] {result}"
        if note:
            text += f": {note[:1500]}"
        try:
            await self._request(
                "PATCH", f"/blocks/{page_id}/children",
                json={"children": [{"object": "block", "type": "paragraph",
                                    "paragraph": {"rich_text": [{"text": {"content": text}}]}}]},
            )
        except NotionError:
            pass  # best-effort annotation; never block the audit write
