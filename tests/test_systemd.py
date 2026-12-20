"""Guards for the Linux systemd parity layer (deploy/systemd + installer)."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load_systemd():
    sys_path = str(ROOT / "src")
    import sys
    if sys_path not in sys.path:
        sys.path.insert(0, sys_path)
    import crm_mcp.systemd as systemd
    return systemd


def _load_installer():
    spec = importlib.util.spec_from_file_location("install_systemd_probe", ROOT / "scripts" / "install_systemd.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_renders_all_five_units():
    systemd = _load_systemd()
    rendered = systemd.render_units(python="/opt/py", repo_root="/srv/cirm", host="127.0.0.1")
    assert set(rendered) == {
        "cirm-mcp-http.service", "cirm-promote.service", "cirm-promote.timer",
        "cirm-freshness.service", "cirm-freshness.timer",
    }
    for name, text in rendered.items():
        assert "__" not in text, f"unresolved placeholder in {name}"


def test_no_secrets_in_units():
    systemd = _load_systemd()
    rendered = systemd.render_units(python="/opt/py", repo_root="/srv/cirm", host="127.0.0.1")
    for name, text in rendered.items():
        # Units may reference the .env file but never embed a credential.
        assert "CRM_MCP_TOKEN=" not in text, name
        assert "CRM_DB_URL=postgresql" not in text, name
        if name.endswith(".service"):
            assert "EnvironmentFile=/srv/cirm/.env" in text, name


def test_http_unit_policy():
    systemd = _load_systemd()
    rendered = systemd.render_units(python="/opt/py", repo_root="/srv/cirm", host="127.0.0.1")
    unit = rendered["cirm-mcp-http.service"]
    assert "Environment=CRM_MCP_HOST=127.0.0.1" in unit
    assert "Restart=on-failure" in unit
    assert "scripts/cirm_http.py" in unit
    assert "PYTHONPATH=/srv/cirm/src" in unit


def test_timers_are_hourly_and_persistent():
    systemd = _load_systemd()
    rendered = systemd.render_units(python="/opt/py", repo_root="/srv/cirm", host="127.0.0.1")
    for timer in ("cirm-promote.timer", "cirm-freshness.timer"):
        text = rendered[timer]
        assert "OnCalendar=hourly" in text
        assert "Persistent=true" in text
        assert f"Unit={timer[:-6]}.service" in text


def test_freshness_service_keeps_exit_1_as_alarm():
    systemd = _load_systemd()
    rendered = systemd.render_units(python="/opt/py", repo_root="/srv/cirm", host="127.0.0.1")
    unit = rendered["cirm-freshness.service"]
    active_lines = [l for l in unit.splitlines() if l.strip() and not l.strip().startswith("#")]
    assert not any("SuccessExitStatus" in l for l in active_lines), unit
    assert "scripts/run_freshness.py" in unit


@pytest.mark.parametrize("bad_host", ["0.0.0.0", "::", "*", ""])
def test_renderer_refuses_wildcard_or_empty_host(bad_host):
    systemd = _load_systemd()
    with pytest.raises(SystemExit):
        systemd.render_units(python="/opt/py", repo_root="/srv/cirm", host=bad_host)


def test_installer_renders_into_tmp_dest(tmp_path, capsys):
    installer = _load_installer()
    rc = installer.main(argv=[
        "--host", "127.0.0.1",
        "--dest", str(tmp_path),
        "--home", str(tmp_path / "home"),
    ])
    assert rc == 0
    out = capsys.readouterr().out
    for unit in ("cirm-mcp-http.service", "cirm-promote.timer", "cirm-freshness.timer"):
        assert (tmp_path / unit).exists(), unit
        assert unit in out
    # render-only mode must not touch systemctl
    assert "daemon-reload" in out  # printed as the manual hint


def test_installer_load_requires_linux(tmp_path):
    installer = _load_installer()
    import sys
    if sys.platform == "linux":
        pytest.skip("only meaningful off Linux")
    rc = installer.main(argv=["--host", "127.0.0.1", "--dest", str(tmp_path), "--load"])
    assert rc == 2
