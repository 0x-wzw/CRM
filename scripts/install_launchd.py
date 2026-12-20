#!/usr/bin/env python3
"""Render CIRM launchd agents into ~/Library/LaunchAgents.

Does not embed CRM_MCP_TOKEN or CRM_DB_URL. Those stay in the repo .env, which
the launch scripts load. Does not bootstrap launchctl unless --load is passed
(bootstrap must be run from a normal Terminal, not a supervised agent).

    python scripts/install_launchd.py --host <private-ip>
    python scripts/install_launchd.py --host <private-ip> --label-prefix com.example.cirm
    python scripts/install_launchd.py --host 127.0.0.1 --dest /tmp/agents --load
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from crm_mcp.launchd import DEFAULT_PREFIX, render_templates  # noqa: E402


def _python() -> str:
    venv = ROOT / ".venv" / "bin" / "python"
    if venv.exists():
        return str(venv)
    return sys.executable


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Install CIRM launchd agents")
    parser.add_argument("--host", default=os.environ.get("CRM_MCP_HOST", ""),
                        help="Private (tailnet/VPN) IP for the HTTP listener, or 127.0.0.1")
    parser.add_argument("--label-prefix", default=os.environ.get("CIRM_LAUNCHD_PREFIX", DEFAULT_PREFIX),
                        help=f"reverse-DNS prefix for agent labels (default {DEFAULT_PREFIX})")
    parser.add_argument("--dest", default="", help="Directory to write plists (default: ~/Library/LaunchAgents)")
    parser.add_argument("--home", default=str(Path.home()))
    parser.add_argument("--load", action="store_true", help="bootstrap the agents with launchctl")
    args = parser.parse_args(argv)

    home = args.home
    dest = Path(args.dest) if args.dest else Path(home) / "Library" / "LaunchAgents"
    log_dir = str(Path(home) / "Library" / "Logs" / "cirm")
    rendered = render_templates(
        python=_python(),
        repo_root=str(ROOT),
        home=home,
        tailnet_ip=args.host.strip(),
        log_dir=log_dir,
        label_prefix=args.label_prefix,
    )
    dest.mkdir(parents=True, exist_ok=True)
    Path(log_dir).mkdir(parents=True, exist_ok=True)
    for name, text in rendered.items():
        target = dest / name
        target.write_text(text, encoding="utf-8")
        print(f"wrote {target}")
    print("Secrets stay in .env (CRM_DB_URL, CRM_MCP_TOKEN, NOTION_API_TOKEN).")
    if args.load and sys.platform != "darwin":
        print("--load requires macOS (launchctl). On Linux use "
              "scripts/install_systemd.py, or run cron/timers manually.", file=sys.stderr)
        return 2
    if sys.platform == "darwin":
        print("Load from a normal Terminal:")
        uid = os.getuid()
        for name in rendered:
            label = name.replace(".plist", "")
            print(f"  launchctl bootstrap gui/{uid} {dest / name}")
            print(f"  launchctl kickstart -k gui/{uid}/{label}")
    else:
        print("This host is not macOS; plists were rendered for inspection only "
              "(see scripts/install_systemd.py for Linux scheduling).")
    if args.load:
        import subprocess
        uid = os.getuid()
        for name in rendered:
            target = dest / name
            label = name.replace(".plist", "")
            subprocess.run(["launchctl", "bootout", f"gui/{uid}/{label}"], check=False)
            subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(target)], check=True)
            subprocess.run(["launchctl", "kickstart", "-k", f"gui/{uid}/{label}"], check=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
