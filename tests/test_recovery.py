"""Restart recovery: the state a dead process leaves behind is reconciled when the next one starts.

Each test builds the stranded state on disk (a run left ``running`` or ``queued``, a bot left
``running``), starts a second service on the same state directory and checks what it did.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from echo_adk.api.service import AdkService
from echo_adk.api.store import Store
from echo_adk.core.types import Envelope, now_iso
from tests.conftest import wait_for
from tests.fakes import FakeBroker, ScriptedModel, cap_action, final_action

TERMINAL = ("done", "failed", "gated")


class Bench:
    """Starts services on one state directory and counts model and broker calls across all of them."""

    def __init__(self, agents_dir, state_dir, replies=None):
        self.agents_dir, self.state_dir = agents_dir, state_dir
        self.replies = replies or [final_action("report: all green")]
        self.models: list[ScriptedModel] = []
        self.broker = FakeBroker()
        self.services: list[AdkService] = []

    def start(self, **kwargs) -> AdkService:
        def factory(model_id: str) -> ScriptedModel:
            model = ScriptedModel(list(self.replies))
            self.models.append(model)
            return model

        service = AdkService(self.agents_dir, self.state_dir, model_factory=factory, broker=self.broker, start_scheduler=False, **kwargs)
        self.services.append(service)
        return service

    @property
    def model_calls(self) -> int:
        return sum(m.calls for m in self.models)

    def close(self) -> None:
        for service in self.services:
            try:
                service.close()
            except Exception:
                pass


@pytest.fixture
def bench(agents_copy, tmp_path):
    b = Bench(agents_copy, tmp_path / "state")
    yield b
    b.close()


def model_step(run_id: str, step: int = 1) -> dict:
    return Envelope(run_id=run_id, step=step, kind="model", verdict="allowed", ok=True, data={"chars": 10, "cost_usd": 0.0}).to_dict()


def cap_step(run_id: str, step: int = 1) -> dict:
    return Envelope(
        run_id=run_id, step=step, kind="cap", verdict="allowed", ok=True, capability="echo.caps.search", tier=0, data={"ok": True}
    ).to_dict()


def final_step(run_id: str, text: str, step: int = 1) -> dict:
    return Envelope(run_id=run_id, step=step, kind="final", verdict="allowed", ok=True, data={"text": text}).to_dict()


def strand(bench: Bench, *, steps=(), in_flight=None, bot_fields=None):
    """Leave a bot turn exactly as a killed process would: bot ``running``, its run ``running``."""
    first = bench.start()
    bot_id = first.create_bot({"name": "lyra-test-recovery", "agent": "forge-steward"})["bot_id"]
    first.bots.resume(bot_id)
    run_id = first.message_bot(bot_id, {"text": "how is forge?"})["run_id"]
    first.close()  # nothing was dispatched, so nothing ran
    store = Store(bench.state_dir)
    run = store.get_run(run_id)
    run.update({"status": "running", "steps": [s(run_id) if callable(s) else s for s in steps], "in_flight": in_flight})
    store.put_run(run)
    bot = store.get_bot(bot_id)
    bot.update({"status": "running", "active_run_id": run_id, "last_dispatch_ts": 1.0, **(bot_fields or {})})
    store.put_bot(bot)
    store.close()
    return bot_id, run_id


def settled(service: AdkService, run_id: str) -> dict:
    return wait_for(lambda: (lambda r: r if r["status"] in TERMINAL else None)(service.get_run(run_id)))


def test_stuck_state_is_reproduced_without_recovery_rules(bench):
    """The audit's finding: a bot left ``running`` is never dispatched again by ``tick`` alone."""
    bot_id, run_id = strand(bench, steps=[model_step])
    store = Store(bench.state_dir)
    assert store.get_bot(bot_id)["status"] == "running" and store.get_run(run_id)["status"] == "running"
    store.close()
    second = bench.start()
    # recovery already ran in the constructor; undo its effect on the bot to show what tick alone does
    assert second.last_recovery["runs_requeued"] == [run_id]
    settled(second, run_id)
    bot = second.store.get_bot(bot_id)
    bot["status"] = "running"
    second.store.put_bot(bot)
    assert second.bots.tick() == 0  # tick only looks at idle bots: without recovery this bot is stranded for good


