"""Run receipts: one per capability call that reached the broker, stored with the run and its Proof."""

from __future__ import annotations

import json
from datetime import datetime

import pytest

from echo_adk.adk.session import GovernedSession
from echo_adk.api.server import BackgroundServer
from echo_adk.api.service import AdkService
from echo_adk.api.store import Store
from echo_adk.core.broker import BrokerError, GateBroker
from echo_adk.core.ledger import Ledger
from echo_adk.core.runner import Runner
from echo_adk.core.types import Envelope, Lease, canonical_json, new_id, now_iso, sha256_hex
from tests.conftest import http, wait_for
from tests.fakes import FakeBroker, FakeHttpServer, ScriptedModel, cap_action, final_action

RECEIPT_KEYS = {
    "step",
    "capability",
    "tier",
    "request_sha256",
    "response_sha256",
    "status",
    "http_status",
    "started_at",
    "finished_at",
    "duration_ms",
    "audit_id",
    "gate_run_id",
}


def run_with(agent, lease, model, broker, registry, **kwargs):
    return Runner(model, broker, registry, **kwargs).run(agent, "find the grants doc", lease, run_id=lease.run_id)


def test_each_capability_call_gets_a_receipt_that_matches_the_stored_step(scout, registry, lease_for, tmp_path):
    model = ScriptedModel(
        [
            cap_action("echo.knowledge.search", query="esh grants"),
            cap_action("echo.knowledge.get", doc_id="esh-tiers-and-trust"),
            final_action("found it"),
        ]
    )
    seen: list[dict] = []
    lease = lease_for(scout)
    result = Runner(model, FakeBroker(), registry, ledger=Ledger(tmp_path)).run(
        scout, "find the grants doc", lease, run_id=lease.run_id, on_receipt=seen.append
    )
    receipts = result.proof.to_dict()["receipts"]
    assert result.proof.verdict == "PASS" and len(receipts) == 2 and seen == receipts
    cap_steps = [env for env in result.steps if env.kind == "cap"]
    for receipt, env in zip(receipts, cap_steps, strict=True):
        assert set(receipt) == RECEIPT_KEYS
        assert receipt["step"] == env.step and receipt["capability"] == env.capability and receipt["tier"] == 0
        assert receipt["status"] == "ok" and receipt["audit_id"] == env.audit_id
        assert receipt["response_sha256"] == sha256_hex(canonical_json(env.data))  # a stored step can be checked against it
        assert datetime.fromisoformat(receipt["started_at"]) <= datetime.fromisoformat(receipt["finished_at"])
    assert receipts[0]["request_sha256"] == sha256_hex(
        canonical_json({"capability": "echo.knowledge.search", "params": {"query": "esh grants"}})
    )
    assert receipts[0]["request_sha256"] != receipts[1]["request_sha256"]
    on_disk = json.loads((tmp_path / "proofs" / f"{lease.run_id}.json").read_text(encoding="utf-8"))
    assert on_disk["receipts"] == receipts  # the Proof file carries them too


def test_a_run_without_capability_calls_has_no_receipts(scout, registry, lease_for):
    result = run_with(scout, lease_for(scout), ScriptedModel([final_action("nothing to look up")]), FakeBroker(), registry)
    assert result.proof.receipts == ()


def test_a_call_refused_by_policy_never_reached_the_broker_and_has_no_receipt(scout, registry, lease_for):
    broker = FakeBroker()
    lease = lease_for(scout, scopes=["echo.knowledge.get"])  # search is not in the lease
    result = run_with(scout, lease, ScriptedModel([cap_action("echo.knowledge.search", query="x")]), broker, registry)
    assert result.status == "gated" and broker.calls == [] and result.proof.receipts == ()


def test_a_broker_failure_is_receipted_as_unavailable_with_no_response_hash(scout, registry, lease_for):
    broker = FakeBroker(fail=BrokerError("unavailable", "the Echo gate is unreachable or timed out", provider="echo-gate"))
    result = run_with(scout, lease_for(scout), ScriptedModel([cap_action("echo.knowledge.search", query="x")]), broker, registry)
    (receipt,) = result.proof.receipts
    assert result.status == "failed" and receipt["status"] == "unavailable"
    assert receipt["response_sha256"] is None and receipt["http_status"] is None and receipt["gate_run_id"] is None
    assert len(receipt["request_sha256"]) == 64


def test_a_gate_error_answer_is_receipted_as_error(scout, registry, lease_for):
    class Failing(FakeBroker):
        def invoke(self, capability, params, lease, *, run_id, step, tier, context=None):
            lease.consume()
            data = {"ok": False, "error": "upstream failed", "http_status": 502}
            return Envelope(run_id=run_id, step=step, kind="cap", verdict="allowed", ok=False, capability=capability, tier=tier, data=data)

    model = ScriptedModel([cap_action("echo.knowledge.search", query="x"), final_action("the gate reported a failure")])
    result = run_with(scout, lease_for(scout), model, Failing(), registry)
    (receipt,) = result.proof.receipts
    assert receipt["status"] == "error" and receipt["http_status"] == 502 and receipt["response_sha256"]


