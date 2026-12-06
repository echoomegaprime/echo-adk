"""Model lanes: probing, the monitor's cache, and what GET /health says about them."""

from __future__ import annotations

import json
import socket
import threading
import time

import pytest

from echo_adk.api.server import BackgroundServer
from echo_adk.api.service import AdkService
from echo_adk.cli import main
from echo_adk.core.lanes import (
    Lane,
    LaneMonitor,
    LaneStatus,
    LanesUnhealthy,
    check_lanes,
    lanes_from_config,
    monitor_from_config,
    probe_lane,
    tag_present,
)
from echo_adk.core.models import LoopbackModel, build_model, parse_models_config
from echo_adk.core.types import ValidationError
from tests.conftest import http, wait_for
from tests.fakes import FakeBroker, FakeHttpServer, ScriptedModel, final_action, openai_responder

TAG = "huihui_ai/Qwen3.8-abliterated:27b"


def dead_endpoint() -> str:
    """A loopback port nothing listens on."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{sock.getsockname()[1]}"


def service_with(lanes, agents_copy, tmp_path) -> AdkService:
    return AdkService(
        agents_copy,
        tmp_path / "state",
        model_factory=lambda _id: ScriptedModel([final_action("ok")]),
        broker=FakeBroker(),
        start_scheduler=False,
        lanes=lanes,
    )


def test_tag_present_is_exact_with_ollama_latest_default():
    assert tag_present(TAG, [TAG, "other:1"])
    assert not tag_present(TAG, ["huihui_ai/Qwen3.8-abliterated:9b"])
    assert tag_present("qwen", ["qwen:latest"]) and not tag_present("qwen:27b", ["qwen:latest"])


def test_probe_reports_reachable_tag_present_tag_missing_and_unreachable():
    with FakeHttpServer() as model:
        model.state["model_id"] = TAG
        good = probe_lane(Lane("default", model.url, TAG))
        assert good.ok and good.reachable and good.model_present and good.error is None and good.problem() is None
        assert model.requests[-1]["path"] == "/v1/models"
        missing = probe_lane(Lane("default", model.url, "some-other:tag"))
        assert missing.reachable is True and missing.model_present is False and not missing.ok
        assert "'some-other:tag' is not served" in missing.problem()
    gone = probe_lane(Lane("default", dead_endpoint(), TAG), timeout_s=0.5)
    assert gone.reachable is False and gone.model_present is False and "unreachable" in gone.problem()


def test_lane_refuses_non_loopback_and_credential_urls():
    for bad in ("http://10.0.0.5:11434", "http://user:pw@127.0.0.1:11434", "http://127.0.0.1:11434/v1"):
        with pytest.raises(ValidationError):
            Lane("default", bad, TAG)
    with pytest.raises(ValidationError):
        LaneMonitor([Lane("a", "http://127.0.0.1:1", TAG, "fallback")])
    with pytest.raises(ValidationError):
        LaneMonitor([])


def test_monitor_is_degraded_until_probed_and_never_does_io_on_read():
    calls = []

    def opener(request, timeout):
        calls.append(request.full_url)
        raise OSError("down")

    monitor = LaneMonitor([Lane("default", "http://127.0.0.1:11434", TAG)], opener=opener)
    snap = monitor.snapshot()
    assert snap["status"] == "degraded" and snap["lanes"][0]["reachable"] is None and calls == []
    assert monitor.problems() == ["default lane http://127.0.0.1:11434: not probed yet"]
    monitor.probe_now()
    assert len(calls) == 1 and monitor.snapshot()["lanes"][0]["reachable"] is False
    monitor.snapshot()
    monitor.statuses()
    assert len(calls) == 1


def test_health_reports_lanes_and_strict_health_returns_503_when_default_is_down(agents_copy, tmp_path):
    with FakeHttpServer() as model:
        model.state["model_id"] = TAG
        monitor = LaneMonitor([Lane("default", model.url, TAG)], timeout_s=1.0)
        monitor.probe_now()
        service = service_with(monitor, agents_copy, tmp_path)
        try:
            with BackgroundServer(service) as api:
                status, _, body = http("GET", f"{api}/health")
                assert status == 200 and body["ok"] is True and body["status"] == "ok" and body["lanes_monitored"] is True
                assert body["profile"] == "ECHO_ADK" and {"agents", "bots", "runs_active", "version", "service"} <= set(body)
                lane = body["lanes"][0]
                assert lane == {**lane, "name": "default", "role": "default", "endpoint": model.url, "model": TAG, "ok": True}
                assert set(body["recovery"]) == {
                    "at",
                    "runs_requeued",
                    "runs_completed",
                    "runs_interrupted",
                    "bots_reset",
                    "groups_resumed",
                }
                assert http("GET", f"{api}/health?strict=1")[0] == 200

                model.state["model_id"] = "c3po-code:gone"  # the tag was removed from the endpoint
                monitor.probe_now()
                status, _, body = http("GET", f"{api}/health")
                assert status == 200 and body["ok"] is True and body["status"] == "degraded"
                assert body["lanes"][0]["reachable"] is True and body["lanes"][0]["model_present"] is False
                status, headers, strict = http("GET", f"{api}/health?strict=1")
                assert status == 503 and headers["content-type"] == "application/json" and strict["status"] == "degraded"
        finally:
            service.close()


def test_health_says_degraded_when_the_endpoint_is_dead(agents_copy, tmp_path):
    monitor = LaneMonitor([Lane("default", dead_endpoint(), TAG)], timeout_s=0.5)
    monitor.probe_now()
    service = service_with(monitor, agents_copy, tmp_path)
    try:
        body = service.health()
        assert body["status"] == "degraded" and body["lanes"][0]["reachable"] is False and body["lanes"][0]["error"]
    finally:
        service.close()


def test_health_answers_at_once_while_a_probe_hangs(agents_copy, tmp_path):
    release = threading.Event()
    entered = threading.Event()

    def hanging(request, timeout):
        entered.set()
        release.wait(10)
        raise OSError("gave up")

    monitor = LaneMonitor([Lane("default", "http://127.0.0.1:11434", TAG)], opener=hanging)
    service = service_with(monitor, agents_copy, tmp_path)
    try:
        monitor.start()
        assert entered.wait(5)
        with BackgroundServer(service) as api:
            started = time.monotonic()
            status, _, body = http("GET", f"{api}/health", timeout=2.0)
            elapsed = time.monotonic() - started
        assert status == 200 and elapsed < 1.0
        assert body["status"] == "degraded" and body["lanes"][0]["reachable"] is None  # honest: not known yet
    finally:
        release.set()
        service.close()


def test_background_monitor_notices_a_lane_coming_back(agents_copy, tmp_path):
    with FakeHttpServer() as model:
        model.state["model_id"] = "not-it"
        monitor = LaneMonitor([Lane("default", model.url, TAG)], interval_s=1.0, timeout_s=1.0)
        monitor.start()
        try:
            wait_for(lambda: monitor.statuses()[0].reachable is True)
            assert monitor.snapshot()["status"] == "degraded"
            model.state["model_id"] = TAG
            wait_for(lambda: monitor.snapshot()["status"] == "ok", timeout=5.0)
        finally:
            monitor.stop()


def test_service_without_named_lanes_says_so(agents_copy, tmp_path):
    service = service_with(None, agents_copy, tmp_path)
    try:
        body = service.health()
        assert body["lanes_monitored"] is False and body["lanes"] == [] and body["status"] == "ok"
    finally:
        service.close()


def test_status_problem_lines():
    lane = Lane("default", "http://127.0.0.1:11434", TAG)
    assert LaneStatus(lane, True, True).problem() is None
    assert "unreachable (refused)" in LaneStatus(lane, False, False, error="refused").problem()


# ----------------------------------------------------------------------------- configuration (one place) and start-up check


@pytest.fixture
def clean_env(monkeypatch):
    for name in ("ECHO_ADK_MODEL_ENDPOINT", "ECHO_ADK_MODEL_NAME", "ECHO_ADK_MODEL_FALLBACKS", "ECHO_ADK_LANES_STRICT"):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def test_defaults_are_the_fleet_ollama_and_its_installed_tag(clean_env):
    config = parse_models_config(None)
    assert config["endpoint"] == "http://127.0.0.1:11434" and config["model"] == TAG
    assert config["fallbacks"] == [] and config["strict"] is False
    lanes = lanes_from_config(config)
    assert [(lane.name, lane.role) for lane in lanes] == [("default", "default")]
    assert isinstance(build_model("qwen-local"), LoopbackModel) and build_model("qwen-local").model == TAG


def test_environment_and_explicit_config_name_default_and_fallback_lanes(clean_env):
    clean_env.setenv("ECHO_ADK_MODEL_ENDPOINT", "http://127.0.0.1:11500/")
    clean_env.setenv("ECHO_ADK_MODEL_NAME", "qwen3:9b")
    clean_env.setenv("ECHO_ADK_MODEL_FALLBACKS", json.dumps([{"endpoint": "http://localhost:11434", "model": TAG}]))
    clean_env.setenv("ECHO_ADK_LANES_STRICT", "1")
    config = parse_models_config(None)
    assert config["endpoint"] == "http://127.0.0.1:11500" and config["model"] == "qwen3:9b" and config["strict"] is True
    assert config["fallbacks"] == [{"endpoint": "http://localhost:11434", "model": TAG}]
    assert [(lane.name, lane.role, lane.model) for lane in lanes_from_config(config)] == [
        ("default", "default", "qwen3:9b"),
        ("fallback-1", "fallback", TAG),
    ]
    explicit = parse_models_config({"endpoint": "http://127.0.0.1:11434", "fallbacks": [], "strict": False})
    assert explicit["endpoint"] == "http://127.0.0.1:11434" and explicit["fallbacks"] == [] and explicit["strict"] is False


@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        '{"endpoint": "http://127.0.0.1:1", "model": "m"}',
        '[{"endpoint": "http://10.1.2.3:11434", "model": "m"}]',
        '[{"endpoint": "http://127.0.0.1:11434"}]',
        '[{"endpoint": "http://127.0.0.1:11434", "model": "m", "api_key": "x"}]',
        '[{"endpoint": "http://127.0.0.1:11434", "model": "bad model name"}]',
        json.dumps([{"endpoint": "http://127.0.0.1:11434", "model": "m"}] * 5),
    ],
)
def test_bad_fallback_configuration_is_refused_with_a_clear_error(clean_env, raw):
    clean_env.setenv("ECHO_ADK_MODEL_FALLBACKS", raw)
    with pytest.raises(ValidationError, match="Invalid models configuration"):
        parse_models_config(None)


def test_bad_default_lane_configuration_is_refused(clean_env):
    clean_env.setenv("ECHO_ADK_MODEL_NAME", "two words")
    with pytest.raises(ValidationError, match="ECHO_ADK_MODEL_NAME"):
        parse_models_config(None)
    clean_env.delenv("ECHO_ADK_MODEL_NAME")
    clean_env.setenv("ECHO_ADK_MODEL_ENDPOINT", "http://forge-2:11434")
    with pytest.raises(ValidationError, match="loopback"):
        parse_models_config(None)
    with pytest.raises(ValidationError):
        parse_models_config({"strict": "yes"})


def test_start_up_check_lists_everything_that_is_unreachable_or_missing():
    with FakeHttpServer() as model:
        model.state["model_id"] = "other:tag"
        dead = dead_endpoint()
        monitor = LaneMonitor([Lane("default", dead, TAG), Lane("fallback-1", model.url, TAG, "fallback")], timeout_s=0.5)
        problems = check_lanes(monitor, strict=False)
        assert len(problems) == 2
        assert problems[0].startswith(f"default lane {dead}: unreachable")
        assert problems[1] == f"fallback-1 lane {model.url}: model tag {TAG!r} is not served there"
        with pytest.raises(LanesUnhealthy) as caught:
            check_lanes(monitor, strict=True)
        assert all(problem in str(caught.value) for problem in problems)

        model.state["model_id"] = TAG
        healthy_default = LaneMonitor([Lane("default", model.url, TAG), Lane("fallback-1", dead, TAG, "fallback")], timeout_s=0.5)
        assert len(check_lanes(healthy_default, strict=True)) == 1  # a dead fallback is reported, never fatal


def test_select_prefers_default_and_only_uses_a_fallback_known_to_be_healthy():
    default = Lane("default", "http://127.0.0.1:11434", TAG)
    spare = Lane("fallback-1", "http://127.0.0.1:11500", "qwen3:9b", "fallback")
    monitor = LaneMonitor([default, spare])
    assert monitor.select() == (default, None)  # nothing probed yet: the default is trusted
    monitor._status = {"default": LaneStatus(default, False, False, error="refused"), "fallback-1": LaneStatus(spare, True, True)}
    lane, reason = monitor.select()
    assert lane == spare and "unreachable (refused)" in reason
    monitor._status["fallback-1"] = LaneStatus(spare, True, False)
    assert monitor.select() == (default, None)  # no healthy stand-in: the run fails on the default, honestly
    monitor._status["default"] = LaneStatus(default, True, True)
    assert monitor.select() == (default, None)


def run_once(service: AdkService) -> dict:
    run_id = service.create_run({"agent": "forge-steward", "prompt": "how is forge?"})["run_id"]
    return wait_for(lambda: (lambda r: r if r["status"] in ("done", "failed", "gated") else None)(service.get_run(run_id)))


def stock_service(config, monitor, agents_copy, tmp_path) -> AdkService:
    return AdkService(agents_copy, tmp_path / "state", broker=FakeBroker(), start_scheduler=False, lanes=monitor, models_config=config)


def test_configured_fallback_lane_is_used_and_recorded_when_the_default_is_down(clean_env, agents_copy, tmp_path):
    with FakeHttpServer() as spare:
        spare.state.update({"model_id": "qwen3:9b", "responder": openai_responder([final_action("forge is healthy")])})
        config = parse_models_config(
            {"endpoint": dead_endpoint(), "model": TAG, "fallbacks": [{"endpoint": spare.url, "model": "qwen3:9b"}]}
        )
        monitor = monitor_from_config(config, timeout_s=0.5)
        check_lanes(monitor, strict=False)
        service = stock_service(config, monitor, agents_copy, tmp_path)
        try:
            health = service.health()
            assert health["status"] == "degraded"  # the default lane is down, and health says so even though runs work
            assert [lane["ok"] for lane in health["lanes"]] == [False, True]
            run = run_once(service)
            assert run["status"] == "done" and run["proof"]["verdict"] == "PASS"
            step = next(s for s in run["steps"] if s["kind"] == "model")
            assert step["data"]["answered"]["requested"] == "qwen3:9b"
            lane = step["data"]["lane"]
            assert lane["name"] == "fallback-1" and lane["instead_of"] == "default" and "unreachable" in lane["reason"]
        finally:
            service.close()


def test_without_a_fallback_list_a_dead_default_lane_fails_the_run_and_names_the_provider(clean_env, agents_copy, tmp_path):
    config = parse_models_config({"endpoint": dead_endpoint(), "model": TAG})
    monitor = monitor_from_config(config, timeout_s=0.5)
    check_lanes(monitor, strict=False)
    service = stock_service(config, monitor, agents_copy, tmp_path)
    try:
        run = run_once(service)
        assert run["status"] == "failed" and run["error"]["code"] == "unavailable" and run["error"]["provider"] == "qwen-local"
        assert "no fallback was used" in run["error"]["message"]
    finally:
        service.close()


def test_a_call_that_fails_mid_run_is_never_retried_on_another_lane(clean_env, agents_copy, tmp_path):
    with FakeHttpServer() as primary, FakeHttpServer() as spare:
        primary.state.update({"model_id": TAG, "status": 500, "payload": {"error": "boom"}})  # lists the tag, then fails the call
        spare.state.update({"model_id": "qwen3:9b", "responder": openai_responder([final_action("should never be asked")])})
        config = parse_models_config({"endpoint": primary.url, "model": TAG, "fallbacks": [{"endpoint": spare.url, "model": "qwen3:9b"}]})
        monitor = monitor_from_config(config, timeout_s=1.0)
        assert check_lanes(monitor, strict=True) == []
        service = stock_service(config, monitor, agents_copy, tmp_path)
        try:
            run = run_once(service)
            assert run["status"] == "failed" and run["error"]["code"] == "unavailable"
            assert [r["path"] for r in spare.requests] == ["/v1/models"]  # probed, never asked to complete
        finally:
            service.close()


def test_cli_lanes_and_strict_serve_report_what_is_wrong(clean_env, tmp_path, capsys):
    config = json.dumps({"endpoint": dead_endpoint(), "model": TAG})
    assert main(["--models-config", config, "lanes"]) == 1
    printed = json.loads(capsys.readouterr().out)
    assert printed["status"] == "degraded" and "unreachable" in printed["problems"][0]

    code = main(["--state-dir", str(tmp_path / "s"), "--models-config", config, "serve", "--port", "0", "--strict-lanes"])
    err = capsys.readouterr().err
    assert code == 2 and "model lanes are not usable" in err and "default lane" in err

    with FakeHttpServer() as model:
        model.state["model_id"] = TAG
        assert main(["--models-config", json.dumps({"endpoint": model.url, "model": TAG}), "lanes"]) == 0
