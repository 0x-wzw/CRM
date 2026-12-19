"""Tests for the extraction eval harness."""
import asyncio
import pytest

from crm_mcp import eval_harness as eh


def test_fixture_set_has_20_redacted_threads():
    fixtures = eh.load_fixtures()
    assert len(fixtures) == 20
    for fx in fixtures:
        assert fx["id"]
        assert fx["messages"]
        assert all("redacted" in m["sender_handle"] or m["sender_handle"] == "@me" for m in fx["messages"])
        assert isinstance(fx["expected_commitments"], list)
        assert isinstance(fx["expected_memories"], list)
        assert "expected_episode" in fx


def test_schema_shapes_are_valid():
    fixtures = eh.load_fixtures()
    for fx in fixtures:
        for c in fx["expected_commitments"]:
            assert c["direction"] in {"they_owe", "we_owe"}
            assert c["what"]
        for m in fx["expected_memories"]:
            assert m["epistemic"] in {"verified", "stated", "inferred", "temporary", "expired"}
            assert m["kind"] in {"relational", "contextual", "decision"}


def test_normalize_what_and_matching():
    assert eh.normalize_what("I will send the signed contract") == eh.normalize_what("send signed contract")
    expected = [{"what": "send the signed contract", "direction": "they_owe"}]
    actual = [{"what": "send signed contract", "direction": "they_owe"}]
    assert eh._match_commitments(expected, actual) == {0}
    # Wrong direction must not match
    assert eh._match_commitments(expected, [{"what": "send signed contract", "direction": "we_owe"}]) == set()


def test_scoring_precision_recall_on_mismatch():
    fx = {
        "id": "x", "expected_commitments": [
            {"what": "send contract friday", "direction": "they_owe"},
            {"what": "review draft", "direction": "we_owe"},
        ],
        "expected_memories": [{"content": "works at Acme", "epistemic": "stated"}],
        "expected_episode": {"topic": "contract", "key_points": ["contract friday"]},
    }
    from datetime import datetime, timezone
    from crm_mcp.extract import ExtractedCommitment, ExtractedMemory, ExtractedEpisode
    now = datetime.now(timezone.utc)
    commitments = [ExtractedCommitment("@a", "send contract friday", "they_owe", None, 0.9, [])]
    memories = [ExtractedMemory("@a", "works at Acme", "relational", "inferred", "casual", 0.9, [])]
    episodes = [ExtractedEpisode("contract", "", ["contract friday"], [], now, now)]
    score = eh.score_fixture(fx, commitments, memories, episodes)
    assert score.commitment_tp == 1
    assert score.commitment_fn == 1
    assert score.commitment_fp == 0
    assert score.epistemic_correct == 0  # inferred != stated
    assert score.epistemic_total == 1
    assert score.coherence > 0.9


def test_replay_eval_passes_ci_gate():
    report = asyncio.run(eh.run_eval("replay"))
    assert report.fixtures == 20
    assert report.passed, report.failures
    assert report.commitment_precision >= eh.DEFAULT_THRESHOLDS["commitment_precision"]
    assert report.commitment_recall >= eh.DEFAULT_THRESHOLDS["commitment_recall"]
    assert report.epistemic_accuracy >= eh.DEFAULT_THRESHOLDS["epistemic_accuracy"]
    assert report.episode_coherence >= eh.DEFAULT_THRESHOLDS["episode_coherence"]


def test_gate_fails_when_threshold_raised():
    report = asyncio.run(eh.run_eval("replay", thresholds={"commitment_precision": 1.01}))
    assert not report.passed
    assert any("commitment_precision" in f for f in report.failures)


def test_main_gate_exit_codes():
    assert eh.main(["--replay", "--gate"]) == 0
    assert eh.main(["--replay", "--json", "--gate"]) == 0
