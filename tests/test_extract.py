"""Tests for extraction pipeline."""
import datetime
from unittest.mock import AsyncMock, patch
import pytest

from crm_mcp.extract import (
    group_into_episodes,
    extract_commitments,
    extract_memories,
)


@pytest.mark.asyncio
async def test_extract_commitments_promise_vs_chatter(db):
    """Promise = commitment; chatter = not."""
    msgs = [
        {
            "channel": "whatsapp",
            "thread_id": "t1",
            "sender_handle": "alice@c.us",
            "content": "I'll send the proposal by Friday",
            "ts": datetime.datetime.now(datetime.timezone.utc),
            "message_key": "k1",
        },
        {
            "channel": "whatsapp",
            "thread_id": "t1",
            "sender_handle": "bob@c.us",
            "content": "We should explore a partnership sometime",
            "ts": datetime.datetime.now(datetime.timezone.utc),
            "message_key": "k2",
        },
    ]
    # Mock the LLM call
    with patch("crm_mcp.extract.structured_extraction", new_callable=AsyncMock) as mock:
        mock.return_value = {
            "commitments": [
                {
                    "owner_handle": "alice@c.us",
                    "what": "Send the proposal by Friday",
                    "direction": "they_owe",
                    "due_date": "2026-11-22",
                    "confidence": 0.9,
                    "source_message_keys": ["k1"],
                }
            ]
        }
        commitments = await extract_commitments(msgs)
        assert len(commitments) == 1
        assert "proposal" in commitments[0].what.lower()
        assert commitments[0].direction == "they_owe"


@pytest.mark.asyncio
async def test_extract_memories_epistemic(db):
    msgs = [
        {
            "channel": "whatsapp",
            "thread_id": "t1",
            "sender_handle": "alice@c.us",
            "content": "I work at Acme Corp as VP Engineering",
            "ts": datetime.datetime.now(datetime.timezone.utc),
            "message_key": "k1",
        },
    ]
    with patch("crm_mcp.extract.structured_extraction", new_callable=AsyncMock) as mock:
        mock.return_value = {
            "memories": [
                {
                    "person_handle": "alice@c.us",
                    "content": "Works at Acme Corp as VP Engineering",
                    "kind": "relational",
                    "epistemic": "stated",
                    "retention_class": "persistent",
                    "confidence": 0.95,
                    "source_message_keys": ["k1"],
                }
            ]
        }
        memories = await extract_memories(msgs)
        assert len(memories) == 1
        m = memories[0]
        assert m.epistemic in ["verified", "stated", "inferred", "temporary"]
        assert m.kind in ["relational", "contextual", "decision"]
        assert m.retention_class in ["casual", "persistent", "until_resolved"]


@pytest.mark.asyncio
async def test_group_into_episodes(db):
    base = datetime.datetime.now(datetime.timezone.utc)
    msgs = [
        {
            "channel": "whatsapp",
            "thread_id": "t1",
            "sender_handle": "alice@c.us",
            "content": "Hi, about the project",
            "ts": base,
            "message_key": "k1",
        },
        {
            "channel": "whatsapp",
            "thread_id": "t1",
            "sender_handle": "me",
            "content": "Sure, what's up?",
            "ts": base + datetime.timedelta(minutes=5),
            "message_key": "k2",
        },
    ]
    with patch("crm_mcp.extract.structured_extraction", new_callable=AsyncMock) as mock:
        mock.return_value = {
            "topic": "Project discussion",
            "summary": "Alice initiated project discussion",
            "key_points": ["Project kickoff"],
            "participant_handles": ["alice@c.us", "me"],
            "started_at": base.isoformat(),
            "ended_at": (base + datetime.timedelta(minutes=5)).isoformat(),
        }
        episodes = await group_into_episodes(msgs)
        assert len(episodes) == 1
        ep = episodes[0]
        assert ep.topic == "Project discussion"
        assert ep.summary
        assert isinstance(ep.key_points, list)
        assert ep.started_at <= ep.ended_at