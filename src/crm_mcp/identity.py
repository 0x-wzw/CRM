"""Cross-platform identity resolution: one person, many handles.

The same human arrives on WhatsApp as a phone JID, on Telegram as an
@handle, on email as an address, on Slack as a workspace member — CIRM's
`handles` table maps them all to one canonical `persons` row. This module
builds and reads that cross-platform ID:

* **normalisation** — emails, phone numbers and WhatsApp JIDs are reduced
  to comparable keys (digits for phones, lowercase for emails) so the same
  contact value matches across channel encodings;
* **identity evidence** — for one person: every handle by platform, plus
  cross-platform corroboration found in the conversations themselves (the
  same email/phone appearing in another platform's thread, name mentions);
* **resolution** — `resolve_identity(query)` turns a fragment (name, email,
  phone, handle) into the canonical person + full handle set + evidence,
  which is what an agent needs before any write.

Merging two person rows stays approval-gated (`merge_persons`); identity
matching here only ever proposes (via `link_candidates.merge_person`) and
resolves. Contact values are hashed in evidence — never stored raw.
"""
from __future__ import annotations

import hashlib
import re
from typing import Any, Optional

import asyncpg

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
PHONE_RE = re.compile(r"(?<!\d)(?:\+?\d[\d\s().-]{7,15}\d)(?!\d)")
JID_RE = re.compile(r"^(\d{7,15})@")


def normalize_email(value: str) -> Optional[str]:
    v = (value or "").strip().lower()
    return v if EMAIL_RE.fullmatch(v) else None


def normalize_phone(value: str) -> Optional[str]:
    digits = re.sub(r"\D", "", value or "")
    # The comparable key is the tail: country codes and formats vary, the
    # subscriber number does not. 8+ digits keeps it out of noise territory.
    return digits[-10:] if len(digits) >= 8 else None


def jid_phone(handle: str) -> Optional[str]:
    m = JID_RE.match(handle or "")
    return normalize_phone(m.group(1)) if m else None


def normalize_handle_value(channel: str, handle: str) -> dict[str, str]:
    """Comparable keys for one handle: {"email": ..., "phone": ...} (may be empty)."""
    keys: dict[str, str] = {}
    h = (handle or "").strip()
    if not h:
        return keys
    # WhatsApp JIDs are channel-scoped phone identities and must be checked
    # BEFORE the email shape: "6012...@s.whatsapp.net" is syntactically a
    # valid email but semantically a phone.
    if channel == "whatsapp":
        p = jid_phone(h) or normalize_phone(h)
        if p:
            keys["phone"] = p
        return keys
    if "@" in h and EMAIL_RE.fullmatch(h.lower()):
        keys["email"] = h.lower()
        return keys
    if channel == "email":
        e = normalize_email(h)
        if e:
            keys["email"] = e
        return keys
    p = normalize_phone(h)
    if p:
        keys["phone"] = p
    return keys


def extract_contact_values(text: str) -> dict[str, set[str]]:
    """Contact values mentioned inside a conversation message."""
    emails = {normalize_email(m) for m in EMAIL_RE.findall(text or "")}
    phones = {normalize_phone(m) for m in PHONE_RE.findall(text or "")}
    return {
        "email": {e for e in emails if e},
        "phone": {p for p in phones if p},
    }


