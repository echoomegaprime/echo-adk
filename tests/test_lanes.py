"""Model lanes: probing, the monitor's cache, and what GET /health says about them."""

from __future__ import annotations

import socket
import threading
import time

import pytest

from echo_adk.api.server import BackgroundServer
from echo_adk.api.service import AdkService
from echo_adk.core.lanes import Lane, LaneMonitor, LaneStatus, probe_lane, tag_present
from echo_adk.core.types import ValidationError
from tests.conftest import http, wait_for
from tests.fakes import FakeBroker, FakeHttpServer, ScriptedModel, final_action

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
