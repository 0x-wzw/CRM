"""Extraction evaluation harness.

Scores the three extraction functions (episodes, commitments, memories) against a
fixture set of 20 redacted real threads. Two run modes:

  * replay (default, CI-safe): feed *recorded model outputs* (snapshots) through
    the real extraction parsing code path, then score against gold. No API spend.
  * live (--live): call the real OpenRouter extraction pipeline (needs API key).

Metrics
-------
  commitments: precision / recall / f1, matched on normalized `what` + direction
  epistemic:   accuracy of the epistemic label over expected memories
  episodes:    coherence = mean Jaccard of key_points + topic-token overlap

CI gate: `python -m crm_mcp.eval_harness --gate` exits non-zero if any metric is
below the configured thresholds (see DEFAULT_THRESHOLDS).
"""
from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Callable, Awaitable

FIXTURES_PATH = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "eval_threads.json"
SNAPSHOTS_PATH = Path(__file__).resolve().parent / "eval_snapshots.json"

DEFAULT_THRESHOLDS = {
    "commitment_precision": 0.80,
    "commitment_recall": 0.80,
    "epistemic_accuracy": 0.80,
    "episode_coherence": 0.60,
}


# ---------------------------------------------------------------------------
# Normalization / matching helpers
# ---------------------------------------------------------------------------

_STOPWORDS = {"a", "an", "the", "to", "of", "for", "by", "and", "will", "i", "me", "you", "it", "the", "in", "on", "with", "my", "our", "your", "this", "that", "next", "new", "up"}


def _tokens(text: str) -> set[str]:
    words = re.findall(r"[a-z0-9]+", (text or "").lower())
    return {w for w in words if w not in _STOPWORDS and len(w) > 1}


def normalize_what(what: str) -> str:
    """Stable-ish match key: sorted content tokens, direction-independent."""
    return " ".join(sorted(_tokens(what)))


def _commitment_key(c: dict) -> tuple:
    return (normalize_what(c.get("what", "")), c.get("direction", ""))


def _match_commitments(expected: list[dict], actual: list[dict]) -> set[int]:
    """Return indices of expected commitments matched by an actual one."""
    used: set[int] = set()
    for a in actual:
        ak = _commitment_key(a)
        if not ak[0]:
            continue
        best, best_score = None, 0.0
        for i, e in enumerate(expected):
            if i in used:
                continue
            ek = _commitment_key(e)
            if ak[1] and ek[1] and ak[1] != ek[1]:
                continue  # direction must agree when both known
            at, et = set(ak[0].split()), set(ek[0].split())
            score = len(at & et) / max(len(at | et), 1)
            if score > best_score:
                best, best_score = i, score
        if best is not None and best_score >= 0.5:
            used.add(best)
    return used


def jaccard(a, b) -> float:
    sa, sb = set(a), set(b)
    return len(sa & sb) / max(len(sa | sb), 1)


# ---------------------------------------------------------------------------
# Extractor adapters
# ---------------------------------------------------------------------------


async def replay_extract(fixture: dict, snapshot: dict):
    """Run recorded model JSON through the *real* extraction dataclass parsing."""
    from crm_mcp.extract import ExtractedCommitment, ExtractedMemory, ExtractedEpisode

    commitments = []
    for c in snapshot.get("commitments", []):
        due = c.get("due_date")
        commitments.append(ExtractedCommitment(
            owner_handle=c.get("owner_handle", ""),
            what=c.get("what", ""),
            direction=c.get("direction", "they_owe"),
            due_date=due,
            confidence=c.get("confidence", 0.9),
            source_message_keys=c.get("source_message_keys", []),
        ))
    memories = []
    for m in snapshot.get("memories", []):
        memories.append(ExtractedMemory(
            person_handle=m.get("person_handle", ""),
            content=m.get("content", ""),
            kind=m.get("kind", "relational"),
            epistemic=m.get("epistemic", "inferred"),
            retention_class=m.get("retention_class", "casual"),
            confidence=m.get("confidence", 0.9),
            source_message_keys=m.get("source_message_keys", []),
        ))
    episodes = []
    ep = snapshot.get("episode")
    if ep:
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc)
        episodes.append(ExtractedEpisode(
            topic=ep.get("topic", ""),
            summary=ep.get("summary", ""),
            key_points=ep.get("key_points", []),
            participant_handles=ep.get("participant_handles", []),
            started_at=now,
            ended_at=now,
        ))
    return commitments, memories, episodes