def value_hash(value: str) -> str:
    """Stable, non-reversible key for evidence: never store raw contact values."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]


async def identity_evidence(conn: asyncpg.Connection, person_id: str) -> dict[str, Any]:
    """The cross-platform ID card for one person.

    Handles grouped by platform, name variants, conversation corroboration
    (the same email/phone appearing in threads on other platforms), and any
    open identity candidates. Evidence carries value hashes, not values.
    """
    handles = await conn.fetch(
        """SELECT channel, handle, confidence FROM handles
           WHERE person_id = $1::uuid ORDER BY channel, handle""",
        person_id,
    )
    keys: dict[str, set[str]] = {"email": set(), "phone": set()}
    by_platform: dict[str, list[str]] = {}
    for h in handles:
        by_platform.setdefault(h["channel"], []).append(h["handle"])
        for kind, key in normalize_handle_value(h["channel"], h["handle"]).items():
            keys[kind].add(key)

    # Where do those contact values show up in conversations on OTHER platforms?
    corroboration: list[dict[str, Any]] = []
    if keys["email"] or keys["phone"]:
        rows = await conn.fetch(
            """SELECT id, channel, sender_handle, content FROM raw_messages
               WHERE content ~ '@[A-Za-z0-9]' OR content ~ '\\d{8,}'
               ORDER BY ts DESC LIMIT 300"""
        )
        own_senders = {h["handle"] for h in handles}
        for r in rows:
            if r["sender_handle"] in own_senders:
                continue
            found = extract_contact_values(r["content"] or "")
            for kind, values in found.items():
                for v in values:
                    if v in keys[kind]:
                        corroboration.append({
                            "value_type": kind,
                            "value_hash": value_hash(v),
                            "channel": r["channel"],
                            "message_id": r["id"],
                        })
        # dedupe, cap
        seen: set[tuple] = set()
        deduped = []
        for c in corroboration:
            key = (c["value_type"], c["value_hash"], c["channel"])
            if key not in seen:
                seen.add(key)
                deduped.append(c)
        corroboration = deduped[:10]

    candidates = await conn.fetch(
        """SELECT id, src_id::text AS src_id, dst_id::text AS dst_id, rel,
                  score, rationale, status
           FROM link_candidates
           WHERE rel = 'merge_person' AND status = 'open'
             AND ($1::uuid IN (src_id, dst_id))""",
        person_id,
    )
    return {
        "person_id": person_id,
        "handles_by_platform": by_platform,
        "contact_keys": {k: sorted(v) for k, v in keys.items()},
        "corroboration": corroboration,
        "open_identity_candidates": [
            {"candidate_id": c["id"], "rel": c["rel"], "score": float(c["score"]),
             "rationale": c["rationale"], "status": c["status"]}
            for c in candidates
        ],
    }


async def resolve_identity(
    conn: asyncpg.Connection, query: str
) -> dict[str, Any]:
    """Resolve a name / email / phone / handle fragment to one canonical person.

    Match order: exact handle → contact-key match (email/phone normalised)
    → display-name match. The result carries the full cross-platform ID
    (handles by platform, corroboration, open merge candidates) so an agent
    can see WHO it is talking about before any write.
    """
    q = (query or "").strip()
    if not q:
        raise ValueError("query is required (name, email, phone or handle fragment)")
    person_id: Optional[str] = None
    matched_by = None

    # 1. exact handle
    row = await conn.fetchrow(
        """SELECT person_id::text AS pid FROM handles
           WHERE handle ILIKE $1 LIMIT 2""",
        q,
    )
    if row:
        person_id = row["pid"]
        matched_by = "handle"

    # 2. contact-key match (email or phone, normalised)
    if not person_id:
        qkeys = normalize_handle_value("email", q) or normalize_handle_value("whatsapp", q)
        for kind, key in qkeys.items():
            if kind == "email":
                rows = await conn.fetch(
                    """SELECT person_id::text AS pid FROM handles WHERE LOWER(handle) = $1""",
                    key,
                )
            else:
                rows = await conn.fetch(
                    """SELECT person_id::text AS pid, handle FROM handles WHERE channel = ANY($1)""",
                    ["whatsapp", "telegram", "weixin", "slack", "discord"],
                )
                rows = [
                    r for r in rows
                    if normalize_handle_value("whatsapp", r["handle"]).get("phone") == key
                    or normalize_phone(r["handle"]) == key
                ]
            pids = {r["pid"] for r in rows}
            if len(pids) == 1:
                person_id = rows[0]["pid"]
                matched_by = f"{kind}_match"
                break
            if len(pids) > 1:
                # Several persons share this contact key — almost always the
                # cross-platform duplicate case; surface the pending merge
                # candidate instead of guessing one canonical row.
                plist = sorted(pids)
                pair = plist[0], plist[1]
                cand = await conn.fetchrow(
                    """SELECT id FROM link_candidates
                       WHERE rel = 'merge_person' AND status = 'open'
                         AND ((src_id = $1::uuid AND dst_id = $2::uuid)
                           OR (src_id = $2::uuid AND dst_id = $1::uuid))
                       LIMIT 1""",
                    pair[0], pair[1],
                )
                return {
                    "query": q,
                    "resolved": False,
                    "ambiguous": True,
                    "matched_by": f"{kind}_key",
                    "person_ids": plist,
                    "pending_merge_candidate_id": cand["id"] if cand else None,
                    "hint": "same contact key on multiple person rows; "
                            "merge via the approval-gated merge_persons flow first",
                }

    # 3. display-name match (exact then prefix)
    if not person_id:
        row = await conn.fetchrow(
            """SELECT id::text AS pid FROM persons
               WHERE merged_into IS NULL AND LOWER(display_name) = LOWER($1) LIMIT 2""",
            q,
        )
        if row:
            person_id = row["pid"]
            matched_by = "display_name"
    if not person_id:
        rows = await conn.fetch(
            """SELECT id::text AS pid FROM persons
               WHERE merged_into IS NULL AND display_name ILIKE $1
               ORDER BY display_name LIMIT 5""",
            f"%{q}%",
        )
        if len(rows) == 1:
            person_id = rows[0]["pid"]
            matched_by = "display_name_prefix"

    if not person_id:
        return {"query": q, "resolved": False,
                "hint": "no unique match by handle, contact value or display name"}

    evidence = await identity_evidence(conn, person_id)
    person = await conn.fetchrow(
        "SELECT id::text AS person_id, display_name, org FROM persons WHERE id = $1::uuid",
        person_id,
    )
    return {
        "query": q,
        "resolved": True,
        "matched_by": matched_by,
        "person_id": person["person_id"],
        "display_name": person["display_name"],
        "org": person["org"],
        "handles_by_platform": evidence["handles_by_platform"],
        "corroboration": evidence["corroboration"],
        "open_identity_candidates": evidence["open_identity_candidates"],
    }


async def infer_shared_contact_identities(conn: asyncpg.Connection) -> int:
    """Propose merge candidates from contact values shared across platforms.

    Handles are UNIQUE per (channel, handle), so one raw handle string can
    never map to two persons — but the SAME human can arrive encoded
    differently on two platforms: a WhatsApp phone JID here, a phone-format
    handle there, the same email address on the email channel. When two
    distinct person rows normalise to the same contact key, that is the
    strongest automatic identity signal. Evidence stores value hashes and
    channels, never raw values.
    """
    from crm_mcp.links import _upsert_candidate

    handle_rows = await conn.fetch(
        "SELECT person_id::text AS pid, channel, handle FROM handles"
    )
    key_owner: dict[tuple[str, str], dict[str, list[str]]] = {}
    for r in handle_rows:
        for kind, key in normalize_handle_value(r["channel"], r["handle"]).items():
            key_owner.setdefault((kind, key), {}).setdefault(r["pid"], []).append(r["channel"])

    proposed = 0
    for (kind, key), owners in key_owner.items():
        pids = sorted(owners.keys())
        if len(pids) < 2:
            continue  # one owner: no identity question to answer
        for i in range(len(pids)):
            for j in range(i + 1, len(pids)):
                a, b = pids[i], pids[j]
                channels = sorted(set(owners[a]) | set(owners[b]))
                if await _upsert_candidate(
                    conn,
                    src_type="person", src_id=a,
                    dst_type="person", dst_id=b,
                    rel="merge_person", score=0.9,
                    rationale=(
                        f"same {kind} contact key on {len(channels)} platform(s) "
                        f"under different handle encodings (value {value_hash(key)})"
                    ),
                    evidence={
                        "signal": "shared_contact_value",
                        "value_type": kind,
                        "value_hash": value_hash(key),
                        "channels": channels,
                    },
                ):
                    proposed += 1
    return proposed
