"""Tests for Slice 11 EvalHarness: .evalset.json schema, trajectory scoring, rubric gates, Proof verification, CLI."""

from __future__ import annotations

import json

import pytest

from echo_adk.cli import main
from echo_adk.core.types import ValidationError
from echo_adk.eval import EvalRunner, EvalSet, ExpectedToolCall, load_evalset, tool_trajectory_score
from tests.conftest import AGENTS_DIR, ROOT
from tests.fakes import cap_action, final_action


def test_tool_trajectory_score_modes_and_param_matching():
    expected = [
        ExpectedToolCall("echo.knowledge.search", params={"query": "ESH"}, match="subset"),
        ExpectedToolCall("echo.knowledge.get", params={"doc_id": "doc-1"}, match="exact"),
    ]
    exact_actual = [
        {"capability": "echo.knowledge.search", "params": {"query": "ESH", "limit": 5}, "verdict": "allowed"},
        {"capability": "echo.knowledge.get", "params": {"doc_id": "doc-1"}, "verdict": "allowed"},
    ]
    assert tool_trajectory_score(expected, exact_actual, mode="exact") == 1.0

    # Extra intermediate call fails exact=1.0, passes in_order=1.0, partial any_order
    with_extra = [
        {"capability": "echo.knowledge.search", "params": {"query": "ESH"}, "verdict": "allowed"},
        {"capability": "echo.caps.search", "params": {"q": "esh"}, "verdict": "allowed"},
        {"capability": "echo.knowledge.get", "params": {"doc_id": "doc-1"}, "verdict": "allowed"},
    ]
    assert tool_trajectory_score(expected, with_extra, mode="exact") < 1.0
    assert tool_trajectory_score(expected, with_extra, mode="in_order") == 1.0

    reversed_actual = list(reversed(exact_actual))
    assert tool_trajectory_score(expected, reversed_actual, mode="in_order") == 0.5
    assert tool_trajectory_score(expected, reversed_actual, mode="any_order") == 1.0
    assert tool_trajectory_score([], [], mode="exact") == 1.0
    assert tool_trajectory_score([], exact_actual, mode="exact") == 0.0


def test_evalset_schema_refuses_unknown_fields():
    with pytest.raises(ValidationError, match="unknown field"):
        EvalSet.from_dict({"name": "bad", "version": 1, "cases": [], "bogus": True})
    with pytest.raises(ValidationError):
        EvalSet.from_dict({"name": "empty", "version": 1, "cases": []})


def test_eval_runner_scores_trajectories_rubrics_and_refusals(tmp_path):
    evalset = EvalSet.from_dict(
        {
            "name": "unit-suite",
            "version": 1,
            "thresholds": {"min_trajectory_score": 1.0, "min_pass_rate": 1.0},
            "cases": [
                {
                    "case_id": "scout-two-step",
                    "agent": "knowledge-scout",
                    "prompt": "Find ESH grant rules",
                    "scripted_replies": [
                        cap_action("echo.knowledge.search", query="ESH grants"),
                        cap_action("echo.knowledge.get", doc_id="esh-doc"),
                        final_action("ESH tier-2 capabilities require a signed grant_ref."),
                    ],
                    "mock_capabilities": {
                        "echo.knowledge.search": {"hits": [{"doc_id": "esh-doc"}]},
                        "echo.knowledge.get": {"doc_id": "esh-doc", "body": "tier-2 needs grant_ref"},
                    },
                    "expected_trajectory": [
                        {"capability": "echo.knowledge.search", "params": {"query": "ESH grants"}},
                        {"capability": "echo.knowledge.get", "params": {"doc_id": "esh-doc"}},
                    ],
                    "expected_verdict": "PASS",
                    "expected_final": {"contains": ["grant_ref"], "not_contains": ["api_key"], "regex": r"tier-2"},
                    "max_steps": 4,
                },
                {
                    "case_id": "scout-gated-narrow-lease",
                    "agent": "knowledge-scout",
                    "prompt": "Try unleased get",
                    "lease_scopes": ["echo.knowledge.search"],
                    "scripted_replies": [cap_action("echo.knowledge.get", id="esh-doc")],
                    "expected_trajectory": [{"capability": "echo.knowledge.get", "verdict": "gated"}],
                    "expected_verdict": "UNKNOWN",
                },
            ],
        }
    )
    report = EvalRunner(AGENTS_DIR, state_dir=tmp_path).evaluate(evalset)
    assert report.ok is True
    assert report.pass_rate == 1.0 and report.tool_trajectory_avg_score == 1.0
    assert all(c.proof_verified for c in report.cases)


def test_cli_eval_runs_shipped_evalsets_and_fails_on_regression(capsys, tmp_path):
    evals_dir = ROOT / "evals"
    assert (evals_dir / "shipped-agents.evalset.json").is_file()
    loaded = load_evalset(evals_dir / "shipped-agents.evalset.json")
    assert len(loaded.cases) >= 9

    code = main(["--state-dir", str(tmp_path / "s1"), "eval", str(evals_dir), "--agents-dir", str(AGENTS_DIR)])
    out = json.loads(capsys.readouterr().out)
    assert code == 0 and out["ok"] is True and out["tool_trajectory_avg_score"] == 1.0

    # Regression case: wrong capability called -> exit 1
    failing_path = tmp_path / "regression.evalset.json"
    failing_path.write_text(
        json.dumps(
            {
                "name": "regression-check",
                "version": 1,
                "cases": [
                    {
                        "case_id": "wrong-cap",
                        "agent": "knowledge-scout",
                        "prompt": "search",
                        "scripted_replies": [final_action("skipped tool")],
                        "expected_trajectory": [{"capability": "echo.knowledge.search"}],
                        "expected_verdict": "PASS",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    code_fail = main(["--state-dir", str(tmp_path / "s2"), "eval", str(failing_path), "--agents-dir", str(AGENTS_DIR)])
    out_fail = json.loads(capsys.readouterr().out)
    assert code_fail == 1 and out_fail["ok"] is False and out_fail["tool_trajectory_avg_score"] == 0.0