def test_request_hash_is_taken_after_redaction_so_a_secret_never_shapes_a_receipt(scout, registry, lease_for):
    secret = "Bearer abcdefghijklmnopqrstuvwxyz0123456789"
    model = ScriptedModel([cap_action("echo.knowledge.search", query=f"what is {secret}"), final_action("done")])
    result = run_with(scout, lease_for(scout), model, FakeBroker(), registry)
    (receipt,) = result.proof.receipts
    raw_hash = sha256_hex(canonical_json({"capability": "echo.knowledge.search", "params": {"query": f"what is {secret}"}}))
    assert receipt["request_sha256"] != raw_hash and "abcdefghijklmnopqrstuvwxyz" not in json.dumps(result.proof.to_dict())


def test_gate_run_id_and_http_status_come_from_the_gate_answer(monkeypatch, scout, registry, lease_for):
    monkeypatch.setenv("ECHO_ADK_GATE_KEY", "k" * 40)
    with FakeHttpServer() as gate:
        gate.state["payload"] = {"run_id": "3ec589ba-4d76-4364-81d0-26c835ae849e", "status": "ok", "result": {"hits": []}}
        gate.state["headers"] = {"X-Echo-Audit-Id": "gate-audit-77"}
        model = ScriptedModel([cap_action("echo.knowledge.search", query="x"), final_action("done")])
        result = run_with(scout, lease_for(scout), model, GateBroker(gate.url, timeout_s=5), registry)
    (receipt,) = result.proof.receipts
    assert receipt["gate_run_id"] == "3ec589ba-4d76-4364-81d0-26c835ae849e"
    assert receipt["http_status"] == 200 and receipt["audit_id"] == "gate-audit-77" and receipt["status"] == "ok"
    assert "k" * 40 not in json.dumps(result.to_dict())


@pytest.fixture
def service(agents_copy, tmp_path):
    svc = AdkService(
        agents_copy,
        tmp_path / "state",
        model_factory=lambda _id: ScriptedModel([cap_action("echo.caps.search", q="health"), final_action("two found")]),
        broker=FakeBroker(),
        start_scheduler=False,
    )
    yield svc
    svc.close()


def test_runs_api_returns_the_receipts_and_the_store_keeps_them(service):
    with BackgroundServer(service) as api:
        run_id = http("POST", f"{api}/runs", {"agent": "forge-steward", "prompt": "what can you call?"})[2]["run_id"]
        run = wait_for(lambda: (lambda r: r if r["status"] == "done" else None)(http("GET", f"{api}/runs/{run_id}")[2]))
    (receipt,) = run["proof"]["receipts"]
    assert set(receipt) == RECEIPT_KEYS and receipt["capability"] == "echo.caps.search" and receipt["step"] == 1
    cap_step = next(s for s in run["steps"] if s["kind"] == "cap")
    assert receipt["response_sha256"] == sha256_hex(canonical_json(cap_step["data"]))
    assert service.store.get_run(run_id)["receipts"] == [receipt]
    assert service.ledger.read_proof(run_id).to_dict()["receipts"] == [receipt]


def test_receipts_written_before_a_crash_are_in_the_proof_of_the_interrupted_run(agents_copy, tmp_path):
    state = tmp_path / "state"
    first = AdkService(
        agents_copy, state, model_factory=lambda _id: ScriptedModel([final_action("x")]), broker=FakeBroker(), start_scheduler=False
    )
    first.submit_run = lambda run_id: None
    run_id = first.create_run({"agent": "forge-steward", "prompt": "search"})["run_id"]
    first.close()
    store = Store(state)
    doc = store.get_run(run_id)
    step = Envelope(run_id=run_id, step=1, kind="cap", verdict="allowed", ok=True, capability="echo.caps.search", tier=0, data={"ok": True})
    kept = {"step": 1, "capability": "echo.caps.search", "status": "ok", "request_sha256": "a" * 64, "started_at": now_iso()}
    doc.update({"status": "running", "steps": [step.to_dict()], "receipts": [kept]})
    store.put_run(doc)
    store.close()
    second = AdkService(
        agents_copy, state, model_factory=lambda _id: ScriptedModel([final_action("x")]), broker=FakeBroker(), start_scheduler=False
    )
    try:
        run = second.get_run(run_id)
        assert run["status"] == "failed" and run["proof"]["receipts"] == [kept]
    finally:
        second.close()


def test_google_adk_session_proof_carries_receipts_too(scout, registry):
    lease = Lease.mint(new_id(), scout.capabilities, ttl_s=60, max_uses=5)
    session = GovernedSession(scout, broker=FakeBroker(), registry=registry, lease=lease)
    session.invoke(registry.get("echo.knowledge.search"), {"query": "esh"})
    (receipt,) = session.proof().to_dict()["receipts"]
    assert set(receipt) == RECEIPT_KEYS and receipt["status"] == "ok" and receipt["capability"] == "echo.knowledge.search"
