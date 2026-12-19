"""PII boundary for Notion approval cards.

Cards may carry identifiers, hashes, counts and redacted structural summaries.
They must not carry names, emails, phones, handles or raw message text.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from crm_mcp.vault_export import EMAIL_RE, PHONE_RE

# Keys that would only exist to smuggle a raw value onto a card.
FORBIDDEN_CARD_KEYS = frozenset({
    "content",
    "correction",
    "resolution_note",
    "display_name",
    "what",
    "handle",
    "email",
    "phone",
    "phones",
    "emails",
    "org",
    "notes",
    "raw",
    "message",
    "summary",
    "title",
})

_HASH_RE = re.compile(r"\b[0-9a-fA-F]{64}\b")
_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_DATE_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
# Vault note names embed an 8-char short id derived from the person UUID; it is
# all digits for ~2% of UUIDs and would otherwise read as a phone number.
_NOTE_SHORT_ID_RE = re.compile(r"CIRM-Person-[0-9A-Za-z]{8}\b")


def sha256_text(text: str) -> str:
    return hashlib.sha256((text or "").encode()).hexdigest()


def canonical_json(obj: Any) -> str:
    """Stable JSON. Non-JSON values are stringified, then round-tripped."""
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)
    return json.dumps(json.loads(raw), sort_keys=True, separators=(",", ":"))


def canonical_hash(obj: Any) -> str:
    return hashlib.sha256(canonical_json(obj).encode()).hexdigest()


def _scrub_structural(text: str) -> str:
    text = _HASH_RE.sub("", text)
    text = _UUID_RE.sub("", text)
    text = _NOTE_SHORT_ID_RE.sub("CIRM-Person-", text)
    text = _DATE_RE.sub("", text)
    return text


def _walk_forbidden(obj: Any, path: str = "") -> None:
    if isinstance(obj, dict):
        for key, value in obj.items():
            if key in FORBIDDEN_CARD_KEYS:
                raise ValueError(f"approval card field {path}{key} is not allowed")
            _walk_forbidden(value, f"{path}{key}.")
    elif isinstance(obj, list):
        for index, value in enumerate(obj):
            _walk_forbidden(value, f"{path}[{index}].")


def assert_card_has_no_pii(
    payload: dict[str, Any],
    prompt: str,
    before: dict[str, Any] | None,
    *,
    identity: list[str] | None = None,
    texts: list[str] | None = None,
) -> None:
    """Fail closed before a card is created if PII would leave CIRM.

    ``identity`` values (names, orgs, handles) are matched on word boundaries
    from 3 characters. ``texts`` (message bodies, corrections, commitment
    text) are matched as substrings when they are long enough to be specific.
    Email and phone patterns are always rejected.
    """
    _walk_forbidden(payload)
    _walk_forbidden(before)
    blob = "\n".join([
        canonical_json(payload),
        prompt or "",
        canonical_json(before) if before is not None else "",
    ])
    scrubbed = _scrub_structural(blob)
    if EMAIL_RE.search(scrubbed) or PHONE_RE.search(scrubbed):
        raise ValueError("approval card contains an email or phone pattern")

    for secret in identity or []:
        token = (secret or "").strip()
        if len(token) < 3:
            continue
        if re.search(r"(?<!\w)" + re.escape(token) + r"(?!\w)", blob, flags=re.IGNORECASE):
            raise ValueError("approval card still contains an identity token")

    for secret in texts or []:
        token = (secret or "").strip()
        if len(token) >= 12 or (" " in token and len(token) >= 4):
            if token.lower() in blob.lower():
                raise ValueError("approval card still contains raw message text")
        if EMAIL_RE.search(token) and token.lower() in blob.lower():
            raise ValueError("approval card still contains raw message text")
