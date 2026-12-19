"""Contact-source enrichment for CIRM.

Design rules:
- Google/macOS adapters run on the ingest host (ingest is host-coupled, like raw
  message ingest). No contact data is sent to an LLM or to the Notion approval card.
- Staging into contact_sources is ingest (not a relationship write).
- Linking staged contacts to CIRM persons is ALWAYS approval-gated.
- Matching is deterministic. Ambiguous matches are skipped, never guessed.
"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable, Optional

import asyncpg

_VALID_SOURCES = {"google", "macos"}


@dataclass
class ContactRecord:
    source: str
    external_id: str
    display_name: str
    org: Optional[str] = None
    title: Optional[str] = None
    emails: list[str] = field(default_factory=list)
    phones: list[str] = field(default_factory=list)

    def canonical(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "external_id": self.external_id,
            "display_name": self.display_name,
            "org": self.org or "",
            "title": self.title or "",
            "emails": sorted({normalize_email(e) for e in self.emails} - {""}),
            "phones": sorted({normalize_phone(p) for p in self.phones} - {""}),
        }

    @property
    def raw_hash(self) -> str:
        blob = json.dumps(self.canonical(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(blob.encode()).hexdigest()


# ---------------------------------------------------------------------------
# normalization / matching keys
# ---------------------------------------------------------------------------

def normalize_email(value: str) -> str:
    v = (value or "").strip().lower()
    if "@" not in v:
        return ""
    return v


def normalize_phone(value: str) -> str:
    digits = re.sub(r"\D", "", value or "")
    if len(digits) < 7:
        return ""
    return digits[-10:]


def name_org_key(name: str, org: Optional[str]) -> Optional[tuple[str, str]]:
    n = (name or "").strip().lower()
    o = (org or "").strip().lower()
    if not n or not o:  # name-only matching is too ambiguous
        return None
    return (n, o)


# ---------------------------------------------------------------------------
# adapters — subprocess calls only; no network from the DB process
# ---------------------------------------------------------------------------

def _gws_rows(payload: Any) -> list[dict]:
    """Normalize gws JSON shapes into people dicts."""
    if payload is None:
        return []
    if isinstance(payload, list):
        rows = payload
    elif isinstance(payload, dict):
        if isinstance(payload.get("results"), list):
            rows = payload["results"]
        elif isinstance(payload.get("people"), list):
            rows = payload["people"]
        else:
            rows = [payload]
    else:
        return []
    people = []
    for row in rows:
        people.append(row.get("person") if isinstance(row, dict) and "person" in row else row)
    return [p for p in people if isinstance(p, dict)]


def parse_google_payload(payload: Any) -> list[ContactRecord]:
    records: list[ContactRecord] = []
    for p in _gws_rows(payload):
        names = p.get("names") or []
        name = ""
        if names and isinstance(names[0], dict):
            name = names[0].get("displayName") or " ".join(
                x for x in (names[0].get("givenName"), names[0].get("familyName")) if x
            )
        if not name:
            continue
        rid = p.get("resourceName") or p.get("id") or ""
        emails = [e.get("value", "") for e in (p.get("emailAddresses") or []) if isinstance(e, dict)]
        phones = [e.get("value", "") or e.get("canonicalForm", "") for e in (p.get("phoneNumbers") or []) if isinstance(e, dict)]
        orgs = p.get("organizations") or []
        org = orgs[0].get("name") if orgs and isinstance(orgs[0], dict) else None
        title = None
        if orgs and isinstance(orgs[0], dict):
            title = orgs[0].get("title")
        if not title:
            occ = p.get("occupations") or []
            if occ and isinstance(occ[0], dict):
                title = occ[0].get("value")
        records.append(ContactRecord(
            source="google", external_id=rid or hashlib.sha1(name.encode()).hexdigest(),
            display_name=name, org=org, title=title, emails=emails, phones=phones,
        ))
    return records


def fetch_google(query: str = "", timeout: int = 120) -> list[ContactRecord]:
    """Call gws people searchContacts. Returns [] on auth failure with a clear error."""
    params = {"query": query, "readMask": "names,emailAddresses,phoneNumbers,organizations,occupations"}
    cmd = ["gws", "people", "searchContacts", "--params", json.dumps(params),
           "--format", "json", "--page-all"]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()[:500]
        raise RuntimeError(f"gws people searchContacts failed (rc={proc.returncode}): {err}")
    records: list[ContactRecord] = []
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            records.extend(parse_google_payload(json.loads(line)))
        except json.JSONDecodeError:
            continue
    return records


_MACOS_JXA = r'''
ObjC.import('Contacts');
const store = $.CNContactStore.alloc().init();
const keys = $.CNContactGivenNameKey + "," + $.CNContactFamilyNameKey + "," +
             $.CNContactOrganizationNameKey + "," + $.CNContactJobTitleKey + "," +
             $.CNContactEmailAddressesKey + "," + $.CNContactPhoneNumbersKey;
const req = $.CNContactFetchRequest.alloc().initWithKeysToFetch($(keys));
const err = Ref();
const out = [];
const ok = store.enumerateContactsWithFetchRequestErrorUsingBlock(req, err, function(c, stop) {
  const name = [c.givenName, c.familyName].filter(Boolean).join(" ");
  const emails = c.emailAddresses.map(function(e){ return e.value; });
  const phones = c.phoneNumbers.map(function(e){ return e.value.stringValue; });
  out.push([c.identifier, name, c.organizationName || "", c.jobTitle || "",
            emails.join("|"), phones.join("|")].join("\t"));
});
if (!ok) { throw new Error("Contacts enumeration failed: " + (err[0] ? err[0].localizedDescription : "unknown")); }
out.join("\n");
'''


def parse_macos_lines(text: str) -> list[ContactRecord]:
    records: list[ContactRecord] = []
    for line in (text or "").splitlines():
        parts = line.split("\t")
        if len(parts) < 6:
            continue
        rid, name, org, title, emails, phones = parts[:6]
        if not name.strip():
            continue
        records.append(ContactRecord(
            source="macos", external_id=rid or hashlib.sha1(name.encode()).hexdigest(),
            display_name=name, org=org or None, title=title or None,
            emails=[e for e in emails.split("|") if e], phones=[p for p in phones.split("|") if p],
        ))
    return records


def fetch_macos(timeout: int = 180) -> list[ContactRecord]:
    """Read macOS Contacts via JXA. Requires TCC Contacts permission on first run."""
    proc = subprocess.run(["osascript", "-l", "JavaScript", "-e", _MACOS_JXA],
                          capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()[:500]
        raise RuntimeError(f"macOS Contacts read failed (rc={proc.returncode}): {err}")
    return parse_macos_lines(proc.stdout)


def load_source(source: str) -> list[ContactRecord]:
    if source == "all":
        return fetch_google() + fetch_macos()
    if source == "google":
        return fetch_google()
    if source == "macos":
        return fetch_macos()
    raise ValueError(f"unknown contact source {source!r} (use google|macos|all)")


# ---------------------------------------------------------------------------
# staging (ingest, not a relationship write)
# ---------------------------------------------------------------------------

async def stage_records(conn: asyncpg.Connection, source: str,
                        records: Iterable[ContactRecord]) -> dict[str, int]:
    records = [r for r in records if r.source == source] if source != "all" else list(records)
    counts = {"inserted": 0, "updated": 0, "unchanged": 0}
    for r in records:
        data = r.canonical()
        blob = json.dumps({k: v for k, v in data.items() if k != "source"}, sort_keys=True)
        row = await conn.fetchrow(
            "SELECT id, raw_hash FROM contact_sources WHERE source=$1 AND external_id=$2",
            source, r.external_id,
        )
        if row and row["raw_hash"] == r.raw_hash:
            counts["unchanged"] += 1
            continue
        emails = sorted({normalize_email(e) for e in r.emails} - {""})
        phones = sorted({normalize_phone(p) for p in r.phones} - {""})
        if row:
            await conn.execute(
                """UPDATE contact_sources
                   SET display_name=$3, org=$4, title=$5, emails=$6, phones=$7,
                       raw_hash=$8, imported_at=now() WHERE id=$1""",
                row["id"], source, r.display_name, r.org, r.title,
                json.dumps(emails), json.dumps(phones), r.raw_hash,
            )
            counts["updated"] += 1
        else:
            await conn.execute(
                """INSERT INTO contact_sources
                   (source, external_id, display_name, org, title, emails, phones, raw_hash)
                   VALUES ($1,$2,$3,$4,$5,$6,$7,$8)""",
                source, r.external_id, r.display_name, r.org, r.title,
                json.dumps(emails), json.dumps(phones), r.raw_hash,
            )
            counts["inserted"] += 1
    return counts


# ---------------------------------------------------------------------------
# deterministic matching
# ---------------------------------------------------------------------------

async def build_plan(conn: asyncpg.Connection, source: Optional[str] = None) -> dict[str, Any]:
    where = "WHERE c.source=$1" if source else ""
    args = [source] if source else []
    contacts = await conn.fetch(
        f"""SELECT c.* FROM contact_sources c {where}
            ORDER BY c.source, c.id""", *args,
    )
    handles = await conn.fetch("SELECT person_id, channel, handle FROM handles")
    persons = await conn.fetch(
        """SELECT id, display_name, org FROM persons
           WHERE merged_into IS NULL AND display_name IS NOT NULL"""
    )
    by_email: dict[str, set[str]] = {}
    by_phone: dict[str, set[str]] = {}
    for h in handles:
        pid = str(h["person_id"])
        if h["channel"] == "email":
            key = normalize_email(h["handle"])
            if key:
                by_email.setdefault(key, set()).add(pid)
        elif h["channel"] == "phone":
            key = normalize_phone(h["handle"])
            if key:
                by_phone.setdefault(key, set()).add(pid)
    by_name_org: dict[tuple[str, str], set[str]] = {}
    for p in persons:
        key = name_org_key(p["display_name"], p["org"])
        if key:
            by_name_org.setdefault(key, set()).add(str(p["id"]))

    candidates: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for c in contacts:
        # Already linked? Do not propose again.
        existing = await conn.fetchval(
            "SELECT count(*) FROM contact_links WHERE contact_id=$1 AND status IN ('suggested','approved')",
            c["id"],
        )
        if existing:
            continue
        emails = json.loads(c["emails"] or "[]")
        phones = json.loads(c["phones"] or "[]")
        hits: dict[str, set[str]] = {}
        for e in emails:
            for pid in by_email.get(normalize_email(e), set()):
                hits.setdefault("email", set()).add(pid)
        for p in phones:
            for pid in by_phone.get(normalize_phone(p), set()):
                hits.setdefault("phone", set()).add(pid)
        key = name_org_key(c["display_name"], c["org"])
        if key:
            for pid in by_name_org.get(key, set()):
                hits.setdefault("name_org", set()).add(pid)

        chosen = None
        for method, conf in (("email", 0.95), ("phone", 0.85), ("name_org", 0.65)):
            pids = hits.get(method, set())
            if len(pids) == 1:
                chosen = {"contact_id": c["id"], "person_id": next(iter(pids)),
                          "match_method": method, "confidence": conf}
                break
        if chosen:
            candidates.append(chosen)
        else:
            skipped.append({"contact_id": c["id"],
                            "reason": "ambiguous_or_no_match",
                            "hit_counts": {k: len(v) for k, v in hits.items()}})
    return {"candidates": candidates, "skipped": skipped}


async def apply_candidates(conn: asyncpg.Connection, candidates: Iterable[dict[str, Any]],
                           request_id: str = "") -> dict[str, Any]:
    """Gated executor: apply approved links. Idempotent; never deletes."""
    counts = {"links": 0, "handles": 0, "org_updates": 0, "memories": 0, "skipped": 0}
    for cand in candidates:
        c = await conn.fetchrow("SELECT * FROM contact_sources WHERE id=$1", cand["contact_id"])
        p = await conn.fetchrow(
            "SELECT id FROM persons WHERE id=$1 AND merged_into IS NULL", cand["person_id"]
        )
        if not c or not p:
            counts["skipped"] += 1
            continue
        await conn.execute(
            """INSERT INTO contact_links
               (contact_id, person_id, match_method, confidence, status, approval_token)
               VALUES ($1,$2,$3,$4,'approved',$5)
               ON CONFLICT (contact_id, person_id) DO UPDATE
                 SET status='approved', approval_token=EXCLUDED.approval_token""",
            c["id"], p["id"], cand["match_method"], cand["confidence"], request_id or None,
        )
        counts["links"] += 1
        for email in json.loads(c["emails"] or "[]"):
            key = normalize_email(email)
            if not key:
                continue
            owner = await conn.fetchval("SELECT person_id FROM handles WHERE channel='email' AND handle=$1", key)
            if owner is None:
                await conn.execute(
                    "INSERT INTO handles (person_id, channel, handle, confidence) VALUES ($1,'email',$2,0.9)",
                    p["id"], key,
                )
                counts["handles"] += 1
        for phone in json.loads(c["phones"] or "[]"):
            key = normalize_phone(phone)
            if not key:
                continue
            owner = await conn.fetchval("SELECT person_id FROM handles WHERE channel='phone' AND handle=$1", key)
            if owner is None:
                await conn.execute(
                    "INSERT INTO handles (person_id, channel, handle, confidence) VALUES ($1,'phone',$2,0.85)",
                    p["id"], key,
                )
                counts["handles"] += 1
        if c["org"]:
            updated = await conn.fetchval(
                """UPDATE persons SET org=$2 WHERE id=$1 AND (org IS NULL OR org='') RETURNING id""",
                p["id"], c["org"],
            )
            if updated:
                counts["org_updates"] += 1
        note = (f"Contact source {c['source']} linked via {cand['match_method']} "
                f"(confidence {cand['confidence']:.2f}). No raw contact values on approval card.")
        await conn.execute(
            """INSERT INTO memories
               (person_id, content, kind, epistemic, retention_class, source_message_ids)
               VALUES ($1,$2,'contextual','stated','persistent','{}')""",
            p["id"], note,
        )
        counts["memories"] += 1
    return counts