def test_run_interrupted_during_a_model_step_starts_again_exactly_once(bench):
    bot_id, run_id = strand(bench, steps=[model_step])
    (bench.state_dir / "ledger" / f"{run_id}.jsonl").write_text('{"interrupted":"attempt"}\n', encoding="utf-8")
    second = bench.start()
    run = settled(second, run_id)
    assert run["status"] == "done" and run["proof"]["verdict"] == "PASS"
    assert bench.model_calls == 1 and bench.broker.calls == []
    note = run["interruptions"][0]
    assert note["requeued"] is True and note["prior_status"] == "running" and note["steps_discarded"] == 1
    assert "boot" not in note and "no capability call had been made" in note["reason"]
    kept = bench.state_dir / "ledger" / note["ledger_kept_as"]
    assert kept.read_text(encoding="utf-8") == '{"interrupted":"attempt"}\n'  # the interrupted attempt is kept, not overwritten
    assert [e.kind for e in second.ledger.read(run_id)] == ["model", "final"]  # the ledger of the attempt that finished
    wait_for(lambda: second.bots.get_bot(bot_id)["status"] == "idle")
    messages = second.bot_messages(bot_id, None, 50)["messages"]
    assert [m["role"] for m in messages] == ["user", "bot"] and messages[-1]["text"] == "report: all green"
    assert second.store.get_bot(bot_id)["active_run_id"] is None


def test_capability_call_in_flight_is_never_made_again(bench):
    bot_id, run_id = strand(bench, steps=[model_step], in_flight={"step": 1, "capability": "echo.caps.search", "at": now_iso()})
    second = bench.start()
    run = second.get_run(run_id)  # closed synchronously during start
    assert run["status"] == "failed" and run["error"]["code"] == "unavailable"
    assert run["error"]["message"].startswith("interrupted: ") and "echo.caps.search" in run["error"]["message"]
    assert run["proof"]["verdict"] == "FAIL" and run["interruptions"][0]["requeued"] is False
    assert bench.model_calls == 0 and bench.broker.calls == []
    assert second.last_recovery["runs_interrupted"] == [run_id]
    bot = second.bots.get_bot(bot_id)
    assert bot["status"] == "idle" and bot["last_error"].startswith("unavailable: interrupted: ")  # not knocked into error
    last = second.bot_messages(bot_id, None, 50)["messages"][-1]
    assert last["role"] == "system" and "interrupted" in last["text"]
    assert second.bots.tick() == 0 and bench.model_calls == 0  # the answered message is not dispatched a second time


def test_recorded_capability_result_is_not_executed_twice(bench):
    bot_id, run_id = strand(bench, steps=[model_step, cap_step])
    second = bench.start()
    run = second.get_run(run_id)
    assert run["status"] == "failed" and "1 capability step(s)" in run["error"]["message"]
    assert len(run["steps"]) == 2 and run["spent"]["calls"] == 2  # the record of what did happen is kept
    assert [a["cap"] for a in run["proof"]["actions"]] == ["echo.caps.search"]
    assert bench.model_calls == 0 and bench.broker.calls == []


def test_run_that_had_reached_final_is_closed_from_its_record(bench):
    bot_id, run_id = strand(bench, steps=[model_step, lambda rid: final_step(rid, "forge is healthy", 1)])
    second = bench.start()
    run = second.get_run(run_id)
    assert run["status"] == "done" and run["proof"]["verdict"] == "PASS" and "error" not in run
    assert bench.model_calls == 0
    assert second.last_recovery["runs_completed"] == [run_id]
    memory = second.memory.read(f"bot:{bot_id}")
    assert [m["run_id"] for m in memory] == [run_id] and memory[0]["text"] == "forge is healthy"
    last = second.bot_messages(bot_id, None, 50)["messages"][-1]
    assert last["role"] == "bot" and last["text"] == "forge is healthy"
    assert second.bots.get_bot(bot_id)["status"] == "idle"


