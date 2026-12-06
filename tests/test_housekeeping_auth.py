"""SQLite WAL checkpointing and the optional bearer token on the loopback service."""

from __future__ import annotations

import importlib.util
import json
import sqlite3
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from echo_adk.api.server import BackgroundServer, api_token, make_server
from echo_adk.api.service import AdkService
from echo_adk.api.store import Store
from echo_adk.core.types import ValidationError, new_id, now_iso
from tests.conftest import wait_for
from tests.fakes import FakeBroker, ScriptedModel, final_action

BRIDGE = Path(__file__).resolve().parents[1] / "plugins" / "shared" / "echo_adk_bridge.py"
TOKEN = "t0ken-for-tests-only-0123456789abcdef"


def run_doc(n: int) -> dict:
    return {"run_id": new_id(), "agent": "a", "status": "done", "started_at": now_iso(), "steps": [{"n": n, "pad": "x" * 2000}]}


@pytest.fixture
def service(agents_copy, tmp_path):
    svc = AdkService(
        agents_copy,
        tmp_path / "state",
        model_factory=lambda _id: ScriptedModel([final_action("ok")]),
        broker=FakeBroker(),
        start_scheduler=False,
    )
    yield svc
    svc.close()


# ----------------------------------------------------------------------------- WAL


def test_checkpoint_empties_the_wal_and_the_database_file_holds_the_rows(tmp_path):
    store = Store(tmp_path)
    for n in range(40):
        store.put_run(run_doc(n))
    assert store.wal_bytes() > 0  # recent writes live only in the -wal file until a checkpoint
    result = store.checkpoint()
    assert result["busy"] == 0 and store.wal_bytes() == 0
    # read the main file alone, as a backup tool that copies only echo-adk.sqlite3 would
    copy = tmp_path / "copy.sqlite3"
    copy.write_bytes(store.path.read_bytes())
    assert sqlite3.connect(str(copy)).execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 40
    store.close()


def test_close_leaves_no_wal_content_behind(tmp_path):
    store = Store(tmp_path)
    for n in range(10):
        store.put_run(run_doc(n))
    store.close()
    assert store.wal_bytes() == 0
    assert sqlite3.connect(str(store.path)).execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 10


def test_maintain_checkpoints_on_its_interval_only(service, monkeypatch):
    for n in range(20):
        service.store.put_run(run_doc(n))
    start = service._last_checkpoint
    assert service.wal_checkpoint_s == 300.0
    assert service.maintain(now=start + 299) is None and service.store.wal_bytes() > 0
    assert service.maintain(now=start + 301) == {"busy": 0, "wal_frames": 0, "checkpointed_frames": 0}
    assert service.store.wal_bytes() == 0
    assert service.maintain(now=start + 302) is None  # the timer restarted
    service.wal_checkpoint_s = 0.0
    assert service.maintain(now=start + 10_000) is None  # 0 turns the timer off


def test_checkpoint_interval_comes_from_the_environment(agents_copy, tmp_path, monkeypatch):
    for raw, expected in (("60", 60.0), ("0", 0.0), ("1", 5.0), ("junk", 300.0)):
        monkeypatch.setenv("ECHO_ADK_WAL_CHECKPOINT_S", raw)
        svc = AdkService(agents_copy, tmp_path / raw, model_factory=lambda _id: ScriptedModel([final_action("ok")]), start_scheduler=False)
        try:
            assert svc.wal_checkpoint_s == expected
        finally:
            svc.close()


def test_scheduler_loop_runs_maintenance(agents_copy, tmp_path):
    svc = AdkService(
        agents_copy,
        tmp_path / "state",
        model_factory=lambda _id: ScriptedModel([final_action("ok")]),
        broker=FakeBroker(),
        start_scheduler=False,
        scheduler_tick_s=0.05,
    )
    try:
        calls = []
        svc.maintain = lambda: calls.append(1)
        svc.bots.start()
        wait_for(lambda: len(calls) >= 2)
    finally:
        svc.close()


# ----------------------------------------------------------------------------- bearer auth


