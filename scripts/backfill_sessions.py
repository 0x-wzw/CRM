"""Backfill raw_messages from agent session transcripts (JSON files).

Mines every *.json under the given session directories for inbound platform
messages your agents received. Coverage: everything agents saw (not full
phone history).

    python scripts/backfill_sessions.py --sessions-dir ~/agent/sessions [--sessions-dir ...]
    CIRM_SESSIONS_DIR=~/agent/sessions:~/other python scripts/backfill_sessions.py
"""
import argparse, asyncio, json, os, pathlib, re, sys
from datetime import datetime, timezone

import asyncpg

DSN = os.environ.get("CRM_DB_URL")
if not DSN:
    raise SystemExit(
        "CRM_DB_URL is required. Copy .env.example to .env and set it. "
        "No database password is shipped in source."
    )


PLATFORM_HINTS = {
    "whatsapp": ["whatsapp", "wa ", "wa_", "wamid"],
    "telegram": ["telegram", "tg ", "tg_"],
    "feishu": ["feishu", "lark", "oc_"],
    "email": ["email", "gmail", "mail_"],
}

def guess_platform(text: str) -> str | None:
    t = text.lower()
    for plat, hints in PLATFORM_HINTS.items():
        for h in hints:
            if h in t:
                return plat
    return None


def extract_handle(text: str, platform: str) -> str | None:
    """Best-effort handle extraction from user/assistant text."""
    if platform == "whatsapp":
        m = re.search(r'(\d{5,15}@c\.us|\d{5,15}@s\.whatsapp\.net)', text)
        if m: return m.group(1)
    if platform == "telegram":
        m = re.search(r'@(\w+)', text)
        if m: return f"@{m.group(1)}"
        m = re.search(r'(\d{5,15})', text)
        if m: return m.group(1)
    if platform == "feishu":
        m = re.search(r'(oc_[a-f0-9]{20,})', text)
        if m: return m.group(1)
    if platform == "email":
        m = re.search(r'[\w\.-]+@[\w\.-]+\.\w+', text)
        if m: return m.group(1)
    return None


def extract_thread_id(text: str, platform: str) -> str | None:
    if platform == "whatsapp":
        m = re.search(r'(\d{5,15}@(?:c\.us|s\.whatsapp\.net|g\.us))', text)
        if m: return m.group(1)
    if platform == "telegram":
        m = re.search(r'chat[_\s]?id[:\s]*(-?\d+)', text, re.I)
        if m: return m.group(1)
    if platform == "feishu":
        m = re.search(r'(oc_[a-f0-9]{20,})', text)
        if m: return m.group(1)
    if platform == "email":
        m = re.search(r'message[-_]?id[:\s]*([\w\.\-]+@[\w\.\-]+)', text, re.I)
        if m: return m.group(1)
    return None


def extract_timestamp(text: str) -> datetime | None:
    # ISO-like timestamps in logs
    m = re.search(r'(\d{4}-\d{2}-\d{2}[T\s]\d{2}:\d{2}:\d{2})', text)
    if m:
        try:
            return datetime.fromisoformat(m.group(1).replace(" ", "T"))
        except ValueError:
            pass
    # Unix epoch
    m = re.search(r'(\d{10,13})', text)
    if m:
        try:
            ts = int(m.group(1))
            if ts > 1e12:  # ms
                ts /= 1000
            return datetime.fromtimestamp(ts, tz=timezone.utc)
        except (ValueError, OSError):
            pass
    return None


def message_key(platform: str, native_id: str) -> str:
    return f"{platform}:{native_id}"


async def backfill_one_file(path: pathlib.Path, conn: asyncpg.Connection) -> int:
    inserted = 0
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return 0

    # Transcript format varies; we look for messages with role="user" (inbound)
    # and platform markers in content/metadata.
    if isinstance(data, dict):
        messages = data.get("messages", [])
    elif isinstance(data, list):
        messages = data
    else:
        return 0

    for msg in messages:
        if not isinstance(msg, dict):
            continue
        if msg.get("role") != "user":
            continue  # only inbound

        content = str(msg.get("content", ""))
        platform = guess_platform(content)
        if not platform:
            # also check metadata
            meta = msg.get("metadata", {})
            if isinstance(meta, dict):
                platform = meta.get("platform") or guess_platform(str(meta))
        if not platform:
            continue

        handle = extract_handle(content, platform)
        thread_id = extract_thread_id(content, platform) or (handle or "unknown")
        ts = extract_timestamp(content) or datetime.now(timezone.utc)
        native_id = msg.get("id") or msg.get("message_id") or content[:64]
        key = message_key(platform, str(native_id))

        try:
            await conn.execute(
                """
                INSERT INTO raw_messages (channel, thread_id, reply_to, direction,
                                          sender_handle, content, ts, message_key)
                VALUES ($1,$2,$3,$4,$5,$6,$7,$8)
                """,
                platform, thread_id, None, "in",
                handle, content, ts, key,
            )
            inserted += 1
        except asyncpg.UniqueViolationError:
            pass
    return inserted


def session_roots(argv: list[str] | None = None) -> list[pathlib.Path]:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--sessions-dir", action="append", default=[],
                        help="directory of session JSON files (repeatable)")
    args = parser.parse_args(argv)
    dirs = args.sessions_dir or [
        d for d in os.environ.get("CIRM_SESSIONS_DIR", "").split(os.pathsep) if d
    ]
    if not dirs:
        raise SystemExit("Pass --sessions-dir or set CIRM_SESSIONS_DIR.")
    return [pathlib.Path(d).expanduser() for d in dirs]


async def main():
    roots = session_roots()
    conn = await asyncpg.connect(DSN)
    total = 0
    for root in roots:
        if not root.exists():
            print(f"skip missing {root}", file=sys.stderr)
            continue
        for f in root.rglob("*.json"):
            total += await backfill_one_file(f, conn)
    await conn.close()
    print(f"Backfilled {total} messages")


if __name__ == "__main__":
    asyncio.run(main())