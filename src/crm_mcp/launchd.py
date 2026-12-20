"""Render launchd plists from templates. Secrets stay in the repo .env.

The HTTP plist sets CRM_MCP_HOST to a private (tailnet/VPN) or loopback IP.
Labels are ``<prefix>.<suffix>``; the prefix is a reverse-DNS name you own
(``--label-prefix`` / ``CIRM_LAUNCHD_PREFIX``, default ``io.cirm``). CRM_MCP_TOKEN and
CRM_DB_URL are loaded by the launch scripts from ``.env`` and are never
written into the plist.
"""
from __future__ import annotations

import re
import xml.sax.saxutils
from pathlib import Path

TEMPLATE_DIR = Path(__file__).resolve().parents[2] / "deploy" / "launchd"
DEFAULT_PREFIX = "io.cirm"
AGENTS = ("crm-mcp-http", "crm-promote", "crm-freshness")
PLACEHOLDERS = ("__LABEL_PREFIX__", "__PYTHON__", "__REPO_ROOT__", "__HOME__",
                "__TAILNET_IP__", "__LOG_DIR__")
_PREFIX_RE = re.compile(r"^[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$")


def labels(prefix: str = DEFAULT_PREFIX) -> tuple[str, ...]:
    if not _PREFIX_RE.match(prefix):
        raise SystemExit(f"launchd label prefix must be reverse-DNS (e.g. io.cirm): {prefix!r}")
    return tuple(f"{prefix}.{agent}" for agent in AGENTS)


def _xml(value: str) -> str:
    return xml.sax.saxutils.escape(value, {'"': "&quot;"})


def render_templates(
    *,
    python: str,
    repo_root: str,
    home: str,
    tailnet_ip: str,
    log_dir: str | None = None,
    template_dir: Path | None = None,
    label_prefix: str = DEFAULT_PREFIX,
) -> dict[str, str]:
    """Return ``{filename: plist xml}`` for the three CIRM launch agents."""
    if not tailnet_ip or tailnet_ip in {"0.0.0.0", "::"}:
        raise SystemExit(
            "A private (tailnet/VPN) or loopback IP is required to render the HTTP launch agent. "
            "Pass --host or set CRM_MCP_HOST. Refusing 0.0.0.0."
        )
    names = labels(label_prefix)
    root = template_dir or TEMPLATE_DIR
    subs = {
        "__LABEL_PREFIX__": label_prefix,
        "__PYTHON__": python,
        "__REPO_ROOT__": repo_root,
        "__HOME__": home,
        "__TAILNET_IP__": tailnet_ip,
        "__LOG_DIR__": log_dir or str(Path(home) / "Library" / "Logs" / "cirm"),
    }
    rendered: dict[str, str] = {}
    for agent, label in zip(AGENTS, names):
        path = root / f"{agent}.plist.template"
        text = path.read_text(encoding="utf-8")
        for key, value in subs.items():
            text = text.replace(key, _xml(value))
        if "__" in text:
            raise SystemExit(f"unresolved placeholder in {path.name}")
        rendered[f"{label}.plist"] = text
    return rendered
