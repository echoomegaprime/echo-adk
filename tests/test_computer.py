"""The per-bot computer capability family (echo.adk.computer.*): binding to the run's bot, validation, paging."""

from __future__ import annotations

import pytest

from echo_adk.api.server import BackgroundServer
from echo_adk.api.service import AdkService
from echo_adk.core.computer import (
    BROWSER_FETCH,
    COMPUTER_CAPABILITY_IDS,
    EXEC,
    FS_READ,
    FS_WRITE,
    ComputerBackend,
    ComputerBroker,
    ComputerError,
    check_argv,
    check_path,
    check_url,
    load_backend,
    utf8_page,
)
from echo_adk.core.policy import CapabilityRegistry
from echo_adk.core.types import Lease, ValidationError, new_id
from tests.conftest import http, wait_for
from tests.fakes import FakeBroker, FakeComputerBackend, ScriptedModel, cap_action, final_action

BOT_A, BOT_B = "a" * 32, "b" * 32
ALL = sorted(COMPUTER_CAPABILITY_IDS)
WORKER = {
    "name": "lyra-test-worker",
    "role": "worker",
    "skills": [],
    "capabilities": [EXEC, FS_READ, FS_WRITE, BROWSER_FETCH, "echo.caps.search"],
    "lane": {"node": "forge", "model": "qwen-local", "budget": {"max_calls": 20, "max_cost_usd": 0, "max_wall_s": 300}},
    "max_steps": 8,
    "instruction": "Use your computer.",
}


def invoke(broker, capability, params, *, bot_id=BOT_A, lease=None, run_id=None, step=1):
    run = run_id or new_id()
    lease = lease or Lease.mint(run, ALL + ["echo.caps.search"], ttl_s=60, max_uses=50)
    context = {"bot_id": bot_id, "group_id": None}
    return broker.invoke(capability, params, lease, run_id=lease.run_id, step=step, tier=1, context=context), lease


@pytest.fixture
def backend():
    return FakeComputerBackend()


@pytest.fixture
def broker(backend):
    return ComputerBroker(FakeBroker(), backend)


# ----------------------------------------------------------------------------- the broker


def test_fake_backend_satisfies_the_protocol_and_an_incomplete_one_is_refused(backend):
    assert isinstance(backend, ComputerBackend)

    class NoFetch:
        def exec(self, *a, **k): ...
        def read_file(self, *a, **k): ...
        def write_file(self, *a, **k): ...

    with pytest.raises(ValidationError):
        ComputerBroker(FakeBroker(), NoFetch())


def test_write_exec_read_round_trip_stays_in_the_calling_bots_computer(broker, backend):
    written, _ = invoke(broker, FS_WRITE, {"path": "notes/todo.txt", "content": "ship it\n"})
    assert written.ok and written.verdict == "allowed" and written.data == {**written.data, "bytes_written": 8, "path": "notes/todo.txt"}
    ran, _ = invoke(broker, EXEC, {"argv": ["cat", "notes/todo.txt"]})
    assert ran.ok and ran.data["exit_code"] == 0 and ran.data["stdout"] == "ship it\n" and ran.data["stderr"] == ""
    read, _ = invoke(broker, FS_READ, {"path": "notes/todo.txt"})
    assert read.data == {**read.data, "content": "ship it\n", "eof": True, "size": 8, "next_offset": 8}
    assert {call[1] for call in backend.calls} == {BOT_A}

    other, _ = invoke(broker, FS_READ, {"path": "notes/todo.txt"}, bot_id=BOT_B)  # the same path in another bot's computer
    assert other.verdict == "allowed" and other.ok is False and "no such file" in other.data["error"]
    assert backend.calls[-1][:3] == ("read_file", BOT_B, "notes/todo.txt") and BOT_B not in backend.files.get(BOT_A, {})


def test_the_computer_comes_from_the_run_never_from_params(broker, backend):
    for params in ({"path": "x", "bot_id": BOT_B}, {"path": "x", "computer": BOT_B}, {"path": "x", "container": "echo-bot-b"}):
        env, lease = invoke(broker, FS_READ, params)
        assert env.verdict == "denied" and "chosen by the run" in env.data["error"] and lease.uses == 0
    assert backend.calls == []


@pytest.mark.parametrize("context", [None, {}, {"bot_id": None}, {"bot_id": "not-an-id"}, {"bot_id": "A" * 32}])
def test_a_run_that_is_not_a_bot_turn_has_no_computer(broker, backend, context):
    lease = Lease.mint(new_id(), ALL, ttl_s=60, max_uses=5)
    env = broker.invoke(EXEC, {"argv": ["echo", "hi"]}, lease, run_id=lease.run_id, step=1, tier=1, context=context)
    assert env.verdict == "denied" and "not a bot turn" in env.data["error"] and backend.calls == [] and lease.uses == 0