async def live_extract(fixture: dict, snapshot: dict | None = None):
    """Run real LLM extraction against the fixture's redacted messages."""
    from crm_mcp.extract import extract_commitments, extract_memories, group_into_episodes

    msgs = [
        {
            "channel": fixture["channel"],
            "thread_id": fixture["thread_id"],
            "direction": m.get("direction", "in"),
            "sender_handle": m["sender_handle"],
            "content": m["content"],
            "ts": m["ts"],
            "message_key": m["message_key"],
        }
        for m in fixture["messages"]
    ]
    # Normalize ISO ts to datetime for the extraction prompt
    from datetime import datetime
    for m in msgs:
        m["ts"] = datetime.fromisoformat(m["ts"].replace("Z", "+00:00"))
    commitments = await extract_commitments(msgs)
    memories = await extract_memories(msgs)
    episodes = await group_into_episodes(msgs)
    return commitments, memories, episodes


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------


@dataclass
class FixtureScore:
    id: str
    commitment_tp: int
    commitment_fp: int
    commitment_fn: int
    epistemic_correct: int
    epistemic_total: int
    coherence: float

    @property
    def commitment_precision(self) -> float:
        denom = self.commitment_tp + self.commitment_fp
        return self.commitment_tp / denom if denom else 1.0

    @property
    def commitment_recall(self) -> float:
        denom = self.commitment_tp + self.commitment_fn
        return self.commitment_tp / denom if denom else 1.0


def score_fixture(fixture: dict, commitments, memories, episodes) -> FixtureScore:
    expected_c = fixture["expected_commitments"]
    # Count each actual against expected; an actual matching no unclaimed
    # expected is a false positive, and each claimed expected is a true positive.
    fp = 0
    used_expected: set[int] = set()
    for a in commitments:
        am = _match_commitments(expected_c, [asdict(a)])
        hit = next((i for i in am if i not in used_expected), None)
        if hit is None:
            fp += 1
        else:
            used_expected.add(hit)
    tp = len(used_expected)
    fn = len(expected_c) - tp

    expected_m = fixture["expected_memories"]
    ep_correct = 0
    ep_total = 0
    # Align memories to expected by content token overlap
    used_m: set[int] = set()
    for m in memories:
        mt = _tokens(m.content)
        best, best_score = None, 0.0
        for i, em in enumerate(expected_m):
            if i in used_m:
                continue
            s = jaccard(mt, _tokens(em["content"]))
            if s > best_score:
                best, best_score = i, s
        if best is not None and best_score >= 0.25:
            used_m.add(best)
            ep_total += 1
            if m.epistemic == expected_m[best]["epistemic"]:
                ep_correct += 1

    exp_ep = fixture.get("expected_episode", {})
    coherence = 0.0
    if episodes:
        ep = episodes[0]
        topic_sim = jaccard(_tokens(ep.topic), _tokens(exp_ep.get("topic", "")))
        kp_sim = jaccard(ep.key_points or [], exp_ep.get("key_points") or [])
        coherence = 0.5 * topic_sim + 0.5 * kp_sim
    return FixtureScore(
        id=fixture["id"],
        commitment_tp=tp, commitment_fp=fp, commitment_fn=fn,
        epistemic_correct=ep_correct, epistemic_total=ep_total,
        coherence=round(coherence, 4),
    )


