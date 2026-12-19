"""Extraction pipeline: raw_messages → episodes + memories + commitments."""
import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

from crm_mcp.llm import structured_extraction, tool_extraction
from crm_mcp.ingest import extract_meta, message_key


# --- JSON Schemas for structured extraction ---

EPISODE_SCHEMA = {
    "name": "episode",
    "schema": {
        "type": "object",
        "properties": {
            "topic": {"type": "string", "description": "Short topic label"},
            "summary": {"type": "string", "description": "2-3 sentence summary"},
            "key_points": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Bullet points of key facts/decisions",
            },
            "participant_handles": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Handles that participated",
            },
            "started_at": {"type": "string", "format": "date-time"},
            "ended_at": {"type": "string", "format": "date-time"},
        },
        "required": ["topic", "summary", "key_points", "participant_handles", "started_at", "ended_at"],
    },
}

COMMITMENT_SCHEMA = {
    "name": "commitment",
    "schema": {
        "type": "object",
        "properties": {
            "commitments": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "owner_handle": {"type": "string", "description": "Who made the commitment"},
                        "what": {"type": "string", "description": "What was committed"},
                        "direction": {"type": "string", "enum": ["they_owe", "we_owe"]},
                        "due_date": {"type": ["string", "null"], "format": "date"},
                        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                        "source_message_keys": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": ["owner_handle", "what", "direction", "confidence", "source_message_keys"],
                },
            }
        },
        "required": ["commitments"],
    },
}

MEMORY_SCHEMA = {
    "name": "memory",
    "schema": {
        "type": "object",
        "properties": {
            "memories": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "person_handle": {"type": "string"},
                        "content": {"type": "string"},
                        "kind": {"type": "string", "enum": ["relational", "contextual", "decision"]},
                        "epistemic": {"type": "string", "enum": ["verified", "stated", "inferred", "temporary"]},
                        "retention_class": {"type": "string", "enum": ["casual", "persistent", "until_resolved"]},
                        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                        "source_message_keys": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": ["person_handle", "content", "kind", "epistemic", "retention_class", "confidence", "source_message_keys"],
                },
            }
        },
        "required": ["memories"],
    },
}


# --- System prompts ---

EPISODE_PROMPT = """You are a conversation analyst. Group related messages into episodes.
An episode = a coherent conversation thread spanning hours/days, possibly across channels.
Output JSON matching the schema exactly. Be concise."""

COMMITMENT_PROMPT = """You are a commitment extractor. Find ONLY explicit promises/commitments.
"I'll send it tomorrow" → commitment. "We should explore" → NOT a commitment.
Classify direction: "they_owe" = other person promised to you, "we_owe" = you/your team promised.
Output JSON matching the schema exactly. High confidence only (>0.7)."""

MEMORY_PROMPT = """You are a relationship memory extractor. Extract durable facts about people.
Epistemic status: verified (you confirmed), stated (they said it), inferred (you deduce), temporary (time-bound).
Retention: casual (90d expiry), persistent (long-term), until_resolved (decision/commitment).
Output JSON matching the schema exactly."""


@dataclass
class ExtractedEpisode:
    topic: str
    summary: str
    key_points: list[str]
    participant_handles: list[str]
    started_at: datetime
    ended_at: datetime


@dataclass
class ExtractedCommitment:
    owner_handle: str
    what: str
    direction: str
    due_date: Optional[datetime]
    confidence: float
    source_message_keys: list[str]


@dataclass
class ExtractedMemory:
    person_handle: str
    content: str
    kind: str
    epistemic: str
    retention_class: str
    confidence: float
    source_message_keys: list[str]


async def group_into_episodes(raw_messages: list[dict]) -> list[ExtractedEpisode]:
    """Group raw messages into episodes using LLM."""
    # Simple heuristic: group by thread_id + time proximity (LLM refines)
    threads = {}
    for m in raw_messages:
        tid = m["thread_id"]
        threads.setdefault(tid, []).append(m)

    episodes = []
    for tid, msgs in threads.items():
        # Sort chronologically
        msgs.sort(key=lambda x: x["ts"])
        # Build compact transcript
        transcript = "\n".join(
            f"[{m['channel']}] {m['sender_handle']}: {m['content'][:200]}"
            for m in msgs
        )
        try:
            result = await structured_extraction(
                system_prompt=EPISODE_PROMPT,
                user_content=f"Thread: {tid}\n\n{transcript}",
                schema=EPISODE_SCHEMA,
            )
            ep = ExtractedEpisode(
                topic=result["topic"],
                summary=result["summary"],
                key_points=result["key_points"],
                participant_handles=result["participant_handles"],
                started_at=datetime.fromisoformat(result["started_at"].replace("Z", "+00:00")),
                ended_at=datetime.fromisoformat(result["ended_at"].replace("Z", "+00:00")),
            )
            episodes.append(ep)
        except Exception as e:
            print(f"Episode extraction failed for {tid}: {e}")
    return episodes


async def extract_commitments(raw_messages: list[dict]) -> list[ExtractedCommitment]:
    """Extract commitments from raw messages."""
    transcript = "\n".join(
        f"[{m['channel']}] {m['sender_handle']}: {m['content'][:300]}"
        for m in raw_messages
    )
    try:
        result = await structured_extraction(
            system_prompt=COMMITMENT_PROMPT,
            user_content=transcript,
            schema=COMMITMENT_SCHEMA,
        )
        commitments = []
        for c in result["commitments"]:
            due = None
            if c.get("due_date"):
                due = datetime.fromisoformat(c["due_date"]).date()
            commitments.append(ExtractedCommitment(
                owner_handle=c["owner_handle"],
                what=c["what"],
                direction=c["direction"],
                due_date=due,
                confidence=c["confidence"],
                source_message_keys=c["source_message_keys"],
            ))
        return commitments
    except Exception as e:
        print(f"Commitment extraction failed: {e}")
        return []


async def extract_memories(raw_messages: list[dict]) -> list[ExtractedMemory]:
    """Extract relational memories from raw messages."""
    transcript = "\n".join(
        f"[{m['channel']}] {m['sender_handle']}: {m['content'][:300]}"
        for m in raw_messages
    )
    try:
        result = await structured_extraction(
            system_prompt=MEMORY_PROMPT,
            user_content=transcript,
            schema=MEMORY_SCHEMA,
        )
        memories = []
        for m in result["memories"]:
            memories.append(ExtractedMemory(
                person_handle=m["person_handle"],
                content=m["content"],
                kind=m["kind"],
                epistemic=m["epistemic"],
                retention_class=m["retention_class"],
                confidence=m["confidence"],
                source_message_keys=m["source_message_keys"],
            ))
        return memories
    except Exception as e:
        print(f"Memory extraction failed: {e}")
        return []