"""launchd templates stay free of secrets and refuse a wildcard bind."""
from __future__ import annotations

import pytest

from crm_mcp.launchd import DEFAULT_PREFIX, labels, render_templates


def test_render_three_agents_without_secrets():
    rendered = render_templates(
        python="/usr/bin/python3",
        repo_root="/repo",
        home="/Users/example",
        tailnet_ip="100.1.2.3",
    )
    assert set(rendered) == {f"{label}.plist" for label in labels(DEFAULT_PREFIX)}
    http = rendered["io.cirm.crm-mcp-http.plist"]
    assert "<string>io.cirm.crm-mcp-http</string>" in http
    assert "100.1.2.3" in http
    assert "cirm_http.py" in http
    assert "KeepAlive" in http
    assert "run_promote.py" in rendered["io.cirm.crm-promote.plist"]
    assert "run_freshness.py" in rendered["io.cirm.crm-freshness.plist"]
    assert "<integer>3600</integer>" in rendered["io.cirm.crm-promote.plist"]
    blob = "\n".join(rendered.values())
    assert "CRM_MCP_TOKEN" not in blob
    assert "CRM_DB_URL" not in blob
    assert "NOTION" not in blob
    assert "__" not in blob


def test_render_refuses_wildcard_host():
    with pytest.raises(SystemExit, match="0.0.0.0"):
        render_templates(
            python="/usr/bin/python3",
            repo_root="/repo",
            home="/Users/example",
            tailnet_ip="0.0.0.0",
        )


def test_label_prefix_is_configurable():
    rendered = render_templates(python="/p", repo_root="/r", home="/h",
                                tailnet_ip="127.0.0.1", label_prefix="com.example.crm")
    assert "<string>com.example.crm.crm-promote</string>" in rendered["com.example.crm.crm-promote.plist"]


@pytest.mark.parametrize("bad", ["cirm", "io.cirm;rm", "io..cirm", ""])
def test_label_prefix_must_be_reverse_dns(bad):
    with pytest.raises(SystemExit):
        render_templates(python="/p", repo_root="/r", home="/h",
                         tailnet_ip="127.0.0.1", label_prefix=bad)
