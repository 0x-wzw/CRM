"""Tests for the crm-mcp status dashboard."""
from datetime import datetime, timezone, timedelta

import pytest

from crm_mcp import cli, freshness as fr
from crm_mcp.promote import PROMOTION_MARKER_CHANNEL


@pytest.mark.asyncio
async def test_status_empty_db(db):
    status = await cli.get_status(db)
    assert status["last_ingest"] == "never"
    assert status["open_commitments"] == 0
    assert status["promotion_cycle"] is None
    assert status["freshness"]["fresh"] is False


@pytest.mark.asyncio
async def test_status_with_data(db):
    now = datetime.now(timezone.utc)
    await db.execute(
        "INSERT INTO sync_state (channel, last_ingest) VALUES ('whatsapp', $1)", now
    )
    await fr.touch_canary(db, "k", now=now)
    await db.execute(
        """INSERT INTO sync_state (channel, last_ingest, last_seen_key)
           VALUES ($1, $2, $3)""",
        PROMOTION_MARKER_CHANNEL, now, '{"episodes_created": 2, "commitments_extracted": 3}',
    )
    await db.execute(
        """INSERT INTO commitments (what, direction, status) VALUES ('do thing', 'we_owe', 'open')"""
    )
    status = await cli.get_status(db)
    assert status["open_commitments"] == 1
    assert status["freshness"]["fresh"] is True
    assert status["promotion_cycle"]["counts"]["episodes_created"] == 2
    assert status["last_ingest"] != "never"


def test_render_contains_all_sections():
    status = {
        "last_ingest": "2026-11-17T12:00:00+00:00 (5m ago)",
        "freshness": {
            "fresh": True, "age_seconds": 300.0,
            "canary_at": "2026-11-17T12:00:00+00:00", "slo_seconds": 3600,
            "alarm": None,
        },
        "promotion_cycle": {"last_cycle": "2026-11-17T11:00:00+00:00 (65m ago)", "counts": {"episodes_created": 2}},
        "open_commitments": 3,
    }
    out = cli.render(status)
    assert "CRM MCP status" in out
    assert "last ingest" in out
    assert "FRESH" in out
    assert "promotion cycle" in out
    assert "open commitments  : 3" in out
