"""Evaluation harness for Echo ADK agents (``.evalset.json`` + ``tool_trajectory_avg_score``).

Runs each case through the real ``Runner`` + ``Policy`` + ``Ledger`` + ``Proof`` pipeline:
- Offline deterministic mode uses scripted replies and per-capability mock payloads (zero network,
  zero credentials, suitable for CI on every pull request).
- Live mode uses ``build_model(agent.lane.model)`` and ``GateBroker()`` against the configured gate.
- Every run cryptographically verifies ``Proof.hash_events(steps) == proof.events_sha256`` (R4).
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from ..agents import load_agent, load_agents_dir
from ..core.broker import Broker
from ..core.ledger import Ledger
from ..core.models import Answered, Model, ModelReply
from ..core.policy import ALLOWED, GATED, CapabilityRegistry
from ..core.redact import redact_value
from ..core.runner import Runner
from ..core.types import (
    CAP_ID,
    MAX_PROMPT_CHARS,
    PROOF_VERDICTS,
    VERDICTS,
    Budget,
    EchoAgent,
    Envelope,
    Lease,
    Proof,
    ValidationError,
    new_id,
)

CASE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")
TRAJECTORY_MODES = ("exact", "in_order", "any_order")
PARAM_MATCH_MODES = ("subset", "exact")


def _only_keys(data: Mapping[str, Any], allowed: set[str], what: str) -> None:
    extra = sorted(set(data) - allowed)
    if extra:
        raise ValidationError(f"{what}: unknown field(s) {', '.join(extra)}")


@dataclass(frozen=True)
class ExpectedToolCall:
    capability: str
    params: Optional[dict[str, Any]] = None
    match: str = "subset"
    verdict: str = ALLOWED

    def __post_init__(self) -> None:
        if not isinstance(self.capability, str) or not CAP_ID.match(self.capability):
            raise ValidationError(f"expected tool capability {self.capability!r} is not a valid capability id")
        if self.params is not None and not isinstance(self.params, dict):
            raise ValidationError("expected tool params must be an object")
        if self.match not in PARAM_MATCH_MODES:
            raise ValidationError(f"expected tool match must be one of {', '.join(PARAM_MATCH_MODES)}")
        if self.verdict not in VERDICTS:
            raise ValidationError(f"expected tool verdict must be one of {', '.join(VERDICTS)}")

    def matches(self, actual: Mapping[str, Any]) -> bool:
        if actual.get("capability") != self.capability:
            return False
        if actual.get("verdict", ALLOWED) != self.verdict:
            return False
        if self.params is None:
            return True
        actual_params = actual.get("params")
        if not isinstance(actual_params, Mapping):
            return False
        if self.match == "exact":
            return dict(actual_params) == self.params
        return all(k in actual_params and actual_params[k] == v for k, v in self.params.items())

    @classmethod
    def from_dict(cls, data: Any) -> ExpectedToolCall:
        if not isinstance(data, Mapping):
            raise ValidationError("expected_trajectory item must be an object")
        _only_keys(data, {"capability", "params", "match", "verdict"}, "expected_trajectory item")
        if "capability" not in data:
            raise ValidationError("expected_trajectory item requires capability")
        params = dict(data["params"]) if data.get("params") is not None else None
        return cls(
            capability=data["capability"],
            params=params,
            match=data.get("match", "subset"),
            verdict=data.get("verdict", ALLOWED),
        )


def tool_trajectory_score(
    expected: Sequence[ExpectedToolCall],
    actual: Sequence[Mapping[str, Any]],
    *,
    mode: str = "exact",
) -> float:
    """Compute a normalized ``[0.0, 1.0]`` trajectory match score."""
    if mode not in TRAJECTORY_MODES:
        raise ValidationError(f"trajectory mode must be one of {', '.join(TRAJECTORY_MODES)}")
    if not expected:
        return 1.0 if not actual else 0.0
    if not actual:
        return 0.0

    if mode == "exact":
        denom = max(len(expected), len(actual))
        hits = sum(1 for exp, act in zip(expected, actual, strict=False) if exp.matches(act))
        return round(hits / denom, 6)

    if mode == "in_order":
        # Longest ordered subsequence of expected satisfied in order by actual
        m, n = len(expected), len(actual)
        dp = [[0] * (n + 1) for _ in range(m + 1)]
        for i in range(1, m + 1):
            for j in range(1, n + 1):
                if expected[i - 1].matches(actual[j - 1]):
                    dp[i][j] = dp[i - 1][j - 1] + 1
                else:
                    dp[i][j] = max(dp[i - 1][j], dp[i][j - 1])
        return round(dp[m][n] / m, 6)

    # any_order: greedy bipartite match with F1 normalization to penalize hallucinated extra calls
    used = [False] * len(actual)
    matched = 0
    for exp in expected:
        for idx, act in enumerate(actual):
            if not used[idx] and exp.matches(act):
                used[idx] = True
                matched += 1
                break
    return round((2.0 * matched) / (len(expected) + len(actual)), 6)


@dataclass(frozen=True)
class EvalCase:
    case_id: str
    agent: str
    prompt: str
    expected_trajectory: tuple[ExpectedToolCall, ...] = ()
    trajectory_mode: str = "exact"
    min_trajectory_score: float = 1.0
    expected_verdict: str = "PASS"
    expected_final: dict[str, Any] = field(default_factory=dict)
    max_steps: Optional[int] = None
    lease_scopes: Optional[tuple[str, ...]] = None
    grant_ref: Optional[str] = None
    budget: Optional[Budget] = None
    scripted_replies: Optional[tuple[str, ...]] = None
    mock_capabilities: dict[str, dict[str, Any]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.case_id, str) or not CASE_ID_RE.match(self.case_id):
            raise ValidationError("eval case_id must match ^[a-z0-9][a-z0-9_-]{1,63}$")
        if not isinstance(self.agent, str) or not self.agent.strip():
            raise ValidationError("eval case agent must be non-empty")
        if not isinstance(self.prompt, str) or not self.prompt.strip() or len(self.prompt) > MAX_PROMPT_CHARS:
            raise ValidationError("eval case prompt must be a non-empty string <= 12000 chars")
        if self.trajectory_mode not in TRAJECTORY_MODES:
            raise ValidationError(f"trajectory_mode must be one of {', '.join(TRAJECTORY_MODES)}")
        if not isinstance(self.min_trajectory_score, (int, float)) or not 0.0 <= float(self.min_trajectory_score) <= 1.0:
            raise ValidationError("min_trajectory_score must be between 0.0 and 1.0")
        if self.expected_verdict not in PROOF_VERDICTS:
            raise ValidationError(f"expected_verdict must be one of {', '.join(PROOF_VERDICTS)}")
        if self.max_steps is not None and (isinstance(self.max_steps, bool) or not isinstance(self.max_steps, int) or self.max_steps < 1):
            raise ValidationError("max_steps must be a positive integer")
        if self.lease_scopes is not None:
            for scope in self.lease_scopes:
                if not isinstance(scope, str) or not CAP_ID.match(scope):
                    raise ValidationError(f"lease_scopes item {scope!r} must be an exact capability id")
        _only_keys(self.expected_final, {"contains", "not_contains", "regex"}, "expected_final")
        if self.expected_final.get("regex") is not None:
            try:
                re.compile(str(self.expected_final["regex"]))
            except re.error as exc:
                raise ValidationError(f"expected_final.regex invalid: {exc}") from exc

    @classmethod
    def from_dict(cls, data: Any) -> EvalCase:
        if not isinstance(data, Mapping):
            raise ValidationError("eval case must be an object")
        allowed = {
            "case_id",
            "agent",
            "prompt",
            "expected_trajectory",
            "trajectory_mode",
            "min_trajectory_score",
            "expected_verdict",
            "expected_final",
            "max_steps",
            "lease_scopes",
            "grant_ref",
            "budget",
            "scripted_replies",
            "mock_capabilities",
        }
        _only_keys(data, allowed, "eval case")
        for req in ("case_id", "agent", "prompt"):
            if req not in data:
                raise ValidationError(f"eval case missing {req!r}")
        traj_raw = data.get("expected_trajectory") or []
        if not isinstance(traj_raw, list):
            raise ValidationError("expected_trajectory must be a list")
        replies_raw = data.get("scripted_replies")
        if replies_raw is not None:
            if not isinstance(replies_raw, list) or not replies_raw or not all(isinstance(r, str) for r in replies_raw):
                raise ValidationError("scripted_replies must be a non-empty list of strings")
        mocks_raw = data.get("mock_capabilities") or {}
        if not isinstance(mocks_raw, Mapping) or not all(isinstance(v, Mapping) for v in mocks_raw.values()):
            raise ValidationError("mock_capabilities must map capability ids to JSON objects")
        scopes_raw = data.get("lease_scopes")
        if scopes_raw is not None and not isinstance(scopes_raw, list):
            raise ValidationError("lease_scopes must be a list")
        final_raw = data.get("expected_final") or {}
        if not isinstance(final_raw, Mapping):
            raise ValidationError("expected_final must be an object")
        budget = Budget.from_dict(data["budget"]) if data.get("budget") is not None else None
        return cls(
            case_id=data["case_id"],
            agent=data["agent"],
            prompt=data["prompt"],
            expected_trajectory=tuple(ExpectedToolCall.from_dict(item) for item in traj_raw),
            trajectory_mode=data.get("trajectory_mode", "exact"),
            min_trajectory_score=float(data.get("min_trajectory_score", 1.0)),
            expected_verdict=data.get("expected_verdict", "PASS"),
            expected_final=dict(final_raw),
            max_steps=data.get("max_steps"),
            lease_scopes=tuple(scopes_raw) if scopes_raw is not None else None,
            grant_ref=data.get("grant_ref"),
            budget=budget,
            scripted_replies=tuple(replies_raw) if replies_raw is not None else None,
            mock_capabilities={str(k): dict(v) for k, v in mocks_raw.items()},
        )


@dataclass(frozen=True)
class EvalSet:
    name: str
    version: int
    cases: tuple[EvalCase, ...]
    description: str = ""
    min_trajectory_score: float = 1.0
    min_pass_rate: float = 1.0

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValidationError("evalset.name must be non-empty")
        if self.version != 1:
            raise ValidationError("evalset.version must be 1")
        if not self.cases:
            raise ValidationError("evalset.cases must contain at least one case")
        seen: set[str] = set()
        for case in self.cases:
            if case.case_id in seen:
                raise ValidationError(f"duplicate case_id {case.case_id!r}")
            seen.add(case.case_id)
        for val, label in ((self.min_trajectory_score, "min_trajectory_score"), (self.min_pass_rate, "min_pass_rate")):
            if not isinstance(val, (int, float)) or not 0.0 <= float(val) <= 1.0:
                raise ValidationError(f"{label} must be between 0.0 and 1.0")

    @classmethod
    def from_dict(cls, data: Any) -> EvalSet:
        if not isinstance(data, Mapping):
            raise ValidationError("evalset must be an object")
        _only_keys(data, {"name", "version", "description", "thresholds", "cases"}, "evalset")
        for req in ("name", "version", "cases"):
            if req not in data:
                raise ValidationError(f"evalset missing {req!r}")
        cases_raw = data["cases"]
        if not isinstance(cases_raw, list):
            raise ValidationError("evalset.cases must be a list")
        thresholds = data.get("thresholds") or {}
        if not isinstance(thresholds, Mapping):
            raise ValidationError("evalset.thresholds must be an object")
        _only_keys(thresholds, {"min_trajectory_score", "min_pass_rate"}, "evalset.thresholds")
        return cls(
            name=data["name"],
            version=data["version"],
            description=str(data.get("description") or ""),
            cases=tuple(EvalCase.from_dict(item) for item in cases_raw),
            min_trajectory_score=float(thresholds.get("min_trajectory_score", 1.0)),
            min_pass_rate=float(thresholds.get("min_pass_rate", 1.0)),
        )


def load_evalset(path: str | Path) -> EvalSet:
    target = Path(path)
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValidationError(f"cannot load evalset {target}: {exc}") from exc
    return EvalSet.from_dict(raw)


def load_evalsets(path: str | Path) -> list[EvalSet]:
    target = Path(path)
    if target.is_file():
        return [load_evalset(target)]
    if not target.is_dir():
        raise ValidationError(f"eval path {target} does not exist")
    files = sorted(target.glob("*.evalset.json"))
    if not files:
        raise ValidationError(f"no *.evalset.json files found in {target}")
    return [load_evalset(f) for f in files]


class _ScriptedEvalModel:
    provider = "eval-scripted"
    cost_per_call_usd = 0.0

    def __init__(self, replies: Sequence[str]) -> None:
        self._replies = tuple(replies)
        self._calls = 0

    def complete(self, system: str, messages: list[dict[str, str]]) -> ModelReply:
        idx = min(self._calls, len(self._replies) - 1)
        self._calls += 1
        return ModelReply(self._replies[idx], Answered("eval-scripted", "eval-scripted", "eval-scripted-v1", True))


class _MockEvalBroker:
    provider = "eval-mock-gate"

    def __init__(self, payloads: Mapping[str, dict[str, Any]]) -> None:
        self._payloads = dict(payloads)
        self.calls: list[dict[str, Any]] = []

    def invoke(
        self,
        capability: str,
        params: Mapping[str, Any],
        lease: Optional[Lease],
        *,
        run_id: str,
        step: int,
        tier: Optional[int],
        context: Optional[Mapping[str, Any]] = None,
    ) -> Envelope:
        self.calls.append({"capability": capability, "params": dict(params)})
        if lease is None or not lease.permits(capability):
            return Envelope(
                run_id=run_id,
                step=step,
                kind="cap",
                verdict=GATED,
                ok=False,
                capability=capability,
                tier=tier,
                needs=f"lease scope {capability}",
                how="mint a Lease covering this capability",
            )
        lease.consume()
        raw_payload = self._payloads.get(capability, {"ok": True, "capability": capability})
        cleaned, redacted = redact_value(dict(raw_payload))
        return Envelope(
            run_id=run_id,
            step=step,
            kind="cap",
            verdict=ALLOWED,
            ok=True,
            capability=capability,
            tier=tier,
            redacted=redacted,
            audit_id=f"eval-audit-{step}",
            data=cleaned,
        )


@dataclass(frozen=True)
class CaseResult:
    case_id: str
    agent: str
    passed: bool
    trajectory_score: float
    verdict: str
    expected_verdict: str
    steps_count: int
    proof_verified: bool
    actual_trajectory: list[dict[str, Any]]
    failures: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "agent": self.agent,
            "passed": self.passed,
            "trajectory_score": self.trajectory_score,
            "verdict": self.verdict,
            "expected_verdict": self.expected_verdict,
            "steps_count": self.steps_count,
            "proof_verified": self.proof_verified,
            "actual_trajectory": self.actual_trajectory,
            "failures": self.failures,
        }


@dataclass(frozen=True)
class EvalReport:
    name: str
    ok: bool
    total_cases: int
    passed_cases: int
    failed_cases: int
    pass_rate: float
    tool_trajectory_avg_score: float
    thresholds: dict[str, float]
    cases: list[CaseResult]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "name": self.name,
            "total_cases": self.total_cases,
            "passed_cases": self.passed_cases,
            "failed_cases": self.failed_cases,
            "pass_rate": self.pass_rate,
            "tool_trajectory_avg_score": self.tool_trajectory_avg_score,
            "thresholds": dict(self.thresholds),
            "cases": [c.to_dict() for c in self.cases],
        }


class EvalRunner:
    """Executes ``EvalSet`` definitions against ``Runner`` and computes trajectory + rubric scores."""

    def __init__(
        self,
        agents_dir: str | Path,
        *,
        state_dir: Optional[str | Path] = None,
        registry: Optional[CapabilityRegistry] = None,
        live_model_factory: Optional[Callable[[str], Model]] = None,
        live_broker: Optional[Broker] = None,
    ) -> None:
        self.agents_dir = Path(agents_dir)
        self.agents: dict[str, EchoAgent] = load_agents_dir(self.agents_dir) if self.agents_dir.is_dir() else {}
        self.ledger = Ledger(state_dir) if state_dir is not None else None
        self.registry = registry or CapabilityRegistry.builtin()
        self.live_model_factory = live_model_factory
        self.live_broker = live_broker

    def _resolve_agent(self, ref: str) -> EchoAgent:
        if ref in self.agents:
            return self.agents[ref]
        candidate = Path(ref)
        if not candidate.is_file():
            candidate = self.agents_dir / ref
        if candidate.is_file():
            return load_agent(candidate)
        raise ValidationError(f"unknown agent {ref!r} in eval case")

    def _extract_actual_trajectory(
        self, steps: Sequence[Envelope], recorded_broker_calls: Sequence[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        call_iter = iter(recorded_broker_calls)
        actual: list[dict[str, Any]] = []
        for env in steps:
            if env.kind != "cap":
                continue
            if env.capability is None and env.data.get("code") == "denied" and "malformed action" in str(env.data.get("error", "")):
                continue
            params: dict[str, Any] = {}
            if env.verdict == ALLOWED:
                matched = next(call_iter, None)
                if matched is not None:
                    params = dict(matched.get("params") or {})
            elif isinstance(env.data.get("params"), Mapping):
                params = dict(env.data["params"])
            actual.append({"capability": env.capability, "verdict": env.verdict, "params": params})
        return actual

    def _check_final_rubric(self, expected_final: Mapping[str, Any], final_text: str) -> list[str]:
        problems: list[str] = []
        for needle in expected_final.get("contains") or []:
            if str(needle) not in final_text:
                problems.append(f"final text missing required substring {needle!r}")
        for forbidden in expected_final.get("not_contains") or []:
            if str(forbidden) in final_text:
                problems.append(f"final text contains forbidden substring {forbidden!r}")
        pattern = expected_final.get("regex")
        if pattern is not None and not re.search(str(pattern), final_text):
            problems.append(f"final text did not match regex {pattern!r}")
        return problems

    def run_case(self, case: EvalCase) -> CaseResult:
        agent = self._resolve_agent(case.agent)
        run_id = new_id()
        scopes = case.lease_scopes if case.lease_scopes is not None else agent.capabilities
        lease = Lease.mint(
            run_id,
            scopes,
            ttl_s=agent.lane.budget.max_wall_s,
            max_uses=agent.lane.budget.max_calls,
            grant_ref=case.grant_ref,
        )

        mock_broker: Optional[_MockEvalBroker] = None
        if case.scripted_replies is not None and self.live_model_factory is None:
            model: Model = _ScriptedEvalModel(case.scripted_replies)
            mock_broker = _MockEvalBroker(case.mock_capabilities)
            broker: Broker = mock_broker
        else:
            if self.live_model_factory is None or self.live_broker is None:
                raise ValidationError(f"eval case {case.case_id!r} has no scripted_replies and live mode is not enabled")
            model = self.live_model_factory(agent.lane.model)
            broker = self.live_broker

        result = Runner(model, broker, self.registry, ledger=self.ledger).run(
            agent,
            case.prompt,
            lease,
            run_id=run_id,
            budget=case.budget,
        )

        failures: list[str] = []
        proof = result.proof
        proof_ok = bool(proof is not None and Proof.hash_events(result.steps) == proof.events_sha256)
        if not proof_ok:
            failures.append("proof missing or events_sha256 mismatch")

        verdict = proof.verdict if proof is not None else "FAIL"
        if verdict != case.expected_verdict:
            failures.append(f"expected verdict {case.expected_verdict}, got {verdict}")

        actual_traj = self._extract_actual_trajectory(result.steps, mock_broker.calls if mock_broker is not None else [])
        traj_score = tool_trajectory_score(case.expected_trajectory, actual_traj, mode=case.trajectory_mode)
        if traj_score < case.min_trajectory_score:
            failures.append(f"trajectory_score {traj_score:.3f} < {case.min_trajectory_score:.3f}")

        model_steps = sum(1 for env in result.steps if env.kind == "model")
        if case.max_steps is not None and model_steps > case.max_steps:
            failures.append(f"model steps {model_steps} exceeded max_steps {case.max_steps}")

        if case.expected_final:
            failures.extend(self._check_final_rubric(case.expected_final, result.final_text or ""))

        return CaseResult(
            case_id=case.case_id,
            agent=agent.name,
            passed=not failures,
            trajectory_score=traj_score,
            verdict=verdict,
            expected_verdict=case.expected_verdict,
            steps_count=model_steps,
            proof_verified=proof_ok,
            actual_trajectory=actual_traj,
            failures=failures,
        )

    def evaluate(
        self,
        evalset: EvalSet,
        *,
        min_trajectory_score: Optional[float] = None,
        min_pass_rate: Optional[float] = None,
    ) -> EvalReport:
        results = [self.run_case(case) for case in evalset.cases]
        total = len(results)
        passed = sum(1 for r in results if r.passed)
        pass_rate = round(passed / total, 6) if total else 0.0
        avg_traj = round(sum(r.trajectory_score for r in results) / total, 6) if total else 0.0
        req_traj = evalset.min_trajectory_score if min_trajectory_score is None else float(min_trajectory_score)
        req_pass = evalset.min_pass_rate if min_pass_rate is None else float(min_pass_rate)
        ok = passed == total and pass_rate >= req_pass and avg_traj >= req_traj
        return EvalReport(
            name=evalset.name,
            ok=ok,
            total_cases=total,
            passed_cases=passed,
            failed_cases=total - passed,
            pass_rate=pass_rate,
            tool_trajectory_avg_score=avg_traj,
            thresholds={"min_trajectory_score": req_traj, "min_pass_rate": req_pass},
            cases=results,
        )
