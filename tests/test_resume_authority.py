"""Who may resume a bot (owner's ruling of 2026-12-05: the owner and the head seat), and the audit of every attempt."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from echo_adk.api.server import BackgroundServer
from echo_adk.api.service import AdkService
from echo_adk.bots.manager import NO_REASON, ResumeAuthority
from echo_adk.core.types import ValidationError
from tests.conftest import http
from tests.fakes import FakeBroker, ScriptedModel, final_action

BRIDGE = Path(__file__).resolve().parents[1] / "plugins" / "shared" / "echo_adk_bridge.py"


def make_service(agents_copy, tmp_path, authority=None) -> AdkService:
    return AdkService(
        agents_copy,
        tmp_path / "state",
        model_factory=lambda _id: ScriptedModel([final_action("ok")]),
        broker=FakeBroker(),
        start_scheduler=False,
        resume_authority=authority or ResumeAuthority(),
    )


@pytest.fixture
def service(agents_copy, tmp_path):
    svc = make_service(agents_copy, tmp_path)
    yield svc
    svc.close()


@pytest.fixture
def api(service):
    with BackgroundServer(service) as url:
        yield url


def new_bot(api: str) -> str:
    status, _, bot = http("POST", f"{api}/bots", {"name": "lyra-test-resume", "agent": "forge-steward"})
    assert status == 201 and bot["status"] == "paused"
    return bot["bot_id"]


def audit(api: str, bot_id: str) -> list[dict]:
    status, _, body = http("GET", f"{api}/bots/{bot_id}/audit")
    assert status == 200
    return body["audit"]


def test_default_authority_is_owner_plus_head_seat_echo(monkeypatch):
    monkeypatch.delenv("ECHO_ADK_HEAD_SEAT", raising=False)
    monkeypatch.delenv("ECHO_ADK_HEAD_SEAT_RESUME", raising=False)
    authority = ResumeAuthority.from_env()
    assert authority.to_dict() == {"owner": True, "head_seat": "echo", "head_seat_may_resume": True}
    assert authority.permits("owner") and authority.permits("echo") and not authority.permits("lyra")
    monkeypatch.setenv("ECHO_ADK_HEAD_SEAT", "lyra")
    assert ResumeAuthority.from_env().permits("lyra") and not ResumeAuthority.from_env().permits("echo")
    monkeypatch.setenv("ECHO_ADK_HEAD_SEAT_RESUME", "0")
    off = ResumeAuthority.from_env()
    assert off.permits("owner") and not off.permits("lyra")
    for bad in ("owner", "Echo", "two words", ""):
        with pytest.raises(ValidationError):
            ResumeAuthority(bad)


def test_the_original_contract_call_still_resumes_as_the_owner(api):
    bot_id = new_bot(api)
    status, _, bot = http("POST", f"{api}/bots/{bot_id}/resume", {})
    assert status == 200 and bot["status"] == "idle"
    (record,) = audit(api, bot_id)
    assert record == {**record, "action": "resume", "by": "owner", "reason": NO_REASON, "allowed": True, "from": "paused", "to": "idle"}
    assert record["at"]


def test_head_seat_resumes_with_a_reason_and_is_audited(api):
    bot_id = new_bot(api)
    status, _, bot = http("POST", f"{api}/bots/{bot_id}/resume", {"by": "echo", "reason": "nightly  fleet check\nis due"})
    assert status == 200 and bot["status"] == "idle"
    (record,) = audit(api, bot_id)
    assert record["by"] == "echo" and record["reason"] == "nightly fleet check is due" and record["allowed"] is True


def test_head_seat_must_say_why(api):
    bot_id = new_bot(api)
    for body in ({"by": "echo"}, {"by": "echo", "reason": "   "}, {"by": "echo", "reason": "x" * 501}):
        status, _, error = http("POST", f"{api}/bots/{bot_id}/resume", body)
        assert status == 400 and error["error"] == "invalid" and "reason" in error["message"]
    assert http("GET", f"{api}/bots/{bot_id}")[2]["status"] == "paused" and audit(api, bot_id) == []


def test_any_other_seat_is_refused_and_the_attempt_is_recorded(api):
    bot_id = new_bot(api)
    status, _, error = http("POST", f"{api}/bots/{bot_id}/resume", {"by": "lyra", "reason": "wanted it running"})
    assert status == 403 and error["error"] == "gated" and error["needs"] == "resume authority"
    assert "owner or the head seat (echo)" in error["message"] and "recorded" in error["how"]
    assert http("GET", f"{api}/bots/{bot_id}")[2]["status"] == "paused"
    (record,) = audit(api, bot_id)
    assert record["by"] == "lyra" and record["allowed"] is False and record["from"] == record["to"] == "paused"
    assert record["reason"] == "wanted it running"


def test_malformed_resume_bodies_are_invalid(api):
    bot_id = new_bot(api)
    for body in ({"by": "Echo", "reason": "x"}, {"by": "two words", "reason": "x"}, {"by": 7, "reason": "x"}, {"who": "echo"}, []):
        status, _, error = http("POST", f"{api}/bots/{bot_id}/resume", body)
        assert status == 400 and error["error"] == "invalid"
    assert audit(api, bot_id) == []


def test_flag_off_withdraws_the_head_seat_but_never_the_owner(agents_copy, tmp_path):
    service = make_service(agents_copy, tmp_path, ResumeAuthority("echo", head_seat_may_resume=False))
    try:
        with BackgroundServer(service) as api:
            bot_id = new_bot(api)
            status, _, error = http("POST", f"{api}/bots/{bot_id}/resume", {"by": "echo", "reason": "try"})
            assert status == 403 and "only the owner may" in error["message"]
            assert http("POST", f"{api}/bots/{bot_id}/resume", {"by": "owner", "reason": "Bob said go"})[2]["status"] == "idle"
            assert [(r["by"], r["allowed"]) for r in audit(api, bot_id)] == [("echo", False), ("owner", True)]
    finally:
        service.close()


def test_resume_clears_error_and_a_resume_of_a_running_or_idle_bot_changes_nothing_but_is_recorded(service, api):
    bot_id = new_bot(api)
    bot = service.store.get_bot(bot_id)
    bot.update({"status": "error", "last_error": "unavailable: x"})
    service.store.put_bot(bot)
    resumed = http("POST", f"{api}/bots/{bot_id}/resume", {"by": "echo", "reason": "lane is back"})[2]
    assert resumed["status"] == "idle" and "last_error" not in resumed
    again = http("POST", f"{api}/bots/{bot_id}/resume", {"by": "echo", "reason": "double tap"})[2]
    assert again["status"] == "idle"
    assert [(r["from"], r["to"]) for r in audit(api, bot_id)] == [("error", "idle"), ("idle", "idle")]


def test_audit_route_limits_and_unknown_bot(api):
    bot_id = new_bot(api)
    for n in range(3):
        http("POST", f"{api}/bots/{bot_id}/resume", {"by": "echo", "reason": f"reason {n}"})
    status, _, body = http("GET", f"{api}/bots/{bot_id}/audit?limit=2")
    assert status == 200 and [r["reason"] for r in body["audit"]] == ["reason 1", "reason 2"]  # newest two, oldest first
    assert http("GET", f"{api}/bots/{'0' * 32}/audit")[0] == 404
    assert http("GET", f"{api}/bots/{bot_id}/audit?limit=0")[0] == 400


def test_delete_removes_the_audit_trail_with_the_bot(service, api, tmp_path):
    bot_id = new_bot(api)
    http("POST", f"{api}/bots/{bot_id}/resume", {"by": "echo", "reason": "a reason that must not outlive the bot"})
    assert http("DELETE", f"{api}/bots/{bot_id}")[0] == 200
    assert service.store.list_bot_audit(bot_id) == []
    leftovers = [p for p in (tmp_path / "state").rglob("*") if p.is_file() and b"must not outlive" in p.read_bytes()]
    assert leftovers == []


# ----------------------------------------------------------------------------- the shared MCP bridge


def load_bridge(monkeypatch, api: str, **env: str):
    for name in ("ECHO_ADK_PRINCIPAL", "ECHO_ADK_ALLOW_RESUME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ECHO_ADK_BASE", api)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    spec = importlib.util.spec_from_file_location("echo_adk_bridge_under_test", BRIDGE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def call(bridge, name: str, **arguments):
    reply = bridge.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}})
    return reply["result"]


def test_bridge_resumes_as_its_configured_principal_and_requires_a_reason(monkeypatch, api):
    bridge = load_bridge(monkeypatch, api, ECHO_ADK_PRINCIPAL="echo")
    bot_id = new_bot(api)
    schema = next(t for t in bridge.tool_list() if t["name"] == "resume_bot")["inputSchema"]
    assert schema["required"] == ["bot_id", "reason"] and "by" not in schema["properties"]  # the caller cannot name itself
    missing = call(bridge, "resume_bot", bot_id=bot_id)
    assert missing["isError"] and "missing argument" in missing["content"][0]["text"]
    done = call(bridge, "resume_bot", bot_id=bot_id, reason="Bob asked for the fleet check")
    assert not done["isError"] and '"status": "idle"' in done["content"][0]["text"]
    listed = json.loads(call(bridge, "bot_audit", bot_id=bot_id)["content"][0]["text"].split("\n", 1)[1])
    assert listed["audit"][-1]["by"] == "echo" and listed["audit"][-1]["reason"] == "Bob asked for the fleet check"


def test_bridge_for_another_seat_is_refused_by_the_service(monkeypatch, api):
    bridge = load_bridge(monkeypatch, api, ECHO_ADK_PRINCIPAL="lyra")
    bot_id = new_bot(api)
    refused = call(bridge, "resume_bot", bot_id=bot_id, reason="please")
    assert refused["isError"] and "HTTP 403" in refused["content"][0]["text"] and "gated" in refused["content"][0]["text"]
    assert audit(api, bot_id)[-1]["allowed"] is False


def test_bridge_without_a_principal_sends_nothing(monkeypatch, api):
    bridge = load_bridge(monkeypatch, api)
    bot_id = new_bot(api)
    refused = call(bridge, "resume_bot", bot_id=bot_id, reason="please")
    assert refused["isError"] and "Nothing was sent" in refused["content"][0]["text"]
    assert audit(api, bot_id) == [] and http("GET", f"{api}/bots/{bot_id}")[2]["status"] == "paused"


def test_owner_authorized_bridge_session_is_recorded_as_the_owner(monkeypatch, api):
    bridge = load_bridge(monkeypatch, api, ECHO_ADK_ALLOW_RESUME="1")
    bot_id = new_bot(api)
    assert not call(bridge, "resume_bot", bot_id=bot_id, reason="Bob said resume it")["isError"]
    (record,) = audit(api, bot_id)
    assert record["by"] == "owner" and record["reason"].endswith("Bob said resume it") and "ECHO_ADK_ALLOW_RESUME" in record["reason"]
