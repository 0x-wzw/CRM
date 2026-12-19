"""Guards for the standalone container stack and its scheduler worker."""
from __future__ import annotations

import asyncio
import importlib.util
import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = (ROOT / "docker-compose.standalone.yml").read_text()
INITDB = ROOT / "docker" / "initdb" / "10-cirm-roles.sh"


def _load_worker():
    spec = importlib.util.spec_from_file_location("cirm_worker", ROOT / "scripts" / "cirm_worker.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# --- compose ---------------------------------------------------------------

def test_published_ports_default_to_loopback():
    ports = re.findall(r'^\s*-\s*"([^"]*:\d+)"\s*$', COMPOSE, re.M)
    assert ports, "expected published ports"
    for port in ports:
        assert port.startswith("${CIRM_"), port
        assert ":-127.0.0.1}" in port, port
    assert "0.0.0.0:" not in COMPOSE


@pytest.mark.parametrize("var", [
    "CIRM_DB_SUPERUSER_PASSWORD", "CIRM_MIGRATOR_PASSWORD", "CIRM_APP_PASSWORD", "CRM_MCP_TOKEN",
])
def test_secrets_are_required_without_defaults(var):
    uses = re.findall(r"\$\{" + var + r"([^}]*)\}", COMPOSE)
    assert uses, var
    assert any(u.startswith(":?") for u in uses), f"{var} must be required with :?"
    assert not any(u.startswith(":-") or u.startswith("-") for u in uses), f"{var} has a default"


def test_runtime_services_use_crm_app_and_migrate_uses_owner():
    blocks = dict(re.findall(r"^  (\w+):\n((?:    .*\n|\n)+)", COMPOSE, re.M))
    assert "crm_migrator:" in blocks["migrate"]
    for svc in ("mcp", "worker"):
        assert "crm_app:" in blocks[svc], svc
        assert "crm_migrator" not in blocks[svc], svc
        assert "service_completed_successfully" in blocks[svc], svc


def test_initdb_script_is_executable_and_restricts_public():
    assert INITDB.stat().st_mode & 0o111
    body = INITDB.read_text()
    assert "REVOKE CREATE ON SCHEMA public FROM PUBLIC" in body
    assert "REVOKE ALL ON DATABASE" in body


# --- worker ----------------------------------------------------------------

def test_worker_once_reports_failure(monkeypatch, capsys):
    worker = _load_worker()

    async def boom():
        raise RuntimeError("db down")

    async def stale():
        return {"fresh": False, "alarm": {"subject": "x"}}

    monkeypatch.setattr(worker, "run_promotion_cycle", boom)
    monkeypatch.setattr(worker, "check_freshness_dsn", stale)
    assert asyncio.run(worker.run(60, once=True)) == 1
    events = [json.loads(line)["event"] for line in capsys.readouterr().out.splitlines()]
    assert events == ["promotion_failed", "missing_ingest_alarm"]


def test_worker_once_succeeds(monkeypatch, capsys):
    worker = _load_worker()

    async def cycle():
        return {"promoted": 0}

    async def fresh():
        return {"fresh": True, "age_seconds": 5}

    monkeypatch.setattr(worker, "run_promotion_cycle", cycle)
    monkeypatch.setattr(worker, "check_freshness_dsn", fresh)
    assert asyncio.run(worker.run(60, once=True)) == 0
    events = [json.loads(line)["event"] for line in capsys.readouterr().out.splitlines()]
    assert events == ["promotion_cycle", "freshness_ok"]


def test_worker_once_fails_on_stale_canary(monkeypatch, capsys):
    worker = _load_worker()

    async def cycle():
        return {"promoted": 0}

    async def stale():
        return {"fresh": False, "alarm": {"subject": "x"}}

    monkeypatch.setattr(worker, "run_promotion_cycle", cycle)
    monkeypatch.setattr(worker, "check_freshness_dsn", stale)
    assert asyncio.run(worker.run(60, once=True)) == 1
    events = [json.loads(line)["event"] for line in capsys.readouterr().out.splitlines()]
    assert events == ["promotion_cycle", "missing_ingest_alarm"]


def test_worker_loop_tick_tolerates_stale_canary(monkeypatch, capsys):
    worker = _load_worker()

    async def cycle():
        return {"promoted": 0}

    async def stale():
        return {"fresh": False, "alarm": {"subject": "x"}}

    monkeypatch.setattr(worker, "run_promotion_cycle", cycle)
    monkeypatch.setattr(worker, "check_freshness_dsn", stale)
    assert asyncio.run(worker.tick()) is True


def test_worker_rejects_short_interval():
    worker = _load_worker()
    with pytest.raises(SystemExit):
        worker.main(["--interval", "5"])
