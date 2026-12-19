"""Tests for the event-tap ingest module."""
import datetime
import pytest

from crm_mcp.ingest import (
    ChannelMeta,
    extract_meta,
    message_key,
    write_raw_message,
)


class FakeEvent:
    def __init__(self, **kw):
        for k, v in kw.items():
            setattr(self, k, v)


@pytest.mark.asyncio
async def test_extract_meta_whatsapp(db):
    ev = FakeEvent(
        platform="whatsapp",
        metadata={"chat_jid": "12345@c.us", "quoted_msg_id": "q1"},
        id="wamid_1",
    )
    m = extract_meta(ev)
    assert m.channel == "whatsapp"
    assert m.thread_id == "12345@c.us"
    assert m.reply_to == "q1"


@pytest.mark.asyncio
async def test_extract_meta_telegram(db):
    ev = FakeEvent(
        platform="telegram",
        metadata={"chat_id": -100123, "reply_to_message_id": 42},
        id="tg_1",
    )
    m = extract_meta(ev)
    assert m.channel == "telegram"
    assert m.thread_id == "-100123"
    assert m.reply_to == "42"


@pytest.mark.asyncio
async def test_extract_meta_feishu(db):
    ev = FakeEvent(
        platform="feishu",
        metadata={"chat_id": "oc_123", "root_id": "r1"},
        id="fs_1",
    )
    m = extract_meta(ev)
    assert m.channel == "feishu"
    assert m.thread_id == "oc_123"
    assert m.reply_to == "r1"


@pytest.mark.asyncio
async def test_message_key_stable(db):
    ev = FakeEvent(platform="whatsapp", metadata={"chat_jid": "123@c.us"}, id="same_id")
    m = extract_meta(ev)
    k1 = message_key(ev, m)
    k2 = message_key(ev, m)
    assert k1 == k2 == "whatsapp:same_id"


@pytest.mark.asyncio
async def test_write_raw_message_idempotent(db):
    ev = FakeEvent(
        platform="whatsapp",
        metadata={"chat_jid": "123@c.us"},
        id="dedupe_1",
        text="hello",
        is_outbound=False,
        timestamp=datetime.datetime.now().timestamp(),
        sender=FakeEvent(handle="123@c.us"),
    )
    m = extract_meta(ev)
    key = message_key(ev, m)

    # First insert
    ok1 = await write_raw_message(ev, m, key, db)
    assert ok1 is True

    # Duplicate message_key → idempotent
    ok2 = await write_raw_message(ev, m, key, db)
    assert ok2 is False

    # But a different key inserts
    ev2 = FakeEvent(
        platform="whatsapp",
        metadata={"chat_jid": "123@c.us"},
        id="dedupe_2",
        text="world",
        is_outbound=False,
        timestamp=datetime.datetime.now().timestamp(),
    )
    m2 = extract_meta(ev2)
    key2 = message_key(ev2, m2)
    ok3 = await write_raw_message(ev2, m2, key2, db)
    assert ok3 is True

    # Verify row count
    cnt = await db.fetchval("SELECT count(*) FROM raw_messages WHERE channel='whatsapp'")
    assert cnt == 2


@pytest.mark.asyncio
async def test_direction_in_out(db):
    ev_in = FakeEvent(
        platform="whatsapp", metadata={"chat_jid": "x@c.us"}, id="in1",
        text="incoming", is_outbound=False, timestamp=datetime.datetime.now().timestamp(),
    )
    ev_out = FakeEvent(
        platform="whatsapp", metadata={"chat_jid": "x@c.us"}, id="out1",
        text="outgoing", is_outbound=True, timestamp=datetime.datetime.now().timestamp(),
    )
    m1 = extract_meta(ev_in)
    m2 = extract_meta(ev_out)
    await write_raw_message(ev_in, m1, message_key(ev_in, m1), db)
    await write_raw_message(ev_out, m2, message_key(ev_out, m2), db)

    rows = await db.fetch(
        "SELECT direction FROM raw_messages WHERE channel='whatsapp' ORDER BY id"
    )
    assert [r["direction"] for r in rows] == ["in", "out"]