def test_pause_requested_before_the_crash_is_honoured(bench):
    bot_id, run_id = strand(bench, steps=[model_step, cap_step], bot_fields={"pause_requested": True})
    second = bench.start()
    assert second.bots.get_bot(bot_id)["status"] == "paused"


def test_bot_left_running_with_no_run_returns_to_idle(bench):
    first = bench.start()
    bot_id = first.create_bot({"name": "lyra-test-orphan", "agent": "forge-steward"})["bot_id"]
    first.close()
    store = Store(bench.state_dir)
    bot = store.get_bot(bot_id)
    bot["status"] = "running"  # state written before active_run_id existed
    store.put_bot(bot)
    store.close()
    second = bench.start()
    assert second.bots.get_bot(bot_id)["status"] == "idle" and second.last_recovery["bots_reset"] == [bot_id]


def test_queued_scheduled_turn_from_older_state_is_run(bench):
    first = bench.start()
    bot = first.create_bot({"name": "lyra-test-sched", "agent": "forge-steward", "schedule": {"every_s": 60}})
    bot_id = bot["bot_id"]
    record = first.store.get_bot(bot_id)
    run_id = first.queue_bot_run(record, first.bots._agent_for(record), "scheduled turn", message_id=None)
    record["status"] = "running"  # dispatched, never started, and no active_run_id on record
    first.store.put_bot(record)
    first.close()
    second = bench.start()
    assert settled(second, run_id)["status"] == "done" and bench.model_calls == 1
    wait_for(lambda: second.bots.get_bot(bot_id)["status"] == "idle")


def test_queued_run_with_an_expired_lease_gets_the_same_lease_again(bench):
    first = bench.start()
    first.submit_run = lambda run_id: None  # the process dies before a worker picks the run up
    run_id = first.create_run({"agent": "forge-steward", "prompt": "how is forge?"})["run_id"]
    first.close()
    store = Store(bench.state_dir)
    run = store.get_run(run_id)
    old = dict(run["lease"])
    run["lease"]["expires_at"] = now_iso(datetime.now(timezone.utc) - timedelta(hours=1))
    store.put_run(run)
    store.close()
    second = bench.start()
    done = settled(second, run_id)
    assert done["status"] == "done" and done["proof"]["verdict"] == "PASS"
    lease = second.store.get_run(run_id)["lease"]
    assert lease["lease_id"] != old["lease_id"] and lease["scopes"] == old["scopes"] and lease["max_uses"] == old["max_uses"]
    assert done["interruptions"][0]["lease_replaced"] == {"expired": old["lease_id"], "minted": lease["lease_id"]}


def test_a_run_that_keeps_dying_is_not_restarted_forever(bench):
    bot_id, run_id = strand(bench, steps=[model_step])
    store = Store(bench.state_dir)
    run = store.get_run(run_id)
    run["interruptions"] = [{"at": now_iso(), "boot": "a" * 32, "prior_status": "running", "requeued": True, "reason": "x"}] * 2
    store.put_run(run)
    store.close()
    second = bench.start()
    run = second.get_run(run_id)
    assert run["status"] == "failed" and "3 times" in run["error"]["message"] and len(run["interruptions"]) == 3
    assert bench.model_calls == 0


def test_recover_is_idempotent(bench):
    bot_id, run_id = strand(bench, steps=[model_step])
    second = bench.start()
    settled(second, run_id)
    wait_for(lambda: second.bots.get_bot(bot_id)["status"] == "idle")
    again = second.recover()
    assert {k: v for k, v in again.items() if k != "at"} == {
        "runs_requeued": [],
        "runs_completed": [],
        "runs_interrupted": [],
        "bots_reset": [],
        "groups_resumed": [],
    }
    assert bench.model_calls == 1 and len(second.get_run(run_id)["interruptions"]) == 1


