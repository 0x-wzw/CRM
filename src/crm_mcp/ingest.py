"""Event-tap ingest: gateway message events → raw_messages (immutable ledger).

Any messaging gateway can feed CIRM: pass objects that satisfy the
``MessageEvent`` protocol below (duck-typed, nothing to subclass).

READ-ONLY POSTURE
-----------------
CIRM is a passive listener. It never sends, replies, reacts or triggers any
action on any platform: this module contains no platform clients, no network
calls and no send functions — events arrive from YOUR gateway, and the only
writes CIRM ever makes are into its own Postgres ledger. The guard test
``tests/test_readonly_platforms.py`` fails if a platform client or outbound
capability ever appears here.
"""
import asyncio, uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional, Protocol

import asyncpg

from crm_mcp.db import connect
from crm_mcp.freshness import touch_ingest

class MessageEvent(Protocol):
    """Minimal shape CIRM reads from a gateway event.

    ``platform`` is the channel name ("whatsapp", "telegram", "feishu",
    "email", ...); ``metadata`` carries channel-native ids (chat_jid, chat_id,
    message_id, ...). See ``extract_meta`` and ``write_raw_message`` for the
    keys used per channel.
    """

    platform: str
    metadata: dict[str, Any]


@dataclass
class ChannelMeta:
    channel: str           # whatsapp | telegram | weixin | slack | discord | feishu | email | ...
    thread_id: str         # conversation/room id
    reply_to: Optional[str] = None


def extract_meta(event: "MessageEvent") -> ChannelMeta:
    """
    Map gateway MessageEvent → CRM channel keys.

    Read-only mapping: this only labels where a conversation happened; it
    never addresses a platform back.

    WhatsApp: thread_id = chat JID; reply_to = quoted message id
    Telegram: thread_id = chat_id; reply_to = reply_to_message_id
    WeChat:   thread_id = chat_id / room wxid; reply_to = quoted/root msg id
    Slack:    thread_id = channel_id (+ thread_ts for threaded replies)
    Discord:  thread_id = channel_id (or parent channel for threads)
    Feishu:   thread_id = chat_id; reply_to = root_id
    Email:    thread_id = message_id + In-Reply-To chain
    Any other platform lands in the ledger with whatever thread id it carries.
    """
    ch = event.platform  # whatsapp | telegram | weixin | slack | discord | feishu | email | ...
    meta = getattr(event, "metadata", {}) or {}

    if ch == "whatsapp":
        return ChannelMeta(
            channel="whatsapp",
            thread_id=meta.get("chat_jid") or meta.get("chat_id") or "",
            reply_to=meta.get("quoted_msg_id"),
        )
    if ch == "telegram":
        return ChannelMeta(
            channel="telegram",
            thread_id=str(meta.get("chat_id") or ""),
            reply_to=str(meta.get("reply_to_message_id")) if meta.get("reply_to_message_id") else None,
        )
    if ch == "weixin":
        return ChannelMeta(
            channel="weixin",
            thread_id=str(meta.get("chat_id") or meta.get("open_chat_id")
                          or meta.get("room_wxid") or ""),
            reply_to=meta.get("quoted_msg_id") or meta.get("root_id"),
        )
    if ch == "slack":
        # A Slack thread is channel + optional thread_ts; the reply key is ts.
        thread = str(meta.get("channel_id") or meta.get("channel") or "")
        thread_ts = meta.get("thread_ts")
        if thread_ts:
            thread = f"{thread}:{thread_ts}"
        return ChannelMeta(
            channel="slack",
            thread_id=thread,
            reply_to=str(meta.get("ts")) if meta.get("ts") else None,
        )
    if ch == "discord":
        return ChannelMeta(
            channel="discord",
            thread_id=str(meta.get("parent_channel_id") or meta.get("channel_id")
                          or meta.get("channel") or ""),
            reply_to=str(meta.get("reference_message_id")) if meta.get("reference_message_id") else None,
        )
    if ch == "feishu":
        return ChannelMeta(
            channel="feishu",
            thread_id=meta.get("chat_id") or meta.get("open_chat_id") or "",
            reply_to=meta.get("root_id"),
        )
    if ch == "email":
        msg_id = meta.get("message_id") or meta.get("email_id") or str(uuid.uuid4())
        return ChannelMeta(
            channel="email",
            thread_id=meta.get("thread_id") or msg_id,
            reply_to=meta.get("in_reply_to"),
        )
    # Fallback — still lands in ledger with whatever we have
    return ChannelMeta(channel=ch, thread_id=meta.get("thread_id", ""), reply_to=None)


def message_key(event: "MessageEvent", meta: ChannelMeta) -> str:
    """Idempotency key = (platform, native_id)."""
    native = (
        getattr(event, "id", None)
        or getattr(event, "message_id", None)
        or meta.thread_id
    )
    return f"{meta.channel}:{native}"


async def write_raw_message(
    event: "MessageEvent",
    meta: ChannelMeta,
    message_key_str: str,
    conn: asyncpg.Connection,
) -> bool:
    """
    Insert into raw_messages if message_key not seen.
    Returns True if inserted, False if duplicate (idempotent).
    """
    direction = "out" if getattr(event, "is_outbound", False) else "in"
    sender = getattr(event, "sender", None)
    sender_handle = (
        sender.handle if hasattr(sender, "handle") else str(sender) if sender else None
    )
    content = getattr(event, "text", "") or ""
    ts = getattr(event, "timestamp", None)
    if isinstance(ts, (int, float)):
        # Ledger timestamps are UTC; naive fromtimestamp() would encode the
        # host's local time as if it were UTC on non-UTC machines.
        ts = datetime.fromtimestamp(ts, tz=timezone.utc)
    elif ts is None:
        ts = datetime.now(timezone.utc)

    try:
        await conn.execute(
            """
            INSERT INTO raw_messages (channel, thread_id, reply_to, direction,
                                      sender_handle, content, ts, message_key)
            VALUES ($1,$2,$3,$4,$5,$6,$7,$8)
            """,
            meta.channel, meta.thread_id, meta.reply_to, direction,
            sender_handle, content, ts, message_key_str,
        )
        return True
    except asyncpg.UniqueViolationError:
        return False


async def process_event(event: "MessageEvent") -> bool:
    """Entry point: call from gateway event handler. Opens its own DB connection."""
    meta = extract_meta(event)
    if not meta.thread_id:
        return False
    key = message_key(event, meta)
    conn = await connect()
    try:
        inserted = await write_raw_message(event, meta, key, conn)
        if inserted:
            # Freshness SLO: every successful ingest advances the canary.
            await touch_ingest(conn, meta.channel, key)
        return inserted
    finally:
        await conn.close()


# --- For background worker / batch ingestion ---
async def process_events_batch(events: list["MessageEvent"]) -> int:
    """Process multiple events on one connection. Returns inserted count."""
    conn = await connect()
    try:
        inserted = 0
        for ev in events:
            meta = extract_meta(ev)
            if not meta.thread_id:
                continue
            key = message_key(ev, meta)
            if await write_raw_message(ev, meta, key, conn):
                inserted += 1
                # Freshness SLO: each new row advances the canary.
                await touch_ingest(conn, meta.channel, key)
        return inserted
    finally:
        await conn.close()