def test_lease_is_checked_before_anything_happens(broker, backend):
    narrow = Lease.mint(new_id(), [FS_READ], ttl_s=60, max_uses=1)
    env, _ = invoke(broker, EXEC, {"argv": ["echo", "hi"]}, lease=narrow)
    assert env.verdict == "gated" and env.needs == f"lease scope {EXEC}" and backend.calls == []
    backend.files[BOT_A] = {"f": b"x"}
    assert invoke(broker, FS_READ, {"path": "f"}, lease=narrow)[0].ok
    spent, _ = invoke(broker, FS_READ, {"path": "f"}, lease=narrow)
    assert spent.verdict == "gated" and spent.needs == "lease renewal" and len(backend.calls) == 1


@pytest.mark.parametrize(
    "capability, params",
    [
        (FS_READ, {"path": "/etc/passwd"}),
        (FS_READ, {"path": "../other-bot/secrets"}),
        (FS_READ, {"path": "a/../../b"}),
        (FS_READ, {"path": "~/.ssh/id_ed25519"}),
        (FS_READ, {"path": "a\\b"}),
        (FS_READ, {"path": "a\x00b"}),
        (FS_READ, {"path": ""}),
        (FS_READ, {"path": "f", "max_bytes": 10_000_000}),
        (FS_READ, {"path": "f", "offset": -1}),
        (FS_WRITE, {"path": ".echo/outputs/x", "content": "forged"}),
        (FS_WRITE, {"path": "f", "content": "x" * 60_001}),
        (FS_WRITE, {"path": "f", "content": "x", "append": "yes"}),
        (EXEC, {"argv": []}),
        (EXEC, {"argv": "rm -rf /"}),
        (EXEC, {"argv": ["echo", 7]}),
        (EXEC, {"argv": ["echo"], "cwd": "/"}),
        (EXEC, {"argv": ["echo"], "timeout_s": 100_000}),
        (BROWSER_FETCH, {"url": "http://127.0.0.1:8000/sdk/invoke"}),
        (BROWSER_FETCH, {"url": "http://localhost:11434/v1/models"}),
        (BROWSER_FETCH, {"url": "http://10.0.0.5/"}),
        (BROWSER_FETCH, {"url": "http://169.254.169.254/latest/meta-data"}),
        (BROWSER_FETCH, {"url": "http://[::1]/"}),
        (BROWSER_FETCH, {"url": "file:///etc/passwd"}),
        (BROWSER_FETCH, {"url": "https://user:pw@example.com/"}),
        (BROWSER_FETCH, {"url": "http://forge.local/"}),
    ],
)
def test_bad_requests_are_denied_before_the_backend_or_the_lease_is_touched(broker, backend, capability, params):
    env, lease = invoke(broker, capability, params)
    assert env.verdict == "denied" and env.ok is False and env.data["code"] == "invalid"
    assert backend.calls == [] and lease.uses == 0


def test_validators_accept_ordinary_requests():
    assert check_path("notes/a.txt") == "notes/a.txt"
    assert check_path("./a/b/") == "a/b" and check_argv(["python3", "-c", "print(1)"]) == ["python3", "-c", "print(1)"]
    assert check_url("https://example.com/a?b=1") == "https://example.com/a?b=1" and check_url("http://8.8.8.8/")
    with pytest.raises(ComputerError):
        check_path(".")


def test_large_output_is_stored_whole_and_can_be_paged_back_completely(broker, backend):
    env, lease = invoke(broker, EXEC, {"argv": ["lines", "3000"]})  # 36 000 characters of stdout
    full = "".join(f"line {n:06d}\n" for n in range(3000))
    data = env.data
    assert env.ok and data["stdout"] == full[:8000] and data["stdout_complete"] is False and data["stdout_bytes"] == len(full)
    assert data["stdout_path"] == f".echo/outputs/{lease.run_id}-1.stdout" and FS_READ in data["stdout_how"]
    assert "stderr_path" not in data and data["stderr"] == ""
    pieces, offset = [], 0
    while True:
        page, _ = invoke(broker, FS_READ, {"path": data["stdout_path"], "offset": offset, "max_bytes": 10_000}, lease=lease, step=2)
        pieces.append(page.data["content"])
        offset = page.data["next_offset"]
        if page.data["eof"]:
            break
        assert "more byte(s)" in page.data["how"]
    assert "".join(pieces) == full and len(pieces) == 4  # nothing was lost