def test_real_crash_between_intent_and_result_leaves_the_marker_recovery_needs(agents_copy, tmp_path):
    """Drive the real journalling path: the broker 'dies' mid-call (the worker thread is torn down)."""

    class Dying(FakeBroker):
        def invoke(self, capability, params, lease, **kwargs):
            self.calls.append((capability, dict(params)))
            raise SystemExit("process killed mid-call")

    state = tmp_path / "state"
    dying = Dying()
    first = AdkService(
        agents_copy,
        state,
        model_factory=lambda _id: ScriptedModel([cap_action("echo.caps.search", q="grants"), final_action("done")]),
        broker=dying,
        start_scheduler=False,
    )
    run_id = first.create_run({"agent": "forge-steward", "prompt": "search"})["run_id"]
    wait_for(lambda: dying.calls)
    wait_for(lambda: (first.store.get_run(run_id) or {}).get("in_flight"))
    stranded = first.store.get_run(run_id)
    assert stranded["status"] == "running" and stranded["in_flight"]["capability"] == "echo.caps.search"
    first.close()
    survivor = FakeBroker()
    second = AdkService(
        agents_copy, state, model_factory=lambda _id: ScriptedModel([final_action("x")]), broker=survivor, start_scheduler=False
    )
    try:
        run = second.get_run(run_id)
        assert run["status"] == "failed" and run["error"]["message"].startswith("interrupted: ")
        assert survivor.calls == [] and len(dying.calls) == 1  # one call went out in total, never a second
    finally:
        second.close()


def test_group_left_unfinished_resumes_at_the_first_silent_bot(bench):
    first = bench.start()
    first.submit_group = lambda group_id: None  # the process dies before the group worker runs
    a = first.create_bot({"name": "lyra-test-a", "agent": "forge-steward"})["bot_id"]
    b = first.create_bot({"name": "lyra-test-b", "agent": "forge-steward"})["bot_id"]
    created = first.create_group({"name": "lyra-test-pair", "bots": [a, b], "prompt": "compare notes"})
    group_id, (run_a, run_b) = created["group_id"], created["run_ids"]
    first.close()
    store = Store(bench.state_dir)
    done_a = store.get_run(run_a)
    done_a.update({"status": "done", "final_text": "a spoke", "finished_at": now_iso()})
    store.put_run(done_a)
    group = store.get_group(group_id)
    group.update({"status": "running", "messages": [{"bot_id": a, "text": "a spoke", "created_at": now_iso()}]})
    store.put_group(group)
    running_b = store.get_run(run_b)
    running_b.update({"status": "running", "steps": [model_step(run_b)]})
    store.put_run(running_b)
    store.close()
    second = bench.start()
    assert second.last_recovery["groups_resumed"] == [group_id]
    result = wait_for(lambda: (lambda g: g if g["status"] in ("done", "failed") else None)(second.bots.get_group(group_id)))
    assert result["status"] == "done" and [m["bot_id"] for m in result["messages"]] == [a, b]
    assert result["messages"][0]["text"] == "a spoke" and bench.model_calls == 1  # bot a did not take its turn twice


def test_delete_removes_the_kept_attempt_ledger_too(bench):
    bot_id, run_id = strand(bench, steps=[model_step])
    (bench.state_dir / "ledger" / f"{run_id}.jsonl").write_text("{}\n", encoding="utf-8")
    second = bench.start()
    settled(second, run_id)
    wait_for(lambda: second.bots.get_bot(bot_id)["status"] == "idle")
    assert len(second.ledger.files(run_id)) == 2
    second.bots.delete(bot_id)
    assert second.ledger.files(run_id) == [] and list((bench.state_dir / "ledger").iterdir()) == []
