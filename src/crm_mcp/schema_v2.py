"""Vault Schema v2.1 contract, as CIRM applies it.

The frontmatter contract is documented in docs/VAULT_SCHEMA.md. Type and status
vocabularies are fixed and mirrored by the Postgres domains in
migrations/008_schema_v2.sql; the test suite fails if they drift. Domains are
deployment-specific: a base set plus whatever CIRM_VAULT_DOMAINS adds, checked
in the database only as a slug (migration 009).

Configuration (environment, read at import):
  CIRM_VAULT_REPORT_DIR      folder for CIRM report notes (default Knowledge/20-Reports/)
  CIRM_VAULT_DOMAINS         extra domains, comma-separated (e.g. "acme,lab")
  CIRM_VAULT_FOLDER_DOMAINS  folder->domain overrides, "Work/Acme/=acme,Lab/=lab"

Rules enforced here:
- Required: type, created (YYYY-MM-DD), domain, status (for Knowledge/** and
  System/Wiki/**). tags are recommended, not required.
- type/status come from fixed vocabularies; `stage` is deprecated.
- A type that implies a location must sit there (report -> CIRM_VAULT_REPORT_DIR).
- Domain is folder-derived; a mismatch is reported as an override.
"""
from __future__ import annotations

import os
import re
from typing import Any, Mapping

import asyncpg

SCHEMA_ID = "vault-schema-v2"
SCHEMA_VERSION = "2.1.1"

TYPES = frozenset({
    "entity", "concept", "comparison", "query", "moc", "index", "report", "raw",
    "distilled", "template", "daily", "meeting-notes", "handoff", "system",
    "reference", "guide", "plan", "analysis", "log", "database", "project-note",
    "project-review", "workflow", "wiki",
})
STATUSES = frozenset({"unprocessed", "active", "draft", "shipped", "published", "archived"})
BASE_DOMAINS = frozenset({"knowledge", "system", "work", "personal"})
DEFAULT_REPORT_DIR = "Knowledge/20-Reports/"
_SLUG_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")


def _clean_dir(value: str) -> str:
    d = value.strip().replace("\\", "/").strip("/")
    if not d or ".." in d.split("/") or value.strip().startswith("/"):
        raise ValueError(f"vault folder must be a relative path without '..': {value!r}")
    return d + "/"


def load_domains(env: Mapping[str, str] = os.environ) -> frozenset[str]:
    extra = {d.strip() for d in env.get("CIRM_VAULT_DOMAINS", "").split(",") if d.strip()}
    bad = sorted(d for d in extra if not _SLUG_RE.match(d))
    if bad:
        raise ValueError(f"CIRM_VAULT_DOMAINS entries must be lowercase slugs: {bad}")
    return BASE_DOMAINS | extra


def load_folder_domains(env: Mapping[str, str] = os.environ,
                        domains: frozenset[str] | None = None) -> tuple[tuple[str, str], ...]:
    """Folder -> domain rules, most specific prefix first."""
    domains = domains if domains is not None else load_domains(env)
    rules: dict[str, str] = {
        "Work/": "work", "Knowledge/": "knowledge", "Inbox/": "knowledge",
        "System/": "system", "handoffs/": "system", "Personal/": "personal",
        "People/": "personal",
    }
    for item in env.get("CIRM_VAULT_FOLDER_DOMAINS", "").split(","):
        if not item.strip():
            continue
        folder, sep, domain = item.partition("=")
        domain = domain.strip()
        if not sep or domain not in domains:
            raise ValueError(f"CIRM_VAULT_FOLDER_DOMAINS: bad rule {item!r} "
                             f"(domain must be one of {sorted(domains)})")
        rules[_clean_dir(folder)] = domain
    return tuple(sorted(rules.items(), key=lambda kv: (kv[0].count("/"), len(kv[0])), reverse=True))


def load_report_dir(env: Mapping[str, str] = os.environ) -> str:
    return _clean_dir(env.get("CIRM_VAULT_REPORT_DIR") or DEFAULT_REPORT_DIR)


DOMAINS = load_domains()
REPORT_DIR = load_report_dir()

# Excluded from "current knowledge" graphs by the Graphify bridge.
NON_CURRENT_STATUSES = frozenset({"archived", "unprocessed"})

# type -> allowed path prefixes. Types not listed carry no location rule.
TYPE_LOCATIONS: dict[str, tuple[str, ...]] = {
    "daily": ("Daily/",),
    "raw": ("Knowledge/00-Raw/", "System/Wiki/raw/"),
    "report": (REPORT_DIR,),
    "distilled": ("Knowledge/30-Distilled/",),
    "template": ("Knowledge/40-Templates/", "Knowledge/_Scaffolds/"),
    "concept": ("System/Wiki/",),
    "entity": ("System/Wiki/",),
    "comparison": ("System/Wiki/",),
    "query": ("System/Wiki/",),
}

