"""Render systemd *user* units for CIRM: Linux parity with the launchd agents.

The HTTP service sets CRM_MCP_HOST to a private (tailnet/VPN) or loopback IP;
the promote and freshness services run as oneshot units behind hourly timers
with Persistent=true (catch-up after downtime). Secrets stay in the repo
``.env`` — every unit loads it with ``EnvironmentFile=`` and none embeds a
credential. The freshness unit exits 1 when the canary is stale; that failed
oneshot IS the alarm, so it is deliberately not suppressed.

    python scripts/install_systemd.py --host <private-ip>
    python scripts/install_systemd.py --host 127.0.0.1 --dest /tmp/units
"""
from __future__ import annotations

from pathlib import Path

TEMPLATE_DIR = Path(__file__).resolve().parents[2] / "deploy" / "systemd"
UNITS = (
    "cirm-mcp-http.service",
    "cirm-promote.service",
    "cirm-promote.timer",
    "cirm-freshness.service",
    "cirm-freshness.timer",
)
PLACEHOLDERS = ("__PYTHON__", "__REPO_ROOT__", "__HOST__")
WILDCARD_HOSTS = frozenset({"0.0.0.0", "::", "[::]", "*"})


def render_units(
    *,
    python: str,
    repo_root: str,
    host: str,
    template_dir: Path | None = None,
) -> dict[str, str]:
    """Return ``{unit filename: unit text}`` for the five CIRM user units.

    Raises SystemExit without a private/loopback host, mirroring the HTTP
    bind policy in ``crm_mcp.http_auth``: the server would refuse to start
    anyway, so refusing at render time is clearer.
    """
    host = (host or "").strip()
    if not host or host in WILDCARD_HOSTS:
        raise SystemExit(
            "A private (tailnet/VPN) or loopback IP is required to render the "
            "HTTP unit. Pass --host or set CRM_MCP_HOST. Refusing 0.0.0.0."
        )
    root = template_dir or TEMPLATE_DIR
    subs = {
        "__PYTHON__": python,
        "__REPO_ROOT__": repo_root,
        "__HOST__": host,
    }
    rendered: dict[str, str] = {}
    for unit in UNITS:
        path = root / f"{unit}.template"
        text = path.read_text(encoding="utf-8")
        for key, value in subs.items():
            text = text.replace(key, value)
        if "__" in text:
            raise SystemExit(f"unresolved placeholder in {path.name}")
        rendered[unit] = text
    return rendered
