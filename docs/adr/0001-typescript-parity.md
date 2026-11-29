# ADR 0001: Python Core Authority and TypeScript Client Boundary (Slice 12)

- **Status:** Accepted
- **Date:** 2026-11-28
- **Owners:** Echo Prime Tech LLC (`echoomegaprime/echo-adk`, `echoomegaprime/echo-cli`)

## Context

`echo-adk` defines the governed Echo Agent Development Kit (`Role`, `Skill`, `Capability`, `Lane`, `Lease`, `Envelope`, `Proof`) and `echoBots` runtime in zero-dependency Python (`>= 3.10`). Echo Prime (`echoomegaprime/echo-cli`, TypeScript/Node.js) provides the owner-facing web and CLI control plane (`/api/prime/adk/*`, `/api/prime/bots/*`).

Research Slice 12 (`docs/SLICES.md`) left open whether TypeScript should re-implement a second in-process ADK runner/policy/broker stack ("full runtime parity") or consume `echo-adk-api` strictly over the frozen loopback HTTP contract (`docs/CONTRACT.md`).

## Decision

1. **Single Runtime Source of Truth (Python):** `echoomegaprime/echo-adk` is the sole implementation of the governed execution loop, capability policy (`R1`–`R5`), Lease minting/consumption, `GateBroker`, `EchoMemoryService`, `EchoArtifactService`, `EvalRunner`, append-only `Ledger`, and cryptographic `Proof` generation.
2. **TypeScript as Strictly Governed Contract Client:** TypeScript in `echoomegaprime/echo-cli` (`src/prime/agents.ts`, `src/prime/bots.ts`) remains a thin, owner-authenticated HTTP client of the frozen loopback `echo-adk-api` contract (`http://127.0.0.1:8378`, `profile: "ECHO_ADK"`). No second policy engine, lease evaluator, model runner, or redactor loop is maintained in TypeScript.
3. **Versioned Wire Contract + Dual-Side Contract Suites:**
   - Any wire addition negotiates an explicit contract revision (`docs/CONTRACT.md`, `/v2` extensions) rather than drifting ad-hoc fields.
   - Python enforces server conformance in `tests/test_contract.py` and `tests/test_contract_agents.py`.
   - TypeScript enforces client conformance in `tests/prime-adk.test.ts` and `tests/prime-bots.test.ts` against a stand-in implementing the identical frozen shapes (`32`-char lowercase hex IDs, `redirect: "error"`, loopback-only origin check, `1 MiB` response cap, no silent fallback).

## Consequences

### Positive
- **Zero security/policy drift:** Invariants `R1`–`R5` (no tokens in agents, no silent fallback, exact-scope Leases, `events_sha256` Proof, fail-closed default-deny registry) exist in one audited stdlib codebase instead of two languages that could diverge on edge cases.
- **Process & memory isolation:** `echo-adk-api` runs under its own `systemd` cgroup (`MemoryHigh=300M`, `MemoryMax=400M`) and holds `ECHO_ADK_GATE_KEY` in its isolated environment; the Node.js Prime web server never holds or forwards the gate key.
- **Adapter leverage:** Google ADK (`google-adk` Python wheel), stdio MCP, A2A cards, S3v4 artifacts, and `.evalset.json` trajectory evaluations all bind directly to the same Python `EchoAgent` dataclasses.

### Trade-offs & Mitigations
- **Local daemon requirement:** Echo Prime's ADK and Bots panels require `echo-adk serve` on loopback `:8378`. When `echo-adk-api` is stopped or unconfigured, Prime fails closed (`profile !== "ECHO_ADK"` / `unavailable`) and displays explicit off/unavailable status rather than simulating runs in Node.js.
- **Schema synchronization:** Wire changes require coordinated PRs in `echo-adk` and `echo-cli`, guarded by both repositories' contract test suites.

## Alternatives Rejected

- **Full TypeScript port of `Runner` + `Policy` + `GateBroker`:** Rejected. Duplicating redaction regexes, tier-2 `grant_ref` rules, budget clamping, and SHA-256 `Proof` canonicalization across Python and TypeScript doubles security review surface without adding capability.
- **Code-generated OpenAPI SDK with external runtime dependencies:** Rejected for v0.1.x because `echo-adk` core maintains zero third-party Python dependencies (`pyproject.toml` `dependencies = []`) and the frozen contract surface is compact (18 endpoints) and fully covered by deterministic contract tests.
