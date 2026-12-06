"""Model lanes: which loopback model endpoints the service depends on, and whether they answer.

A *lane* is one OpenAI-compatible loopback endpoint plus the model tag expected on it. The
:class:`LaneMonitor` probes every lane on its own thread (``GET /v1/models`` with a short timeout) and
keeps the last result; readers such as ``GET /health`` only ever read that cached result, so a dead or
hanging model endpoint can never make the health route slow.

A lane is healthy when the endpoint answers **and** lists the configured model tag. "Reachable but the
tag is missing" is reported as its own condition: it is what a run would fail on.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any, Optional

from .log import get_logger
from .models import LoopbackModel, ProviderUnavailable
from .types import ValidationError, now_iso

log = get_logger("lanes")

DEFAULT_PROBE_INTERVAL_S = 30.0
DEFAULT_PROBE_TIMEOUT_S = 2.0
ROLE_DEFAULT = "default"
ROLE_FALLBACK = "fallback"


@dataclass(frozen=True)
class Lane:
    """One model endpoint the service may use. ``endpoint`` and ``model`` are validated by :class:`LoopbackModel`."""

    name: str
    endpoint: str
    model: str
    role: str = ROLE_DEFAULT

    def __post_init__(self) -> None:
        if self.role not in (ROLE_DEFAULT, ROLE_FALLBACK):
            raise ValidationError("lane role must be default or fallback")
        LoopbackModel(self.endpoint, self.model)  # raises ValidationError on a non-loopback origin or a bad tag


@dataclass(frozen=True)
class LaneStatus:
    """The last probe of one lane. ``reachable`` and ``model_present`` are ``None`` until a probe has finished."""

    lane: Lane
    reachable: Optional[bool] = None
    model_present: Optional[bool] = None
    checked_at: Optional[str] = None
    latency_ms: Optional[int] = None
    error: Optional[str] = None

    @property
    def ok(self) -> bool:
        return self.reachable is True and self.model_present is True

    def problem(self) -> Optional[str]:
        """One line saying what is wrong with this lane, or ``None`` when it is healthy."""
        where = f"{self.lane.name} lane {self.lane.endpoint}"
        if self.reachable is None:
            return f"{where}: not probed yet"
        if not self.reachable:
            return f"{where}: unreachable ({self.error or 'no answer'})"
        if not self.model_present:
            return f"{where}: model tag {self.lane.model!r} is not served there"
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.lane.name,
            "role": self.lane.role,
            "endpoint": self.lane.endpoint,
            "model": self.lane.model,
            "reachable": self.reachable,
            "model_present": self.model_present,
            "ok": self.ok,
            "checked_at": self.checked_at,
            "latency_ms": self.latency_ms,
            "error": self.error,
        }


def tag_present(model: str, served: Iterable[str]) -> bool:
    """Exact tag match; a name configured without a tag also matches ``<name>:latest`` (Ollama's default tag)."""
    ids = set(served)
    return model in ids or (":" not in model and f"{model}:latest" in ids)


def probe_lane(
    lane: Lane,
    *,
    timeout_s: float = DEFAULT_PROBE_TIMEOUT_S,
    opener: Optional[Callable[..., Any]] = None,
    clock: Callable[[], float] = time.monotonic,
) -> LaneStatus:
    """Ask the lane's endpoint which models it serves. One GET, bounded by ``timeout_s``; never raises."""
    started = clock()
    try:
        served = LoopbackModel(lane.endpoint, lane.model, timeout_s=timeout_s, opener=opener).models()
    except ProviderUnavailable as exc:
        return LaneStatus(lane, False, False, now_iso(), int((clock() - started) * 1000), exc.detail)
    latency = int((clock() - started) * 1000)
    present = tag_present(lane.model, served)
    error = None if present else f"model tag not listed by the endpoint ({len(served)} model(s) served)"
    return LaneStatus(lane, True, present, now_iso(), latency, error)


class LaneMonitor:
    """Probes lanes in the background and serves the last result without doing any I/O."""

    def __init__(
        self,
        lanes: Iterable[Lane],
        *,
        interval_s: float = DEFAULT_PROBE_INTERVAL_S,
        timeout_s: float = DEFAULT_PROBE_TIMEOUT_S,
        opener: Optional[Callable[..., Any]] = None,
    ) -> None:
        self.lanes: tuple[Lane, ...] = tuple(lanes)
        if not self.lanes:
            raise ValidationError("at least one model lane is required")
        if [lane.role for lane in self.lanes].count(ROLE_DEFAULT) != 1 or self.lanes[0].role != ROLE_DEFAULT:
            raise ValidationError("the first lane must be the only default lane")
        if len({lane.name for lane in self.lanes}) != len(self.lanes):
            raise ValidationError("lane names must be unique")
        if not 0 < timeout_s <= 30 or not 1 <= interval_s <= 3600:
            raise ValidationError("lane probe timeout must be within (0, 30] s and the interval within [1, 3600] s")
        self.interval_s = float(interval_s)
        self.timeout_s = float(timeout_s)
        self._opener = opener
        self._lock = threading.Lock()
        self._status: dict[str, LaneStatus] = {lane.name: LaneStatus(lane) for lane in self.lanes}
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    @property
    def default(self) -> Lane:
        return self.lanes[0]

    def probe_now(self) -> list[LaneStatus]:
        """Probe every lane on the calling thread (start-up check, tests). Takes at most ``len(lanes) * timeout_s``."""
        results = []
        for lane in self.lanes:
            status = probe_lane(lane, timeout_s=self.timeout_s, opener=self._opener)
            with self._lock:
                previous = self._status[lane.name]
                self._status[lane.name] = status
            if previous.ok != status.ok or previous.reachable is None:
                emit = log.info if status.ok else log.warning
                emit("lane_probe", lane=lane.name, endpoint=lane.endpoint, model=lane.model, ok=status.ok, error=status.error)
            results.append(status)
        return results

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._loop, name="echo-adk-lanes", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=self.timeout_s * len(self.lanes) + 1)
            self._thread = None

    def _loop(self) -> None:
        while True:
            try:
                self.probe_now()
            except Exception:  # the monitor must outlive any single bad probe
                log.error("lane_probe_failed", exc_info=True)
            if self._stop.wait(self.interval_s):
                return

    def statuses(self) -> list[LaneStatus]:
        """The cached result for every lane, default first. No I/O."""
        with self._lock:
            return [self._status[lane.name] for lane in self.lanes]

    def status_of(self, name: str) -> LaneStatus:
        with self._lock:
            return self._status[name]

    def problems(self) -> list[str]:
        return [problem for status in self.statuses() if (problem := status.problem())]

    def snapshot(self) -> dict[str, Any]:
        """What ``GET /health`` reports: ``status`` is ``ok`` only when the default lane is healthy."""
        statuses = self.statuses()
        return {
            "status": "ok" if statuses[0].ok else "degraded",
            "lanes": [status.to_dict() for status in statuses],
        }
