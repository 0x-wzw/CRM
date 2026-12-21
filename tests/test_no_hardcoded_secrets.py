"""Tracked files must not ship database passwords or deployment-identifying data."""
from __future__ import annotations

import codecs
import hashlib
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKIP_DIRS = {".git", ".venv", "__pycache__", ".pytest_cache"}
# Retired database passwords are remembered only as one-way SHA-256 digests:
# only the digests are stored here, never the plaintext values. Each entry is
# (role label, password length, sha256 hex digest). The scanner hashes every
# same-length substring of every whitespace-delimited token in a tracked file,
# so a retired password that reappears as a contiguous literal anywhere in a
# tracked file fails the suite, without this file being able to reconstruct it.
RETIRED_SHA256 = (
    ("crm_app", 13, "f113862a6a3443f9cca130f77e9e997cc5215a713a0f63af860d77e4386ba5a0"),
    ("cirm_dev", 13, "73ee0e857c300d4f607d44fc054e0aef879c777ee2349b782cc1d1beed4707f1"),
    ("CI-only", 12, "c5a5fc5f3ec2c639d6c947ae4994c86624a6b9bc1513f704c50ae2acd9b445c9"),
)
DSN_RE = re.compile("postgresql" + r"://[^:\s]+:([^@\s]+)@")


def _password_ok(password: str) -> bool:
    if password in {"REPLACE_ME"}:
        return True
    if "$" in password:
        return True
    return False


def _tracked_files() -> list[Path]:
    """Files tracked by git (git ls-files), excluding cache/local directories."""
    try:
        out = subprocess.run(
            ["git", "-C", str(ROOT), "ls-files", "-z"],
            check=True,
            capture_output=True,
        ).stdout.decode("utf-8", "surrogateescape")
        candidates = [ROOT / name for name in out.split("\0") if name]
    except (OSError, subprocess.CalledProcessError):
        # Source snapshot without .git: fall back to walking the tree.
        candidates = [p for p in ROOT.rglob("*") if p.is_file()]
    return [
        path
        for path in candidates
        if path.is_file()
        and not any(part in SKIP_DIRS for part in path.relative_to(ROOT).parts)
    ]


def _retired_password_label(text: str) -> str | None:
    """Return the label of a retired DB password found contiguously in text."""
    digests = {
        bytes.fromhex(digest): label for label, _length, digest in RETIRED_SHA256
    }
    lengths = sorted({length for _label, length, _digest in RETIRED_SHA256})
    for token in re.finditer(r"\S+", text):
        data = token.group(0).encode("utf-8", "ignore")
        for length in lengths:
            for start in range(len(data) - length + 1):
                window = data[start:start + length]
                label = digests.get(hashlib.sha256(window).digest())
                if label is not None:
                    return label
    return None


def test_no_retired_or_literal_database_passwords():
    offenders: list[str] = []
    for path in _tracked_files():
        if path.suffix.lower() in {".png", ".pyc", ".woff", ".zip"}:
            continue
        try:
            text = path.read_text(errors="ignore")
        except OSError:
            continue
        label = _retired_password_label(text)
        if label is not None:
            offenders.append(
                f"{path.relative_to(ROOT)} contains a retired DB password ({label})"
            )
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


# The private deployment overlay lives under deploy/ + the rot13-encoded machine
# name; that name is itself one of the deployment-specific terms banned below,
# so keep it encoded here too.
_PRIVATE_OVERLAY = ("deploy", codecs.decode("znpobbx", "rot13"))


def _tracked_text_files():
    for path in _tracked_files():
        rel = path.relative_to(ROOT)
        # The private deployment overlay intentionally carries real host paths
        # and machine names and is never synced to the public repo, so the
        # deployment-neutrality checks apply to public-release files only.
        if rel.parts[:2] == _PRIVATE_OVERLAY:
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
