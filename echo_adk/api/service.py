"""The service behind the frozen ``echo-adk-api`` contract (docs/CONTRACT.md).

Transport-agnostic: :class:`AdkService` methods take parsed bodies and return the contract's JSON
shapes; :class:`ApiError` carries the HTTP status and error code. ``echo_adk.api.server`` maps HTTP to
these methods, ``tests/test_contract.py`` drives them over real loopback HTTP.
"""

from __future__ import annotations

import dataclasses
import json
import os
import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Optional

from .. import PROFILE, SERVICE_NAME, __version__
from ..agents import load_agents_dir
from ..bots.manager import BotError, BotManager, ResumeAuthority, ResumeRefused
from ..core.broker import Broker, GateBroker
from ..core.computer import ComputerBackend, ComputerBroker, register_computer_capabilities
from ..core.lanes import LaneMonitor, build_lane_model, monitor_from_config
from ..core.ledger import Ledger, MemoryStore
from ..core.log import get_logger
from ..core.models import Model, ProviderUnavailable, parse_models_config
from ..core.policy import CapabilityRegistry
from ..core.runner import STATUS_DONE, STATUS_FAILED, STATUS_QUEUED, STATUS_RUNNING, Runner
from ..core.types import (
    API_AGENT_NAME,
    BUDGET_CAPS,
    CAP_ID,
    MAX_PROMPT_CHARS,
    Budget,
    EchoAgent,
    Envelope,
    Lease,
    Proof,
    Spent,
    ValidationError,
    is_id,
    new_id,
    now_iso,
)
from .store import Store

log = get_logger("api")

DEFAULT_DAILY_CAP_USD = 200.0
MAX_LIST_RUNS = 50
MAX_LIST_MESSAGES = 200
# A run that was mid-model-step when the process died is started again at most this many times; a run
# that keeps taking the service down with it is failed instead of looping.
DEFAULT_WAL_CHECKPOINT_S = 300.0
MAX_RECOVERY_REQUEUES = 2
INTERRUPTED = "interrupted: "


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, **extra: Any) -> None:
        self.status = status
        self.code = code
        self.message = message
        self.extra = extra
        super().__init__(message)

    def to_dict(self) -> dict[str, Any]:
        body = {"error": self.code, "message": self.message}
        body.update(self.extra)
        return body


def _wal_checkpoint_interval() -> float:
    """Seconds between WAL checkpoints (``ECHO_ADK_WAL_CHECKPOINT_S``, default 300; 0 turns the timer off)."""
    raw = os.environ.get("ECHO_ADK_WAL_CHECKPOINT_S", "").strip()
    if not raw:
        return DEFAULT_WAL_CHECKPOINT_S
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_WAL_CHECKPOINT_S
    return 0.0 if value <= 0 else max(5.0, min(value, 86400.0))


def _daily_cap() -> float:
    raw = os.environ.get("ECHO_ADK_DAILY_CAP_USD", "").strip()
    if not raw:
        return DEFAULT_DAILY_CAP_USD
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_DAILY_CAP_USD
    return max(0.0, min(value, 10_000.0))