FOLDER_DOMAINS = load_folder_domains(domains=DOMAINS)

# CIRM table -> fixed vault_type (generated columns in migration 008).
TABLE_TYPES = {
    "persons": "entity",
    "episodes": "meeting-notes",
    "memories": "distilled",
    "commitments": "plan",
    "vault_exports": "report",
    "organizations": "entity",
    "projects": "project-note",
}

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def folder_domain(path: str) -> str | None:
    for prefix, domain in FOLDER_DOMAINS:
        if path.startswith(prefix):
            return domain
    return None


def _status_required(path: str) -> bool:
    return path.startswith("Knowledge/") or path.startswith("System/Wiki/")


def validate_frontmatter(fm: dict[str, Any], path: str) -> dict[str, list[str]]:
    """Return {"errors": [...], "warnings": [...]}.

    errors   = non-compliant under Schema v2 (missing required / invalid vocab /
               type-location mismatch for a generated note).
    warnings = tracked-separately signals (domain_override, no_tags, deprecated).
    """
    errors: list[str] = []
    warnings: list[str] = []
    is_daily = path.startswith("Daily/")

    t = fm.get("type")
    if not t:
        errors.append("missing:type")
    elif t not in TYPES:
        errors.append(f"invalid_type:{t}")
    elif t in TYPE_LOCATIONS and not path.startswith(TYPE_LOCATIONS[t]):
        errors.append(f"type_path_mismatch:{t}")

    created = fm.get("created")
    if not created:
        errors.append("missing:created")
    elif not _DATE_RE.match(str(created)):
        errors.append(f"invalid_created:{created}")

    domain = fm.get("domain")
    if not is_daily:
        if not domain:
            errors.append("missing:domain")
        elif domain not in DOMAINS:
            errors.append(f"invalid_domain:{domain}")
        else:
            expected = folder_domain(path)
            if expected and expected != domain:
                warnings.append(f"domain_override:{domain}!={expected}")

    status = fm.get("status")
    if _status_required(path) and not status:
        errors.append("missing:status")
    elif status and status not in STATUSES:
        errors.append(f"invalid_status:{status}")

    if not fm.get("tags"):
        warnings.append("no_tags")
    if "stage" in fm:
        warnings.append("deprecated:stage")
    if "synced" in fm and fm.get("created") == fm.get("synced"):
        errors.append("created_copied_from_synced")

    return {"errors": errors, "warnings": warnings}


def assert_conformant(fm: dict[str, Any], path: str) -> None:
    result = validate_frontmatter(fm, path)
    if result["errors"]:
        raise ValueError(f"Schema v2 violation for {path}: {', '.join(result['errors'])}")


async def db_vocabularies(conn: asyncpg.Connection) -> dict[str, set[str]]:
    """Read the fixed vocabularies the database enforces (type and status).

    vault_domain is a slug check since migration 009, so it has no list.
    """
    rows = await conn.fetch(
        """SELECT t.typname, pg_get_constraintdef(c.oid) AS def
           FROM pg_type t JOIN pg_constraint c ON c.contypid = t.oid
           WHERE t.typname IN ('vault_type','vault_status')"""
    )
    out: dict[str, set[str]] = {}
    for r in rows:
        out[r["typname"]] = set(re.findall(r"'([^']+)'::text", r["def"]))
    return out


async def schema_report(conn: asyncpg.Connection) -> dict[str, Any]:
    """Conformance of CIRM rows against Schema v2 (for `crm-mcp schema-check`).

    `missing_created` rows have no resolvable source date. They are reported,
    never fabricated — same treatment as the vault's undateable imports.
    """
    vocab = await db_vocabularies(conn)
    drift = {
        "vault_type": sorted(vocab.get("vault_type", set()) ^ TYPES),
        "vault_status": sorted(vocab.get("vault_status", set()) ^ STATUSES),
    }
    entities = await conn.fetch(
        """SELECT entity, count(*) AS total,
                  count(*) FILTER (WHERE vault_created IS NULL) AS missing_created,
                  count(*) FILTER (WHERE vault_status NOT IN ('archived','unprocessed')) AS current,
                  count(*) FILTER (WHERE cardinality(tags) = 0) AS no_tags
           FROM cirm_v2_nodes GROUP BY entity ORDER BY entity"""
    )
    by_entity = {r["entity"]: {k: r[k] for k in ("total", "missing_created", "current", "no_tags")}
                 for r in entities}
    total = sum(v["total"] for v in by_entity.values())
    missing = sum(v["missing_created"] for v in by_entity.values())
    return {
        "schema": SCHEMA_ID,
        "version": SCHEMA_VERSION,
        "vocabulary_drift": drift,
        "conformant": not any(drift.values()),
        "domains": sorted(DOMAINS),
        "report_dir": REPORT_DIR,
        "entities": by_entity,
        "total": total,
        "undateable": missing,
    }
