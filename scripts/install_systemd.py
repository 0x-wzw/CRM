#!/usr/bin/env python3
"""Render CIRM systemd user units into ~/.config/systemd/user (Linux).

Linux parity with scripts/install_launchd.py: one command renders the MCP
HTTP service plus the hourly promote/freshness timers. Secrets stay in the
repo .env, which the units load via EnvironmentFile= — nothing is embedded.

    python scripts/install_systemd.py --host <private-ip>
    python scripts/install_systemd.py --host <private-ip> --load
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from crm_mcp.systemd import UNITS, render_units  # noqa: E402


def _python() -> str:
    venv = ROOT / ".venv" / "bin" / "python"
    if venv.exists():
        return str(venv)
    return sys.executable


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Install CIRM systemd user units")
    parser.add_argument("--host", default=os.environ.get("CRM_MCP_HOST", ""),
                        help="Private (tailnet/VPN) IP for the HTTP listener, or 127.0.0.1")
    parser.add_argument("--dest", default="",
                        help="Directory to write units (default: ~/.config/systemd/user)")
    parser.add_argument("--home", default=str(Path.home()))
    parser.add_argument("--load", action="store_true",
                        help="daemon-reload and enable --now the service and timers")
    args = parser.parse_args(argv)

    if args.load and sys.platform != "linux":
        print("--load requires Linux (systemctl). On macOS use scripts/install_launchd.py.",
              file=sys.stderr)
        return 2

    dest = Path(args.dest) if args.dest else Path(args.home) / ".config" / "systemd" / "user"
    rendered = render_units(python=_python(), repo_root=str(ROOT), host=args.host.strip())
    dest.mkdir(parents=True, exist_ok=True)
    for unit, text in rendered.items():
        target = dest / unit
        target.write_text(text, encoding="utf-8")
        print(f"wrote {target}")

    print("Secrets stay in .env (CRM_DB_URL, CRM_MCP_TOKEN, NOTION_API_TOKEN).")
    if args.load:
        import subprocess
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
        for unit in ("cirm-mcp-http.service", "cirm-promote.timer", "cirm-freshness.timer"):
            subprocess.run(["systemctl", "--user", "enable", "--now", unit], check=True)
        print("Enabled cirm-mcp-http.service, cirm-promote.timer, cirm-freshness.timer.")
        print("Headless server? Keep user units alive after logout:")
        print(f"  sudo loginctl enable-linger {os.environ.get('USER', '')}".rstrip())
    else:
        print("Load manually:")
        print("  systemctl --user daemon-reload")
        print("  systemctl --user enable --now cirm-mcp-http.service cirm-promote.timer cirm-freshness.timer")
    print("Logs: journalctl --user -u cirm-mcp-http -f")
    print(f"Units rendered: {len(rendered)}/{len(UNITS)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