def test_output_that_cannot_be_stored_is_returned_whole_not_cut(broker, backend):
    backend.refuse_reserved_writes = True
    env, _ = invoke(broker, EXEC, {"argv": ["lines", "3000"]})
    assert len(env.data["stdout"]) == 36_000 and "returned in full" in env.data["stdout_note"] and "stdout_path" not in env.data


def test_utf8_pages_never_split_a_character():
    data = ("é" * 10).encode("utf-8")  # 20 bytes, two per character
    first = utf8_page(data, 0, 5)
    assert first.content == "éé" and first.next_offset == 4 and first.size == 20
    rest = utf8_page(data, first.next_offset, 100)
    assert first.content + rest.content == "é" * 10 and rest.next_offset == 20


def test_exec_failure_timeout_and_missing_network_are_reported_not_raised(broker, backend):
    missing, _ = invoke(broker, EXEC, {"argv": ["nonesuch"]})
    assert missing.verdict == "allowed" and missing.ok is False and missing.data["exit_code"] == 127
    slow, _ = invoke(broker, EXEC, {"argv": ["sleep", "999"], "timeout_s": 2})
    assert slow.ok is False and slow.data["timed_out"] is True and "2 s" in slow.data["error"]
    offline, _ = invoke(broker, BROWSER_FETCH, {"url": "https://example.com/"})
    assert offline.verdict == "allowed" and offline.ok is False and offline.data["code"] == "unavailable"
    assert offline.data["provider"] == "echo-computer"


def test_fetch_returns_the_page_and_stores_a_long_body(broker, backend):
    backend.pages["https://example.com/"] = (200, "text/html", "<h1>hello</h1>")
    backend.pages["https://example.com/long"] = (200, "text/plain", "x" * 20_000)
    backend.pages["https://example.com/gone"] = (404, "text/plain", "not here")
    page, _ = invoke(broker, BROWSER_FETCH, {"url": "https://example.com/"})
    assert page.ok and page.data == {**page.data, "status": 200, "body": "<h1>hello</h1>", "final_url": "https://example.com/"}
    long, lease = invoke(broker, BROWSER_FETCH, {"url": "https://example.com/long"})
    assert long.data["body_complete"] is False and long.data["body_bytes"] == 20_000
    assert backend.files[BOT_A][f".echo/fetch/{lease.run_id}-1.body"] == b"x" * 20_000
    gone, _ = invoke(broker, BROWSER_FETCH, {"url": "https://example.com/gone"})
    assert gone.ok is False and gone.data["status"] == 404


def test_other_capabilities_pass_through_to_the_gate_broker(broker, backend):
    env, _ = invoke(broker, "echo.caps.search", {"q": "x"})
    assert env.ok and broker.inner.calls == [("echo.caps.search", {"q": "x"})] and backend.calls == []


def test_secrets_in_computer_output_are_redacted(broker, backend):
    backend.files[BOT_A] = {"env": b"API_KEY=sk-abcdefghijklmnopqrstuvwxyz0123456789\n"}
    env, _ = invoke(broker, FS_READ, {"path": "env"})
    assert "abcdefghijklmnopqrstuvwxyz" not in str(env.data) and env.redacted >= 1


def test_load_backend_from_module_factory_spec():
    assert isinstance(load_backend("tests.fakes:make_fake_computer_backend"), FakeComputerBackend)
    for bad in ("", "tests.fakes", "tests.fakes:nope", "no.such.module:f", "tests.fakes:ScriptedModel.x", "os:getcwd"):
        with pytest.raises(ValidationError):
            load_backend(bad)


# ----------------------------------------------------------------------------- through the service


def make_service(agents_copy, tmp_path, replies, backend):
    return AdkService(
        agents_copy,
        tmp_path / "state",
        model_factory=lambda _id: ScriptedModel(list(replies)),
        broker=FakeBroker(),
        start_scheduler=False,
        computer_backend=backend,
    )


def test_without_a_backend_the_family_does_not_exist(agents_copy, tmp_path):
    assert not COMPUTER_CAPABILITY_IDS & set(CapabilityRegistry.builtin().ids())
    service = make_service(agents_copy, tmp_path, [final_action("x")], None)
    try:
        assert EXEC not in service.registry
        with BackgroundServer(service) as api:
            status, _, error = http("POST", f"{api}/agents", WORKER)
            assert status == 400 and "not in the registry (default-deny)" in error["message"]
    finally:
        service.close()


