"""Cross-platform regression guards: UTF-8 I/O, UTC timestamps, path handling.

These keep CIRM correct off the CI host: Windows locale encodings
(cp1252/cp936), non-UTC server clocks and '~' in configured paths.
"""
from __future__ import annotations

import importlib
import importlib.util
import subprocess
import sys
import types
from datetime import timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"


# --- UTF-8: every tracked data file must survive a strict UTF-8 decode -------
# (All default-encoding readers were fixed to encoding="utf-8"; this catches a
#  future non-UTF-8 bytes slip before it mojibakes on cp1252/cp936 hosts.)

def test_tracked_data_files_decode_as_strict_utf8():
    candidates = sorted((ROOT / "migrations").glob("*.sql"))
    candidates += [ROOT / "tests" / "fixtures" / "eval_threads.json"]
    candidates += [SRC / "crm_mcp" / "eval_snapshots.json"]
    candidates += sorted((ROOT / "deploy" / "launchd").glob("*.template"))
    candidates += sorted((ROOT / "deploy" / "systemd").glob("*.template"))
    assert len(candidates) >= 15
    for path in candidates:
        try:
            path.read_bytes().decode("utf-8", errors="strict")
        except UnicodeDecodeError as exc:
            pytest.fail(f"{path} is not valid UTF-8: {exc}")


def test_migration_reader_uses_explicit_utf8():
    source = (ROOT / "scripts" / "migrate.py").read_text(encoding="utf-8")
    assert 'read_text(encoding="utf-8")' in source


def test_eval_loader_uses_explicit_utf8():
    source = (SRC / "crm_mcp" / "eval_harness.py").read_text(encoding="utf-8")
    assert source.count('read_text(encoding="utf-8")') >= 2


# --- UTC timestamps ----------------------------------------------------------

def test_promote_uses_tz_aware_utc_now():
    promote = importlib.import_module("crm_mcp.promote")
    now = promote._utcnow()
    assert now.tzinfo is not None
    assert now.utcoffset() == timedelta(0)


def test_ingest_writes_utc_timestamps():
    ingest = importlib.import_module("crm_mcp.ingest")
    captured: dict = {}

    class _Conn:
        async def execute(self, sql, *args):
            captured["sql"] = sql
            captured["args"] = args

    class _Event:
        platform = "telegram"
        metadata = {"chat_id": 42}
        id = "m1"
        text = "hello"
        timestamp = 1_700_000_000.0  # epoch seconds
        is_outbound = False
        sender = None

    meta = ingest.ChannelMeta(channel="telegram", thread_id="42")
    import asyncio
    inserted = asyncio.run(
        ingest.write_raw_message(_Event(), meta, "telegram:m1", _Conn())
    )
    assert inserted is True
    ts = captured["args"][6]  # ($1..$8): index 6 is the ts column value
    assert ts.tzinfo is not None, "ledger timestamps must be tz-aware UTC"
    assert ts.utcoffset() == timedelta(0)


# --- Vault root path handling ------------------------------------------------

def test_vault_root_expands_tilde():
    """CIRM_VAULT_ROOT=~/... is the documented form; it must resolve to home."""
    code = (
        "import os, sys; os.environ['CIRM_VAULT_ROOT'] = '~/cirm-tilde-probe'; "
        f"sys.path.insert(0, {str(SRC)!r}); "
        "from crm_mcp.vault_export import VAULT_ROOT; print(VAULT_ROOT)"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    printed = Path(out.stdout.strip().strip('"'))
    assert printed == Path.home() / "cirm-tilde-probe"


# --- stdio encoding ----------------------------------------------------------

def test_ensure_utf8_stdio_tolerant_of_non_reconfigurable_streams():
    from crm_mcp.compat import ensure_utf8_stdio

    # Should not raise on real streams (pytest capture or console).
    ensure_utf8_stdio()
    # And no-op on objects without reconfigure().
    fake_stdout, fake_stderr = object(), types.SimpleNamespace()
    original = (sys.stdout, sys.stderr)
    sys.stdout, sys.stderr = fake_stdout, fake_stderr
    try:
        ensure_utf8_stdio()
    finally:
        sys.stdout, sys.stderr = original


# --- worker signal handling ---------------------------------------------------

def _load_worker():
    spec = importlib.util.spec_from_file_location("cirm_worker_probe", ROOT / "scripts" / "cirm_worker.py")
    assert spec and spec.loader
    worker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(worker)
    return worker


def test_worker_signal_fallback_on_loops_without_add_signal_handler():
    """Windows Proactor loop raises NotImplementedError -> legacy fallback."""
    worker = _load_worker()

    class _NoSignalLoop:
        def add_signal_handler(self, sig, cb):
            raise NotImplementedError("not implemented on this platform")

    stop = worker.asyncio.Event()
    assert worker._install_signal_handlers(_NoSignalLoop(), stop) is False


def test_worker_signal_registration_on_supported_loops():
    worker = _load_worker()

    registered = []

    class _SignalLoop:
        def add_signal_handler(self, sig, cb):
            registered.append((sig, cb))

    stop = worker.asyncio.Event()
    assert worker._install_signal_handlers(_SignalLoop(), stop) is True
    assert [sig for sig, _cb in registered] == [worker.signal.SIGTERM, worker.signal.SIGINT]
