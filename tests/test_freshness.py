"""Tests for the freshness SLO monitor and its ingest wiring."""
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

from crm_mcp import freshness as fr
from crm_mcp.ingest import ChannelMeta, write_raw_message


NOW = datetime(2026, 11, 17, 12, 0, tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_touch_canary_creates_and_updates_row(db):
    t1 = await fr.touch_canary(db, "k1", now=NOW)
    row = await db.fetchrow("SELECT * FROM sync_state WHERE channel = $1", fr.CANARY_CHANNEL)
    assert row["canary_at"] == t1
    assert row["last_seen_key"] == "k1"
    t2 = await fr.touch_canary(db, "k2", now=NOW + timedelta(minutes=5))
    row = await db.fetchrow("SELECT * FROM sync_state WHERE channel = $1", fr.CANARY_CHANNEL)
    assert row["canary_at"] == t2
    assert row["last_seen_key"] == "k2"


@pytest.mark.asyncio
async def test_check_freshness_fresh(db):
    await fr.touch_canary(db, "k", now=NOW)
    result = await fr.check_freshness(db, now=NOW + timedelta(minutes=30))
    assert result["fresh"] is True
    assert result["age_seconds"] == 1800.0
    assert result["alarm"] is None


@pytest.mark.asyncio
async def test_check_freshness_stale_emits_alarm(db, monkeypatch):
    monkeypatch.delenv("CIRM_ALARM_RECIPIENTS", raising=False)
    await fr.touch_canary(db, "k", now=NOW)
    result = await fr.check_freshness(db, now=NOW + timedelta(hours=2))
    assert result["fresh"] is False
    assert result["age_seconds"] >= 7200
    alarm = result["alarm"]
    assert alarm["type"] == "missing_ingest_alarm"
    assert alarm["recipients"] == ["ops-agent"]
    assert alarm["direct_to_human"] is False
    assert alarm["brief_annotation"] == "unverified"
    assert alarm["slo_seconds"] == 3600


@pytest.mark.asyncio
async def test_check_freshness_no_canary_is_stale(db):
    result = await fr.check_freshness(db, now=NOW)
    assert result["fresh"] is False
    assert result["canary_at"] is None
    assert result["alarm"]["type"] == "missing_ingest_alarm"


@pytest.mark.asyncio
async def test_touch_ingest_writes_channel_and_canary(db):
    await fr.touch_ingest(db, "whatsapp", "wa:1", now=NOW)
    channel = await db.fetchrow("SELECT * FROM sync_state WHERE channel = 'whatsapp'")
    canary = await db.fetchrow("SELECT * FROM sync_state WHERE channel = $1", fr.CANARY_CHANNEL)
    assert channel["last_seen_key"] == "wa:1"
    assert canary["canary_at"] == NOW
    assert canary["last_seen_key"] == "whatsapp:wa:1"


@pytest.mark.asyncio
async def test_ingest_advances_canary_on_new_row(db):
    """write_raw_message + touch_ingest (as process_event does) advances canary."""
    event = MagicMock()
    event.platform = "whatsapp"
    event.metadata = {"chat_jid": "chat@redacted"}
    event.id = "wa-1"
    event.is_outbound = False
    event.sender = "redacted_alice"
    event.text = "hello"
    event.timestamp = NOW
    meta = ChannelMeta(channel="whatsapp", thread_id="chat@redacted")
    inserted = await write_raw_message(event, meta, "whatsapp:wa-1", db)
    assert inserted is True
    await fr.touch_ingest(db, meta.channel, "whatsapp:wa-1", now=NOW)
    result = await fr.check_freshness(db, now=NOW + timedelta(minutes=5))
    assert result["fresh"] is True


@pytest.mark.asyncio
async def test_old_canary_flips_to_stale(db):
    await fr.touch_canary(db, "k", now=NOW - timedelta(hours=3))
    result = await fr.check_freshness(db, now=NOW)
    assert result["fresh"] is False
    assert result["alarm"]["severity"] == "critical"


def test_alarm_recipients_from_env(monkeypatch):
    monkeypatch.setenv("CIRM_ALARM_RECIPIENTS", " ops , on-call ,, ")
    assert fr.alarm_recipients() == ["ops", "on-call"]
    monkeypatch.setenv("CIRM_ALARM_RECIPIENTS", " , ")
    assert fr.alarm_recipients() == ["ops-agent"]