class AdkService:
    def __init__(
        self,
        agents_dir: str | Path,
        state_dir: str | Path,
        *,
        model_factory: Optional[Callable[[str], Model]] = None,
        broker: Optional[Broker] = None,
        registry: Optional[CapabilityRegistry] = None,
        workers: int = 4,
        daily_cap_usd: Optional[float] = None,
        start_scheduler: bool = True,
        scheduler_tick_s: float = 2.0,
        lanes: Optional[LaneMonitor] = None,
        models_config: Optional[Mapping[str, Any]] = None,
        resume_authority: Optional[ResumeAuthority] = None,
        computer_backend: Optional[ComputerBackend] = None,
    ) -> None:
        self.agents_dir = Path(agents_dir)
        self.state_dir = Path(state_dir)
        self.agents: dict[str, EchoAgent] = load_agents_dir(self.agents_dir)
        self.store = Store(self.state_dir)
        self.ledger = Ledger(self.state_dir)
        self.memory = MemoryStore(self.state_dir)
        self.registry = registry or self._default_registry()
        if model_factory is None:
            # The stock model path: one parsed config names the lanes, the monitor watches exactly the
            # endpoints a run will call, and each run's model is built for the lane the monitor selects.
            config = dict(models_config) if models_config is not None else parse_models_config(None)
            monitor = lanes if lanes is not None else monitor_from_config(config)
            lanes = monitor

            def model_factory(model_id: str) -> Model:
                return build_lane_model(model_id, config, monitor)

        self.lanes = lanes  # None only when a caller injects its own models and names no lanes
        self.model_factory = model_factory
        self._broker = broker
        # Per-bot computers exist only when a backend is injected: without one the echo.adk.computer.*
        # capabilities are not in the registry at all (default-deny).
        self.computer_backend = computer_backend
        if computer_backend is not None:
            register_computer_capabilities(self.registry)
        self.daily_cap_usd = _daily_cap() if daily_cap_usd is None else float(daily_cap_usd)
        self._executor = ThreadPoolExecutor(max_workers=max(1, workers), thread_name_prefix="echo-adk-run")
        self._stops: dict[str, threading.Event] = {}
        self._lock = threading.RLock()
        self.bots = BotManager(self, tick_s=scheduler_tick_s, resume_authority=resume_authority)
        self.wal_checkpoint_s = _wal_checkpoint_interval()
        self._last_checkpoint = time.monotonic()
        self._boot_id = new_id()  # marks the recovery notes written by this process
        self._recovered: set[str] = set()  # run and group ids this process has already taken back
        self.last_recovery: dict[str, Any] = self.recover()
        if start_scheduler:
            self.bots.start()
            if self.lanes is not None:
                self.lanes.start()
        log.info("service_ready", agents=len(self.agents), state_dir=str(self.state_dir), daily_cap_usd=self.daily_cap_usd)

    def _default_registry(self) -> CapabilityRegistry:
        registry = CapabilityRegistry.builtin()
        for candidate in (os.environ.get("ECHO_ADK_CAPS_FILE"), str(self.state_dir / "capabilities.json")):
            if candidate and Path(candidate).is_file():
                count = registry.load_json(candidate)
                log.info("capabilities_loaded", path=candidate, count=count)
        return registry

    @property
    def broker(self) -> Broker:
        if self._broker is None:
            self._broker = GateBroker()
        if self.computer_backend is not None and not isinstance(self._broker, ComputerBroker):
            self._broker = ComputerBroker(self._broker, self.computer_backend)
        return self._broker

    def close(self) -> None:
        self.bots.stop()
        if self.lanes is not None:
            self.lanes.stop()
        for event in list(self._stops.values()):
            event.set()
        self._executor.shutdown(wait=True, cancel_futures=True)
        self.store.close()

    # ------------------------------------------------------------------ housekeeping
    def maintain(self, now: Optional[float] = None) -> Optional[dict[str, int]]:
        """Periodic housekeeping, called from the scheduler loop: checkpoint the SQLite WAL when it is due.

        Returns the checkpoint counters when one ran, else ``None``."""
        current = time.monotonic() if now is None else now
        if self.wal_checkpoint_s <= 0 or current - self._last_checkpoint < self.wal_checkpoint_s:
            return None
        self._last_checkpoint = current
        before = self.store.wal_bytes()
        result = self.store.checkpoint()
        log.debug("wal_checkpoint", wal_bytes_before=before, wal_bytes_after=self.store.wal_bytes(), **result)
        return result

    # ------------------------------------------------------------------ restart recovery
    def recover(self) -> dict[str, Any]:
        """Reconcile what a previous process left behind. Runs once at start, before the scheduler.

        A run left ``queued`` never started: it stays queued and is submitted again. A run left
        ``running`` is judged by its step record, which is written after every step, and by the
        in-flight marker written before every capability call:

        * a ``final`` step is on record -> the run had finished; it is closed as ``done`` (PASS)
        * a capability step is on record, or a capability call was in flight -> it is **not** run
          again (the call may have had an effect); it is closed as ``failed`` with
          ``error.code = "unavailable"`` and a message starting ``interrupted:``
        * only model steps (or none) -> inference has no side effect, so the run starts again from
          the beginning; the interrupted attempt's ledger file is kept as ``.attempt-<n>.jsonl``

        Every case appends a record to the run's ``interruptions``. Bots left ``running`` follow
        their run: the dispatched turn is submitted again, or the bot returns to ``idle``
        (``paused`` if a pause had been requested). Groups left unfinished resume at the first
        turn that has no message yet. Calling this twice changes nothing the second time."""
        report: dict[str, Any] = {
            "at": now_iso(),
            "runs_requeued": [],
            "runs_completed": [],
            "runs_interrupted": [],
            "bots_reset": [],
            "groups_resumed": [],
        }
        resubmit: list[str] = []
        with self._lock:
            for doc in self.store.runs_with_status((STATUS_QUEUED, STATUS_RUNNING)):
                if doc["run_id"] in self._stops or self._recovery_noted(doc):
                    continue  # executing in this process, or already reconciled by it (idempotent)
                report[f"runs_{self._recover_run(doc)}"].append(doc["run_id"])
            groups = [g["group_id"] for g in self.store.list_groups() if g.get("status") in ("queued", "running")]
            for bot in self.store.list_bots():
                if bot.get("status") != "running" or bot.get("active_run_id") in self._recovered:
                    continue
                active = self._bot_dispatched_run(bot)
                if active is not None:
                    bot["active_run_id"] = active
                    resubmit.append(active)
                else:
                    bot["status"] = "paused" if bot.get("pause_requested") else "idle"
                    bot["pause_requested"] = False
                    bot["active_run_id"] = None
                    report["bots_reset"].append(bot["bot_id"])
                self.store.put_bot(bot)
            for doc in self.store.runs_with_status((STATUS_QUEUED,)):
                if not doc.get("bot_id") and not doc.get("group_id"):
                    resubmit.append(doc["run_id"])
        for run_id in dict.fromkeys(resubmit):
            if run_id not in self._recovered:
                self._recovered.add(run_id)
                self.submit_run(run_id)
        for group_id in groups:
            if group_id not in self._recovered:
                self._recovered.add(group_id)
                report["groups_resumed"].append(group_id)
                self.submit_group(group_id)
        counts = {key: len(value) for key, value in report.items() if isinstance(value, list)}
        if any(counts.values()):
            log.warning("recovered_after_restart", **counts)
        return report

    def _recovery_noted(self, doc: Mapping[str, Any]) -> bool:
        return any(note.get("boot") == self._boot_id for note in doc.get("interruptions") or [])

    def _bot_dispatched_run(self, bot: Mapping[str, Any]) -> Optional[str]:
        """The queued run a ``running`` bot was dispatched on, if it can still be run."""
        active = bot.get("active_run_id")
        run = self.store.get_run(active) if is_id(active) else None
        if run is not None and run["status"] == STATUS_QUEUED and not run.get("group_id"):
            return str(active)
        # State written before ``active_run_id`` existed: a queued scheduled turn has no inbox message
        # to bring it back, so it is the turn the bot was dispatched on.
        orphans = [
            r
            for r in self.store.list_runs(bot_id=bot["bot_id"], limit=100000)
            if r["status"] == STATUS_QUEUED and not r.get("group_id") and not r.get("message_id")
        ]
        return orphans[-1]["run_id"] if orphans else None

    def _recover_run(self, doc: dict[str, Any]) -> str:
        """Apply the rules of :meth:`recover` to one stranded run. Returns requeued|completed|interrupted."""
        run_id = doc["run_id"]
        prior = doc["status"]
        steps: list[dict[str, Any]] = list(doc.get("steps") or [])
        notes: list[dict[str, Any]] = list(doc.get("interruptions") or [])
        note: dict[str, Any] = {"at": now_iso(), "boot": self._boot_id, "prior_status": prior, "steps_recorded": len(steps)}

        def save(reason: str, requeued: bool) -> None:
            note.update({"reason": reason, "requeued": requeued})
            doc["interruptions"] = [*notes, note]
            self.store.put_run(doc)

        if prior == STATUS_QUEUED:
            self._refresh_lease(doc, note)
            save("the service restarted before the run started; it is still queued", True)
            return "requeued"
        spent = _spent_from_steps(steps)
        final = next((s for s in steps if s.get("kind") == "final"), None)
        if final is not None:
            save("the run had reached its final step before the service restarted; closed from the step record", False)
            envelopes = [Envelope.from_dict(s) for s in steps]
            lease_id = doc.get("lease", {}).get("lease_id") or "0" * 32
            proof = Proof.from_envelopes(run_id, lease_id, envelopes, "PASS", receipts=doc.get("receipts") or ())
            self.ledger.write_proof(proof)
            text = str((final.get("data") or {}).get("text") or "")
            scope = doc.get("memory_scope")
            if scope and all(entry.get("run_id") != run_id for entry in self.memory.read(scope, 1000)):
                self.memory.append(scope, {"run_id": run_id, "agent": doc["agent"], "prompt": doc["prompt"][:2000], "text": text[:8000]})
            self._finish(run_id, STATUS_DONE, steps=envelopes, proof=proof, spent=spent, final_text=text)
            return "completed"
        in_flight = doc.get("in_flight")
        cap_steps = [s for s in steps if s.get("kind") == "cap"]
        restarts = sum(1 for n in notes if n.get("prior_status") == STATUS_RUNNING and n.get("requeued"))
        refusal: Optional[str] = None
        if in_flight:
            refusal = (
                f"the service restarted while capability call {in_flight.get('capability')} (step {in_flight.get('step')}) "
                "was in flight; its outcome is unknown, so the run was not run again"
            )
        elif cap_steps:
            refusal = (
                f"the service restarted after {len(cap_steps)} capability step(s) had been recorded; "
                "the run was not run again so that no capability call is made twice"
            )
        elif restarts >= MAX_RECOVERY_REQUEUES:
            refusal = f"the service restarted during this run {restarts + 1} times; it was not started again"
        if refusal is not None:
            save(refusal, False)
            self._finish(run_id, STATUS_FAILED, error={"code": "unavailable", "message": INTERRUPTED + refusal}, spent=spent)
            return "interrupted"
        rotated = self.ledger.rotate(run_id)
        if rotated is not None:
            note["ledger_kept_as"] = rotated.name
        note["steps_discarded"] = len(steps)
        doc.update({"status": STATUS_QUEUED, "steps": [], "in_flight": None, "receipts": [], "spent": Spent().to_dict()})
        self._refresh_lease(doc, note)
        save("the service restarted during a model step; no capability call had been made, so the run starts again", True)
        return "requeued"

    def _refresh_lease(self, doc: dict[str, Any], note: dict[str, Any]) -> None:
        """A Lease that expired while the service was down is minted again with the same scopes and limits.

        Never for a Lease that carries a ``grant_ref``: a privileged grant is not extended here."""
        try:
            lease = Lease.from_dict(doc["lease"])
        except (KeyError, ValidationError):
            return
        if not lease.expired() or lease.grant_ref is not None:
            return
        budget = Budget.from_dict(doc["budget"])
        fresh = Lease.mint(doc["run_id"], lease.scopes, ttl_s=budget.max_wall_s, max_uses=lease.max_uses)
        note["lease_replaced"] = {"expired": lease.lease_id, "minted": fresh.lease_id}
        doc["lease"] = fresh.to_dict()

    # ------------------------------------------------------------------ health / agents
    def health(self) -> dict[str, Any]:
        """Identity, counts, and whether the model lanes answer.

        ``ok`` says the contract service itself is answering. ``status`` is the truth about its
        dependencies: ``ok`` when the default model lane is reachable and serves its model tag,
        ``degraded`` otherwise (a run on that lane would fail ``unavailable``). Lane results come
        from the monitor's cache: this method never opens a connection."""
        body: dict[str, Any] = {
            "ok": True,
            "service": SERVICE_NAME,
            "profile": PROFILE,
            "version": __version__,
            "agents": len(self.agents),
            "bots": len(self.store.list_bots()),
            "runs_active": self.store.count_runs(statuses=(STATUS_QUEUED, STATUS_RUNNING)),
        }
        if self.lanes is None:
            body.update({"status": "ok", "lanes_monitored": False, "lanes": []})
        else:
            body.update({"lanes_monitored": True, **self.lanes.snapshot()})
        recovery = self.last_recovery
        body["recovery"] = {"at": recovery["at"], **{k: len(v) for k, v in recovery.items() if isinstance(v, list)}}
        return body

    def list_agents(self) -> dict[str, Any]:
        return {"agents": [self.agents[name].to_dict() for name in sorted(self.agents)]}

    def get_agent(self, name: str) -> EchoAgent:
        agent = self.agents.get(name) if isinstance(name, str) else None
        if agent is None:
            raise ApiError(404, "not_found", f"agent {name!r} not found")
        return agent

    def agent_dict(self, name: str) -> dict[str, Any]:
        return self.get_agent(name).to_dict()

    # ------------------------------------------------------------------ agent definitions (POST/PUT/DELETE)
    def _agent_from_body(self, body: Any, *, expect_name: Optional[str] = None, previous: Optional[EchoAgent] = None) -> EchoAgent:
        """Validate a definition exactly like a file definition, then clamp the lane budget and stamp ``origin``."""
        if not isinstance(body, Mapping):
            raise ApiError(400, "invalid", "body must be an object")
        if "source" in body:
            raise ApiError(400, "invalid", "source is assigned by the service; omit it")
        name = body.get("name")
        if not isinstance(name, str) or not API_AGENT_NAME.match(name):
            raise ApiError(400, "invalid", "name must match ^[a-z0-9][a-z0-9-]{1,62}$")
        if expect_name is not None and name != expect_name:
            raise ApiError(400, "invalid", f"body name {name!r} does not match the path {expect_name!r}")
        data = dict(body)
        lane = data.get("lane")
        if isinstance(lane, Mapping) and isinstance(lane.get("budget"), Mapping):
            try:
                data["lane"] = {**lane, "budget": Budget.from_dict(lane["budget"]).to_dict()}
            except ValidationError as exc:
                raise ApiError(400, "invalid", f"lane.budget: {exc}")
        origin_in = data.get("origin")
        if origin_in is not None and not isinstance(origin_in, Mapping):
            raise ApiError(400, "invalid", "origin must be an object")
        origin: dict[str, Any] = {"by": "owner"}
        if origin_in:
            if set(origin_in) - {"by", "prompt_sha256"}:
                raise ApiError(400, "invalid", "origin accepts by and prompt_sha256 only; the service stamps created_at")
            origin.update({k: v for k, v in origin_in.items() if v is not None})
        if previous is not None and previous.origin is not None:
            origin["created_at"] = previous.origin.get("created_at", now_iso())
            origin["updated_at"] = now_iso()
        else:
            origin["created_at"] = now_iso()
        data["origin"] = origin
        try:
            agent = EchoAgent.from_dict(data, source=f"{name}.json")
        except ValidationError as exc:
            raise ApiError(400, "invalid", str(exc))
        unknown = [cap for cap in agent.capabilities if cap not in self.registry]
        if unknown:
            raise ApiError(400, "invalid", f"capabilities not in the registry (default-deny): {unknown}")
        return agent

    def _write_agent_file(self, agent: EchoAgent) -> None:
        payload = agent.to_dict()
        payload.pop("source", None)
        path = self.agents_dir / f"{agent.name}.json"
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(tmp, path)

    def create_agent(self, body: Any) -> dict[str, Any]:
        agent = self._agent_from_body(body)
        with self._lock:
            if agent.name in self.agents or (self.agents_dir / f"{agent.name}.json").exists():
                raise ApiError(409, "invalid", f"agent {agent.name!r} already exists")
            self._write_agent_file(agent)
            self.agents[agent.name] = agent
        log.info("agent_created", agent=agent.name, by=(agent.origin or {}).get("by"))
        return agent.to_dict()

    def replace_agent(self, name: str, body: Any) -> dict[str, Any]:
        with self._lock:
            previous = self.get_agent(name)
            agent = self._agent_from_body(body, expect_name=name, previous=previous)
            self._write_agent_file(agent)
            self.agents[agent.name] = agent
        log.info("agent_replaced", agent=agent.name)
        return agent.to_dict()

    def delete_agent(self, name: str) -> dict[str, Any]:
        with self._lock:
            agent = self.get_agent(name)
            referencing = [b["bot_id"] for b in self.store.list_bots() if b.get("agent") == name]
            if referencing:
                raise ApiError(409, "invalid", f"agent {name!r} is referenced by bot(s) {referencing}; delete them first")
            path = self.agents_dir / f"{agent.name}.json"
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            self.agents.pop(name, None)
        log.info("agent_deleted", agent=name)
        return {"name": name, "deleted": True}

    # ------------------------------------------------------------------ runs
    def _parse_budget(self, agent: EchoAgent, given: Any) -> Budget:
        if given is None:
            return agent.lane.budget
        try:
            return Budget.from_dict(given, defaults=agent.lane.budget).clamp_to(agent.lane.budget)
        except ValidationError as exc:
            raise ApiError(400, "invalid", f"budget: {exc}")

    def _parse_lease(self, agent: EchoAgent, given: Any, run_id: str, budget: Budget) -> Lease:
        if given is None:
            return Lease.mint(run_id, agent.capabilities, ttl_s=budget.max_wall_s, max_uses=budget.max_calls)
        if not isinstance(given, Mapping):
            raise ApiError(400, "invalid", "lease must be an object")
        extra = set(given) - {"scopes", "ttl_s", "max_uses"}
        if extra:
            raise ApiError(400, "invalid", f"lease: unknown field(s) {sorted(extra)}")
        scopes = given.get("scopes")
        if not isinstance(scopes, list) or not scopes or not all(isinstance(s, str) for s in scopes):
            raise ApiError(400, "invalid", "lease.scopes must be a non-empty list of exact capability ids")
        for scope in scopes:
            if "*" in scope or not CAP_ID.match(scope):
                raise ApiError(400, "invalid", f"lease.scopes entry {scope!r} must be an exact capability id (no wildcards)")
            if scope not in agent.capabilities:
                raise ApiError(400, "invalid", f"lease.scopes entry {scope!r} is outside the agent allowlist")
        ttl = given.get("ttl_s", budget.max_wall_s)
        uses = given.get("max_uses", budget.max_calls)
        if isinstance(ttl, bool) or not isinstance(ttl, int) or not 1 <= ttl <= int(BUDGET_CAPS["max_wall_s"]):
            raise ApiError(400, "invalid", "lease.ttl_s must be an integer between 1 and 4800")
        if isinstance(uses, bool) or not isinstance(uses, int) or not 1 <= uses <= int(BUDGET_CAPS["max_calls"]):
            raise ApiError(400, "invalid", "lease.max_uses must be an integer between 1 and 120")
        return Lease.mint(run_id, scopes, ttl_s=min(ttl, budget.max_wall_s), max_uses=uses)

    def _check_service_cap(self, budget: Budget) -> None:
        if budget.max_cost_usd <= 0:
            return
        spent = self.store.spend_today("service")
        if spent + budget.max_cost_usd > self.daily_cap_usd + 1e-9:
            raise ApiError(
                429,
                "budget_exceeded",
                f"service daily cap {self.daily_cap_usd:.2f} USD would be exceeded (spent today {spent:.2f})",
            )

    def create_run(self, body: Any) -> dict[str, Any]:
        if not isinstance(body, Mapping):
            raise ApiError(400, "invalid", "body must be an object")
        extra = set(body) - {"agent", "prompt", "budget", "lease"}
        if extra:
            raise ApiError(400, "invalid", f"unknown field(s) {sorted(extra)}")
        agent = self.get_agent(body.get("agent")) if isinstance(body.get("agent"), str) else None
        if agent is None:
            raise ApiError(400, "invalid", "agent must be a string")
        prompt = body.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            raise ApiError(400, "invalid", "prompt must be a non-empty string")
        if len(prompt) > MAX_PROMPT_CHARS:
            raise ApiError(400, "invalid", f"prompt is longer than {MAX_PROMPT_CHARS} characters")
        budget = self._parse_budget(agent, body.get("budget"))
        run_id = new_id()
        lease = self._parse_lease(agent, body.get("lease"), run_id, budget)
        self._check_service_cap(budget)
        self._store_new_run(run_id, agent, prompt, budget, lease, memory_scope=f"agent:{agent.name}")
        self.submit_run(run_id)
        return {"run_id": run_id, "status": STATUS_QUEUED}

    def _store_new_run(
        self,
        run_id: str,
        agent: EchoAgent,
        prompt: str,
        budget: Budget,
        lease: Lease,
        *,
        memory_scope: str,
        bot_id: Optional[str] = None,
        message_id: Optional[str] = None,
        group_id: Optional[str] = None,
        agent_override: Optional[dict[str, Any]] = None,
    ) -> None:
        doc: dict[str, Any] = {
            "run_id": run_id,
            "agent": agent.name,
            "status": STATUS_QUEUED,
            "started_at": now_iso(),
            "finished_at": None,
            "steps": [],
            "proof": None,
            "error": None,
            "budget": budget.to_dict(),
            "spent": Spent().to_dict(),
            "prompt": prompt,
            "lease": lease.to_dict(),
            "memory_scope": memory_scope,
            "bot_id": bot_id,
            "message_id": message_id,
            "group_id": group_id,
            "agent_override": agent_override,
            "final_text": None,
            "stop_requested": False,
            "in_flight": None,
            "interruptions": [],
            "receipts": [],
        }
        self.store.put_run(doc)

    def queue_bot_run(
        self,
        bot: Mapping[str, Any],
        agent: EchoAgent,
        prompt: str,
        *,
        message_id: Optional[str],
        group_id: Optional[str] = None,
    ) -> str:
        """Create a queued run for a bot turn using the bot's own Lease template. Not submitted."""
        run_id = new_id()
        template = bot["lease"]
        budget = Budget(
            min(template["max_uses"], agent.lane.budget.max_calls),
            min(agent.lane.budget.max_cost_usd, float(bot["daily_cost_cap_usd"])),
            min(template["ttl_s"], agent.lane.budget.max_wall_s),
        )
        lease = Lease.mint(run_id, template["scopes"], ttl_s=template["ttl_s"], max_uses=template["max_uses"])
        self._store_new_run(
            run_id,
            agent,
            prompt,
            budget,
            lease,
            memory_scope=f"bot:{bot['bot_id']}",
            bot_id=bot["bot_id"],
            message_id=message_id,
            group_id=group_id,
            agent_override={"instruction": agent.instruction},
        )
        return run_id

    def submit_run(self, run_id: str) -> None:
        self._executor.submit(self._guarded_execute, run_id)

    def submit_group(self, group_id: str) -> None:
        self._executor.submit(self._guarded_group, group_id)

    def _guarded_group(self, group_id: str) -> None:
        try:
            self.bots.run_group(group_id)
        except Exception:
            log.error("group_crashed", group_id=group_id, exc_info=True)
            group = self.store.get_group(group_id)
            if group is not None:
                group["status"] = STATUS_FAILED
                self.store.put_group(group)

    def _guarded_execute(self, run_id: str) -> None:
        try:
            self.execute_run(run_id)
        except Exception as exc:  # the run record must never be left running
            log.error("run_crashed", run_id=run_id, exc_info=True)
            self._finish(run_id, STATUS_FAILED, error={"code": "unavailable", "message": f"internal error: {type(exc).__name__}"})

    def refuse_run(self, run_id: str, code: str, message: str) -> None:
        """Fail a queued run before any model call (daily cap, service cap)."""
        self._finish(run_id, STATUS_FAILED, error={"code": code, "message": message})

    def _finish(
        self,
        run_id: str,
        status: str,
        *,
        error: Optional[dict[str, Any]] = None,
        steps: Optional[list[Envelope]] = None,
        proof: Optional[Proof] = None,
        spent: Optional[Spent] = None,
        final_text: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        with self._lock:
            doc = self.store.get_run(run_id)
            if doc is None:
                return None
            if proof is None:
                lease_id = doc.get("lease", {}).get("lease_id") or "0" * 32
                envelopes = steps if steps is not None else [Envelope.from_dict(s) for s in doc.get("steps", [])]
                verdict = "FAIL" if status == STATUS_FAILED else "UNKNOWN"
                # receipts written during the run survive even when the runner never returned a Proof
                proof = Proof.from_envelopes(run_id, lease_id, envelopes, verdict, receipts=doc.get("receipts") or ())
                self.ledger.write_proof(proof)
            doc["status"] = status
            doc["in_flight"] = None
            doc["finished_at"] = now_iso()
            doc["error"] = error
            doc["proof"] = proof.to_dict()
            if steps is not None:
                doc["steps"] = [s.to_dict() for s in steps]
            if spent is not None:
                doc["spent"] = spent.to_dict()
                if spent.cost_usd:
                    self.store.add_spend("service", spent.cost_usd)
            if final_text is not None:
                doc["final_text"] = final_text
            self.store.put_run(doc)
            self._stops.pop(run_id, None)
        if doc.get("bot_id") and not doc.get("group_id"):
            self.bots.on_run_finished(doc)
        return doc

    def execute_run(self, run_id: str, *, prompt_override: Optional[str] = None) -> dict[str, Any]:
        """Run synchronously on the calling thread (worker pool or group turn). Returns the run doc."""
        with self._lock:
            doc = self.store.get_run(run_id)
            if doc is None:
                raise ApiError(404, "not_found", f"run {run_id} not found")
            if doc["status"] != STATUS_QUEUED:
                return doc
            if doc.get("stop_requested"):
                finished = self._finish(run_id, STATUS_DONE)
                return finished or doc
            stop = threading.Event()
            self._stops[run_id] = stop
            doc["status"] = STATUS_RUNNING
            self.store.put_run(doc)
        agent = self.agents.get(doc["agent"])
        if agent is None:
            return self._finish(run_id, STATUS_FAILED, error={"code": "not_found", "message": "agent no longer exists"}) or doc
        override = doc.get("agent_override") or {}
        if override.get("instruction"):
            agent = dataclasses.replace(agent, instruction=override["instruction"])
        try:
            model = self.model_factory(agent.lane.model)
        except ProviderUnavailable as exc:
            return self._finish(run_id, STATUS_FAILED, error={"code": "unavailable", "message": str(exc), "provider": exc.provider}) or doc
        except ValidationError as exc:
            return self._finish(run_id, STATUS_FAILED, error={"code": "invalid", "message": str(exc)}) or doc
        lease = Lease.from_dict(doc["lease"])
        budget = Budget.from_dict(doc["budget"])
        runner = Runner(model, self.broker, self.registry, ledger=self.ledger, memory=self.memory)

        def on_step(env: Envelope) -> None:
            with self._lock:
                current = self.store.get_run(run_id)
                if current is not None:
                    current["steps"].append(env.to_dict())
                    if env.kind == "cap":
                        current["in_flight"] = None
                    self.store.put_run(current)

        def on_receipt(receipt: dict[str, Any]) -> None:
            # Stored as soon as the call returns, so a receipt outlives a crash before the Proof is written.
            with self._lock:
                current = self.store.get_run(run_id)
                if current is not None:
                    current.setdefault("receipts", []).append(receipt)
                    self.store.put_run(current)

        def on_intent(step: int, capability: str) -> None:
            # Journalled before the broker is called: after a crash, recovery must be able to tell
            # "a call may have gone out" from "nothing was sent".
            with self._lock:
                current = self.store.get_run(run_id)
                if current is not None:
                    current["in_flight"] = {"step": step, "capability": capability, "at": now_iso()}
                    self.store.put_run(current)

        try:
            result = runner.run(
                agent,
                prompt_override or doc["prompt"],
                lease,
                run_id=run_id,
                budget=budget,
                stop=stop,
                memory_scope=doc.get("memory_scope"),
                on_step=on_step,
                context={"bot_id": doc.get("bot_id"), "group_id": doc.get("group_id")},
                on_intent=on_intent,
                on_receipt=on_receipt,
            )
        except ValidationError as exc:
            return self._finish(run_id, STATUS_FAILED, error={"code": "invalid", "message": str(exc)}) or doc
        finished = self._finish(
            run_id,
            result.status,
            error=result.error,
            steps=result.steps,
            proof=result.proof,
            spent=result.spent,
            final_text=result.final_text,
        )
        return finished or doc

    def _public_run(self, doc: Mapping[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {
            "run_id": doc["run_id"],
            "agent": doc["agent"],
            "status": doc["status"],
            "started_at": doc["started_at"],
            "steps": list(doc.get("steps", [])),
            "budget": dict(doc["budget"]),
            "spent": dict(doc["spent"]),
        }
        if doc.get("finished_at"):
            out["finished_at"] = doc["finished_at"]
        if doc.get("proof"):
            out["proof"] = doc["proof"]
        if doc.get("error"):
            out["error"] = doc["error"]
        if doc.get("interruptions"):
            out["interruptions"] = [{k: v for k, v in note.items() if k != "boot"} for note in doc["interruptions"]]
        return out

    def get_run(self, run_id: str) -> dict[str, Any]:
        doc = self.store.get_run(run_id) if is_id(run_id) else None
        if doc is None:
            raise ApiError(404, "not_found", f"run {run_id} not found")
        return self._public_run(doc)

    def stop_run(self, run_id: str) -> dict[str, Any]:
        with self._lock:
            doc = self.store.get_run(run_id) if is_id(run_id) else None
            if doc is None:
                raise ApiError(404, "not_found", f"run {run_id} not found")
            if doc["status"] == STATUS_QUEUED:
                doc["stop_requested"] = True
                self.store.put_run(doc)
                doc = self._finish(run_id, STATUS_DONE) or doc
            elif doc["status"] == STATUS_RUNNING:
                event = self._stops.get(run_id)
                if event is not None:
                    event.set()
                doc["stop_requested"] = True
                self.store.put_run(doc)
        return {"run_id": run_id, "status": doc["status"]}

    def list_runs(self, agent: Optional[str], limit: Any) -> dict[str, Any]:
        count = _limit(limit, MAX_LIST_RUNS)
        if agent is not None and agent not in self.agents:
            return {"runs": []}
        rows = self.store.list_runs(agent, count)
        return {"runs": [{"run_id": r["run_id"], "agent": r["agent"], "status": r["status"], "started_at": r["started_at"]} for r in rows]}

    def forget_run(self, run_id: str) -> None:
        """Delete a run's ledger and proof files (used when a bot is deleted)."""
        for path in (*self.ledger.files(run_id), self.state_dir / "proofs" / f"{run_id}.json"):
            try:
                path.unlink()
            except FileNotFoundError:
                pass
        self._stops.pop(run_id, None)

    # ------------------------------------------------------------------ bots / groups (delegated)
    def create_bot(self, body: Any) -> dict[str, Any]:
        try:
            return self.bots.create_bot(body)
        except BotError as exc:
            raise ApiError(400, "invalid", str(exc))

    def resume_bot(self, bot_id: str, body: Any = None) -> dict[str, Any]:
        try:
            return self.bots.resume(bot_id, body)
        except ResumeRefused as exc:
            raise ApiError(403, "gated", str(exc), needs=exc.needs, how=exc.how)
        except BotError as exc:
            raise ApiError(400, "invalid", str(exc))

    def bot_audit(self, bot_id: str, limit: Any) -> dict[str, Any]:
        return self.bots.audit(bot_id, _limit(limit, MAX_LIST_MESSAGES))

    def message_bot(self, bot_id: str, body: Any) -> dict[str, Any]:
        try:
            return self.bots.message(bot_id, body)
        except BotError as exc:
            raise ApiError(400, "invalid", str(exc))

    def bot_messages(self, bot_id: str, since: Optional[str], limit: Any) -> dict[str, Any]:
        return self.bots.messages(bot_id, since, _limit(limit, MAX_LIST_MESSAGES))

    def create_group(self, body: Any) -> dict[str, Any]:
        try:
            return self.bots.create_group(body)
        except BotError as exc:
            raise ApiError(400, "invalid", str(exc))


def _spent_from_steps(steps: list[dict[str, Any]]) -> Spent:
    """What a run had spent according to its step record (wall time is not recoverable)."""
    calls = sum(1 for s in steps if s.get("kind") in ("model", "cap") and (s.get("kind") == "model" or s.get("capability")))
    cost = sum(float((s.get("data") or {}).get("cost_usd") or 0.0) for s in steps if s.get("kind") == "model")
    return Spent(calls, cost, 0.0)


def _limit(value: Any, maximum: int) -> int:
    if value is None or value == "":
        return maximum
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ApiError(400, "invalid", "limit must be an integer")
    if number < 1:
        raise ApiError(400, "invalid", "limit must be at least 1")
    return min(number, maximum)
