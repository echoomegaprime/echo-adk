"""``echo-adk`` console script: run, validate, serve, card, mcp. Headless; JSON on stdout, logs on stderr."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Optional

from . import __version__
from .agents import load_agent, load_agents_dir
from .core.broker import GateBroker
from .core.computer import load_backend
from .core.lanes import check_lanes, monitor_from_config
from .core.ledger import Ledger
from .core.log import configure, get_logger
from .core.models import ProviderUnavailable, build_model, parse_models_config
from .core.policy import CapabilityRegistry
from .core.runner import Runner
from .core.skills import scan_skills
from .core.types import Budget, Lease, ValidationError, new_id

log = get_logger("cli")

DEFAULT_STATE_DIR = os.environ.get("ECHO_ADK_STATE_DIR") or str(Path.home() / ".echo" / "echo-adk")


def _registry(args: argparse.Namespace) -> CapabilityRegistry:
    registry = CapabilityRegistry.builtin()
    caps_file = getattr(args, "caps_file", None) or os.environ.get("ECHO_ADK_CAPS_FILE")
    if caps_file:
        registry.load_json(caps_file)
    return registry


def _models_config(args: argparse.Namespace) -> dict[str, Any]:
    raw = getattr(args, "models_config", None)
    if not raw:
        return parse_models_config(None)
    path = Path(raw)
    text = path.read_text(encoding="utf-8") if path.is_file() else raw
    return parse_models_config(json.loads(text))


def _emit(payload: Any) -> None:
    sys.stdout.write(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def cmd_run(args: argparse.Namespace) -> int:
    agent = load_agent(args.agent)
    registry = _registry(args)
    config = _models_config(args)
    model = build_model(agent.lane.model, config)
    broker = GateBroker()
    ledger = Ledger(args.state_dir)
    budget = agent.lane.budget
    if args.max_steps:
        import dataclasses

        agent = dataclasses.replace(agent, max_steps=args.max_steps)
    run_id = new_id()
    lease = Lease.mint(run_id, agent.capabilities, ttl_s=budget.max_wall_s, max_uses=budget.max_calls)
    result = Runner(model, broker, registry, ledger=ledger).run(
        agent, args.prompt, lease, run_id=run_id, budget=Budget.from_dict({}, defaults=budget)
    )
    _emit(result.to_dict() if args.full else result.proof.to_dict() if result.proof else {})
    if result.final_text and not args.full:
        sys.stderr.write(result.final_text + "\n")
    verdict = result.proof.verdict if result.proof else "UNKNOWN"
    return {"PASS": 0, "FAIL": 1}.get(verdict, 2)


def cmd_validate(args: argparse.Namespace) -> int:
    target = Path(args.path)
    report: dict[str, Any] = {"agents": [], "problems": []}
    if target.is_file():
        try:
            report["agents"].append(load_agent(target).to_dict())
        except ValidationError as exc:
            report["problems"].append({"file": target.name, "error": str(exc)})
    else:
        try:
            for agent in load_agents_dir(target).values():
                report["agents"].append(agent.to_dict())
        except ValidationError as exc:
            report["problems"].append({"file": str(target), "error": str(exc)})
    registry = _registry(args)
    for agent in report["agents"]:
        unknown = [cap for cap in agent["capabilities"] if cap not in registry]
        if unknown:
            report["problems"].append({"file": agent["source"], "error": f"capabilities not in the registry (default-deny): {unknown}"})
    if args.skills_dir:
        metas, problems = scan_skills(args.skills_dir)
        report["skills"] = [m.to_dict() for m in metas]
        report["problems"].extend({"skill": p["skill"], "error": p["error"]} for p in problems)
    report["ok"] = not report["problems"]
    _emit(report)
    return 0 if report["ok"] else 1


def cmd_serve(args: argparse.Namespace) -> int:
    from .api.server import is_loopback_host, serve
    from .api.service import AdkService

    if not is_loopback_host(args.host):
        sys.stderr.write(
            json.dumps({"error": "invalid", "message": f"echo-adk-api binds to loopback only; refused host {args.host!r}"}) + "\n"
        )
        return 2
    config = _models_config(args)
    lanes = monitor_from_config(config)
    # Say at start what is unreachable or missing. Strict mode refuses to start (exit 2, the problems
    # listed); otherwise the service starts, /health reports "degraded", and the monitor keeps probing.
    problems = check_lanes(lanes, strict=bool(args.strict_lanes or config["strict"]))
    if problems:
        sys.stderr.write(json.dumps({"warning": "model_lanes_unhealthy", "problems": problems}) + "\n")
    backend_spec = args.computer_backend or os.environ.get("ECHO_ADK_COMPUTER_BACKEND", "").strip()
    service = AdkService(
        args.agents_dir,
        args.state_dir,
        registry=_registry(args),
        workers=args.workers,
        lanes=lanes,
        models_config=config,
        computer_backend=load_backend(backend_spec) if backend_spec else None,
    )
    serve(service, args.host, args.port)
    return 0


def cmd_lanes(args: argparse.Namespace) -> int:
    """Probe every configured model lane once and print the result. Exit 0 only when the default lane is healthy."""
    monitor = monitor_from_config(_models_config(args))
    statuses = monitor.probe_now()
    _emit({**monitor.snapshot(), "problems": monitor.problems()})
    return 0 if statuses[0].ok else 1


def cmd_card(args: argparse.Namespace) -> int:
    from .a2a import agent_card, to_echo_a2a

    agent = load_agent(args.agent)
    registry = _registry(args)
    if args.format == "echo-a2a":
        _emit(to_echo_a2a(agent, endpoint=args.base_url, registry=registry))
    else:
        _emit(agent_card(agent, base_url=args.base_url, registry=registry))
    return 0


def cmd_mcp(args: argparse.Namespace) -> int:
    from .mcp.server import McpServer

    agent = load_agent(args.agent)
    broker = GateBroker()
    ledger = Ledger(args.state_dir)
    McpServer(agent, broker=broker, registry=_registry(args), ledger=ledger).serve(sys.stdin, sys.stdout)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="echo-adk", description="Echo Agent Development Kit")
    parser.add_argument("--version", action="version", version=f"echo-adk {__version__}")
    parser.add_argument("--state-dir", default=DEFAULT_STATE_DIR, help="ledger/proof/memory/state directory")
    parser.add_argument("--caps-file", default=None, help="JSON file of extra Capability records (default-deny registry extension)")
    parser.add_argument("--models-config", default=None, help="JSON models config (file or inline); credential fields are refused")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="run an agent once; prints the Proof (exit 0 PASS, 1 FAIL, 2 UNKNOWN)")
    run.add_argument("agent", help="agent file (.json or .yaml)")
    run.add_argument("prompt")
    run.add_argument("--max-steps", type=int, default=None)
    run.add_argument("--full", action="store_true", help="print the whole run (steps, proof, spent)")
    run.set_defaults(func=cmd_run)

    validate = sub.add_parser("validate", help="validate an agents directory (or one file) and optional skills dir")
    validate.add_argument("path")
    validate.add_argument("--skills-dir", default=None)
    validate.set_defaults(func=cmd_validate)

    serve_p = sub.add_parser("serve", help="serve the frozen echo-adk-api contract on loopback")
    serve_p.add_argument("--host", default="127.0.0.1")
    serve_p.add_argument("--port", type=int, default=8378)
    serve_p.add_argument("--agents-dir", default="agents")
    serve_p.add_argument("--workers", type=int, default=4)
    serve_p.add_argument(
        "--strict-lanes",
        action="store_true",
        help="refuse to start while the default model lane is unreachable or lacks its model tag (also ECHO_ADK_LANES_STRICT=1)",
    )
    serve_p.add_argument(
        "--computer-backend",
        default=None,
        help="package.module:factory building a ComputerBackend; enables echo.adk.computer.* for bots (also ECHO_ADK_COMPUTER_BACKEND)",
    )
    serve_p.set_defaults(func=cmd_serve)

    lanes_p = sub.add_parser("lanes", help="probe the configured model lanes; exit 0 only when the default lane is healthy")
    lanes_p.set_defaults(func=cmd_lanes)

    card = sub.add_parser("card", help="print the agent card (A2A by default, or echo-a2a/1.0)")
    card.add_argument("agent")
    card.add_argument("--base-url", default="http://127.0.0.1:8378")
    card.add_argument("--format", choices=("a2a", "echo-a2a"), default="a2a")
    card.set_defaults(func=cmd_card)

    mcp = sub.add_parser("mcp", help="serve one agent's capabilities as MCP tools over stdio")
    mcp.add_argument("agent")
    mcp.set_defaults(func=cmd_mcp)
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    configure()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except ProviderUnavailable as exc:
        sys.stderr.write(json.dumps({"error": "unavailable", "provider": exc.provider, "message": str(exc)}) + "\n")
        return 1
    except ValidationError as exc:
        sys.stderr.write(json.dumps({"error": "invalid", "message": str(exc)}) + "\n")
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