def call(url: str, token: str | None = None, method: str = "GET", scheme: str = "Bearer") -> tuple[int, dict, dict]:
    request = urllib.request.Request(url, method=method, data=b"{}" if method == "POST" else None)
    if token is not None:
        request.add_header("Authorization", f"{scheme} {token}")
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, dict(response.headers), json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), json.loads(exc.read())


def test_auth_is_off_by_default(service, monkeypatch):
    monkeypatch.delenv("ECHO_ADK_API_TOKEN", raising=False)
    monkeypatch.delenv("ECHO_ADK_API_TOKEN_ENV", raising=False)
    assert api_token() is None
    with BackgroundServer(service) as api:
        assert call(f"{api}/agents")[0] == 200 and call(f"{api}/bots")[0] == 200


def test_with_a_token_every_route_but_health_needs_it(service, monkeypatch):
    monkeypatch.setenv("ECHO_ADK_API_TOKEN", TOKEN)
    with BackgroundServer(service) as api:
        assert call(f"{api}/health")[0] == 200  # identity and liveness stay open
        for path, method in (("/agents", "GET"), ("/bots", "GET"), ("/runs", "GET"), ("/runs", "POST"), ("/nope", "GET")):
            status, headers, body = call(f"{api}{path}", method=method)
            assert status == 401 and body["error"] == "gated" and body["needs"] == "Authorization: Bearer <token>"
            assert headers["WWW-Authenticate"].startswith("Bearer") and "ECHO_ADK_API_TOKEN" in body["how"]
            assert TOKEN not in json.dumps(body)
        assert call(f"{api}/agents", "wrong-token-wrong-token-wrong")[0] == 401
        assert call(f"{api}/agents", TOKEN[:-1])[0] == 401
        assert call(f"{api}/agents", TOKEN, scheme="Basic")[0] == 401
        assert call(f"{api}/agents", TOKEN)[0] == 200
        assert call(f"{api}/agents", TOKEN, scheme="bearer")[0] == 200  # the scheme is case-insensitive
        monkeypatch.delenv("ECHO_ADK_API_TOKEN")  # read per request: removing it turns auth off without a restart
        assert call(f"{api}/agents")[0] == 200


def test_token_variable_name_is_configurable_and_a_weak_token_is_a_configuration_error(service, monkeypatch):
    monkeypatch.setenv("ECHO_ADK_API_TOKEN_ENV", "MY_ADK_SECRET")
    monkeypatch.setenv("ECHO_ADK_API_TOKEN", TOKEN)  # ignored: another variable is named
    assert api_token() is None
    monkeypatch.setenv("MY_ADK_SECRET", TOKEN)
    assert api_token() == TOKEN
    with BackgroundServer(service) as api:
        status, _, body = call(f"{api}/agents")
        assert status == 401 and "MY_ADK_SECRET" in body["how"]
        assert call(f"{api}/agents", TOKEN)[0] == 200
    monkeypatch.setenv("MY_ADK_SECRET", "short")
    with pytest.raises(ValidationError, match="at least 24 characters"):
        make_server(service, "127.0.0.1", 0)
    monkeypatch.setenv("ECHO_ADK_API_TOKEN_ENV", "not a name")
    with pytest.raises(ValidationError):
        api_token()


def load_bridge(monkeypatch, base: str):
    monkeypatch.setenv("ECHO_ADK_BASE", base)
    spec = importlib.util.spec_from_file_location("echo_adk_bridge_auth_test", BRIDGE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_bridge_presents_the_token_to_loopback_only(service, monkeypatch):
    monkeypatch.setenv("ECHO_ADK_API_TOKEN", TOKEN)
    with BackgroundServer(service) as api:
        bridge = load_bridge(monkeypatch, api)
        reply = bridge.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "list_agents", "arguments": {}}})
        text = reply["result"]["content"][0]["text"]
        assert text.startswith("HTTP 200") and TOKEN not in text
        monkeypatch.delenv("ECHO_ADK_API_TOKEN")
        assert bridge.api_token_header() == {}
    monkeypatch.setenv("ECHO_ADK_API_TOKEN", TOKEN)
    assert load_bridge(monkeypatch, "http://192.0.2.10:8378").api_token_header() == {}  # never sent off the host
    assert load_bridge(monkeypatch, "http://127.0.0.1:8378").api_token_header() == {"Authorization": f"Bearer {TOKEN}"}