@dataclass
class EvalReport:
    mode: str
    fixtures: int
    commitment_precision: float
    commitment_recall: float
    commitment_f1: float
    epistemic_accuracy: float
    episode_coherence: float
    passed: bool
    failures: list[str]
    per_fixture: list[dict]

    def to_dict(self) -> dict:
        return asdict(self)


def aggregate(scores: list[FixtureScore], mode: str, thresholds: dict | None = None) -> EvalReport:
    thresholds = thresholds or DEFAULT_THRESHOLDS
    tp = sum(s.commitment_tp for s in scores)
    fp = sum(s.commitment_fp for s in scores)
    fn = sum(s.commitment_fn for s in scores)
    precision = tp / (tp + fp) if tp + fp else 1.0
    recall = tp / (tp + fn) if tp + fn else 1.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    ec = sum(s.epistemic_correct for s in scores)
    et = sum(s.epistemic_total for s in scores)
    epistemic = ec / et if et else 1.0
    coherence = sum(s.coherence for s in scores) / len(scores) if scores else 0.0

    metrics = {
        "commitment_precision": precision,
        "commitment_recall": recall,
        "epistemic_accuracy": epistemic,
        "episode_coherence": coherence,
    }
    failures = [
        f"{name}={value:.3f} < threshold {thr:.3f}"
        for name, value in metrics.items()
        if (thr := thresholds.get(name)) is not None and value < thr
    ]
    return EvalReport(
        mode=mode,
        fixtures=len(scores),
        commitment_precision=round(precision, 4),
        commitment_recall=round(recall, 4),
        commitment_f1=round(f1, 4),
        epistemic_accuracy=round(epistemic, 4),
        episode_coherence=round(coherence, 4),
        passed=not failures,
        failures=failures,
        per_fixture=[asdict(s) for s in scores],
    )


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------


def load_fixtures(path: Path = FIXTURES_PATH) -> list[dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    fixtures = data["fixtures"]
    if len(fixtures) < 20:
        raise ValueError(f"expected >= 20 fixtures, got {len(fixtures)}")
    return fixtures


def load_snapshots(path: Path = SNAPSHOTS_PATH) -> dict:
    """Return {fixture_id: recorded_model_output}."""
    data = json.loads(path.read_text(encoding="utf-8"))
    return data.get("snapshots", data)


async def run_eval(mode: str = "replay", thresholds: dict | None = None) -> EvalReport:
    fixtures = load_fixtures()
    snapshots = load_snapshots() if mode == "replay" else {}
    scores = []
    for fx in fixtures:
        extractor = replay_extract if mode == "replay" else live_extract
        commitments, memories, episodes = await extractor(fx, snapshots.get(fx["id"], {}))
        scores.append(score_fixture(fx, commitments, memories, episodes))
    return aggregate(scores, mode, thresholds)


def _print_report(report: EvalReport) -> None:
    print(f"CRM extraction eval — mode={report.mode} fixtures={report.fixtures}")
    print(f"  commitment precision : {report.commitment_precision:.3f}")
    print(f"  commitment recall    : {report.commitment_recall:.3f}")
    print(f"  commitment F1        : {report.commitment_f1:.3f}")
    print(f"  epistemic accuracy   : {report.epistemic_accuracy:.3f}")
    print(f"  episode coherence    : {report.episode_coherence:.3f}")
    if report.failures:
        print("  FAIL:")
        for f in report.failures:
            print("    -", f)
    else:
        print("  PASS (all thresholds met)")


def main(argv: list[str] | None = None) -> int:
    import asyncio
    argv = list(argv if argv is not None else sys.argv[1:])
    mode = "live" if "--live" in argv else "replay"
    gate = "--gate" in argv
    json_out = "--json" in argv
    report = asyncio.run(run_eval(mode))
    if json_out:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        _print_report(report)
    if gate and not report.passed:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
