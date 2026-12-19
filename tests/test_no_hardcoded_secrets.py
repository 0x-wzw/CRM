"""Tracked files must not ship database passwords or deployment-identifying data."""
from __future__ import annotations

import codecs
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKIP_DIRS = {".git", ".venv", "__pycache__", ".pytest_cache"}
# Built at runtime so this file does not itself contain the retired secrets.
RETIRED = (
    "crm_local" + "_dev",
    "cirm_dev" + "_only",
    "ci-test" + "-only",
)
DSN_RE = re.compile("postgresql" + r"://[^:\s]+:([^@\s]+)@")


def _password_ok(password: str) -> bool:
    if password in {"REPLACE_ME"}:
        return True
    if "$" in password:
        return True
    return False


def test_no_retired_or_literal_database_passwords():
    offenders: list[str] = []
    for path in ROOT.rglob("*"):
        if not path.is_file():
            continue
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        if path.suffix.lower() in {".png", ".pyc", ".woff", ".zip"}:
            continue
        try:
            text = path.read_text(errors="ignore")
        except OSError:
            continue
        for needle in RETIRED:
            if needle in text:
                offenders.append(f"{path.relative_to(ROOT)} contains a retired DB password")
        if path.suffix.lower() in {".png", ".pyc"}:
            continue
        for match in DSN_RE.finditer(text):
            if not _password_ok(match.group(1)):
                offenders.append(
                    f"{path.relative_to(ROOT)} has a postgresql URL with a literal password"
                )
    assert offenders == []


# Deployment identifiers that must never be published. Patterns, not literals,
# so this file does not itself carry the data it guards against.
TAILNET_IP_RE = re.compile(r"\b100\.(6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])\.\d{1,3}\.\d{1,3}\b")
HOME_PATH_RE = re.compile(r"/Users/(?!example\b)[A-Za-z][\w.-]*")
NOTION_ID_RE = re.compile(r"\b[0-9a-f]{12}[ -]?[0-9a-f]{4}[ -]?[0-9a-f]{4}[ -]?[0-9a-f]{12}\b")
TS_NET_RE = re.compile(r"[a-z0-9-]+\.ts\.net\b|(?<=[@/])[a-z0-9-]+\.local\b(?!\.)")
# RFC 6598 test addresses used by the http-auth tests.
ALLOWED_TAILNET = {"100.64.0.2"}
TEXT_SUFFIXES = {".py", ".md", ".sh", ".yml", ".yaml", ".json", ".toml", ".sql",
                 ".template", ".example", ".txt", ""}


def _tracked_text_files():
    for path in ROOT.rglob("*"):
        if not path.is_file() or any(part in SKIP_DIRS for part in path.parts):
            continue
        if path.name == "uv.lock" or path.suffix.lower() not in TEXT_SUFFIXES:
            continue
        yield path, path.read_text(errors="ignore")


def test_no_deployment_identifiers():
    offenders: list[str] = []
    for path, text in _tracked_text_files():
        rel = path.relative_to(ROOT)
        for m in TAILNET_IP_RE.finditer(text):
            if m.group(0) not in ALLOWED_TAILNET:
                offenders.append(f"{rel}: tailnet IP {m.group(0)}")
        for m in HOME_PATH_RE.finditer(text):
            offenders.append(f"{rel}: home path {m.group(0)}")
        for m in NOTION_ID_RE.finditer(text):
            offenders.append(f"{rel}: Notion-style object id")
        for m in TS_NET_RE.finditer(text):
            offenders.append(f"{rel}: private hostname {m.group(0)}")
    assert offenders == []


# Names of one private installation (agents, nodes, orgs, people) that a public
# checkout must not carry. Stored rot13-encoded so this file does not contain
# the words it bans; decode with codecs.decode(x, "rot13") when updating.
_BANNED_ROT13 = (
    "urezrf", "tebx", "zhv", "nvfrq", "znpobbx", "ohvyq-ntrag", "puvrs-bs-fgnss",
    "perj-oevqtr", "ibvqgrgure", "qrnypehfure", "inhygxrrcre", "mruna", "grbu",
    "0k-jmj", "genafsbezngvba-nepuvgrpg",
)
BANNED_TERM_RE = re.compile(
    r"(?<![\w-])(" + "|".join(re.escape(codecs.decode(t, "rot13")) for t in _BANNED_ROT13) + r")(?![\w-])",
    re.IGNORECASE,
)


def test_no_deployment_specific_names():
    offenders = [
        f"{path.relative_to(ROOT)}: {m.group(0)!r}"
        for path, text in _tracked_text_files()
        for m in BANNED_TERM_RE.finditer(text)
    ]
    assert offenders == []