def test_a_bot_does_a_task_on_its_own_computer_and_a_plain_run_cannot(agents_copy, tmp_path, backend):
    replies = [
        cap_action(FS_WRITE, path="report.txt", content="forge is healthy\n"),
        cap_action(EXEC, argv=["cat", "report.txt"]),
        final_action("wrote and checked report.txt"),
    ]
    service = make_service(agents_copy, tmp_path, replies, backend)
    try:
        with BackgroundServer(service) as api:
            assert http("POST", f"{api}/agents", WORKER)[0] == 201
            bot_id = http("POST", f"{api}/bots", {"name": "lyra-test-hands", "agent": "lyra-test-worker"})[2]["bot_id"]
            http("POST", f"{api}/bots/{bot_id}/resume", {"by": "echo", "reason": "computer family test"})
            run_id = http("POST", f"{api}/bots/{bot_id}/message", {"text": "write the report"})[2]["run_id"]
            assert service.bots.tick() == 1
            run = wait_for(lambda: (lambda r: r if r["status"] in ("done", "failed", "gated") else None)(service.get_run(run_id)))
            assert run["status"] == "done" and run["proof"]["verdict"] == "PASS"
            assert backend.files[bot_id]["report.txt"] == b"forge is healthy\n"
            assert [c[:2] for c in backend.calls] == [("write_file", bot_id), ("exec", bot_id)]
            assert [(r["capability"], r["status"]) for r in run["proof"]["receipts"]] == [(FS_WRITE, "ok"), (EXEC, "ok")]
            assert [a["cap"] for a in run["proof"]["actions"]] == [FS_WRITE, EXEC]

            plain = http("POST", f"{api}/runs", {"agent": "lyra-test-worker", "prompt": "write the report"})[2]["run_id"]
            refused = wait_for(lambda: (lambda r: r if r["status"] in ("done", "failed", "gated") else None)(service.get_run(plain)))
            assert (
                refused["status"] == "failed" and refused["error"]["code"] == "denied" and "not a bot turn" in refused["error"]["message"]
            )
            assert len(backend.calls) == 2  # the plain run never reached a computer

            wait_for(lambda: service.bots.get_bot(bot_id)["status"] == "idle")
            assert http("DELETE", f"{api}/bots/{bot_id}")[0] == 200
            assert backend.destroyed == [bot_id] and bot_id not in backend.files  # DELETE leaves no computer behind
    finally:
        service.close()


def test_a_backend_crash_fails_the_run_as_unavailable_and_names_the_provider(agents_copy, tmp_path, backend):
    backend.fail = RuntimeError("docker daemon went away")
    service = make_service(agents_copy, tmp_path, [cap_action(EXEC, argv=["echo", "hi"])], backend)
    try:
        with BackgroundServer(service) as api:
            http("POST", f"{api}/agents", WORKER)
            bot_id = http("POST", f"{api}/bots", {"name": "lyra-test-crash", "agent": "lyra-test-worker"})[2]["bot_id"]
            http("POST", f"{api}/bots/{bot_id}/resume", {})
            run_id = http("POST", f"{api}/bots/{bot_id}/message", {"text": "go"})[2]["run_id"]
            service.bots.tick()
            run = wait_for(lambda: (lambda r: r if r["status"] in ("done", "failed", "gated") else None)(service.get_run(run_id)))
            assert run["status"] == "failed" and run["error"]["code"] == "unavailable" and run["error"]["provider"] == "echo-computer"
            assert "docker daemon" not in str(run)  # the exception text stays in the service log
            assert run["proof"]["receipts"][0]["status"] == "unavailable"
    finally:
        service.close()


def test_a_bot_is_not_deleted_while_its_computer_cannot_be_removed(agents_copy, tmp_path, backend):
    backend.fail_destroy = OSError("device busy")
    service = make_service(agents_copy, tmp_path, [final_action("x")], backend)
    try:
        with BackgroundServer(service) as api:
            bot_id = http("POST", f"{api}/bots", {"name": "lyra-test-sticky", "agent": "forge-steward"})[2]["bot_id"]
            status, _, error = http("DELETE", f"{api}/bots/{bot_id}")
            assert status == 503 and error["error"] == "unavailable" and "was not deleted" in error["message"]
            assert http("GET", f"{api}/bots/{bot_id}")[0] == 200
            backend.fail_destroy = None
            assert http("DELETE", f"{api}/bots/{bot_id}")[0] == 200 and http("GET", f"{api}/bots/{bot_id}")[0] == 404
    finally:
        service.close()
