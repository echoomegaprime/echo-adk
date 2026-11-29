# Changelog

All notable changes to echo-adk. The format follows Keep a Changelog; versions follow SemVer.

## [Unreleased]

### Added
- `echo_adk.core.artifacts` (Slice 7): `EchoArtifactService`, `ArtifactRef`, `LocalArtifactBackend`, and
  zero-dependency stdlib `S3ArtifactBackend` (AWS SigV4 `AWS4-HMAC-SHA256` `PUT`/`GET`/`HEAD`/`DELETE` and
  presigned `GET` URLs compatible with ANVIL MinIO, RustFS, SeaweedFS, and Cloudflare R2). Enforces Lease
  binding, metadata redaction, SHA-256 readback verification, `Proof.artifacts` derivation, and artifact
  wiping on bot deletion.
- `echo_adk.core.memory_bridge` (Slice 7): `EchoMemoryService` wrapping `MemoryStore` with bounded untrusted
  recall briefs, `CrystalHttpAdapter` (loopback HTTP Crystal Memory `/store` and `/recall` with `scope:` tag
  isolation), `BrokerContinuityAdapter` (governed `echo.continuity.{recall,capture}` under Lease), and optional
  `Runner(memory_bridge=...)` integration.
- `echo_adk.eval` and `echo-adk eval` CLI (Slice 11): strict `.evalset.json` schema, `tool_trajectory_score`
  (`exact`, `in_order`, `any_order`), `tool_trajectory_avg_score`, final-text rubric gates, cryptographic
  `Proof` verification, and `evals/shipped-agents.evalset.json` wired into CI.
- `docs/adr/0001-typescript-parity.md` (Slice 12): formal ADR keeping Python `echo-adk` as single runtime
  authority and Echo Prime TypeScript (`echo-cli`) as client of the frozen loopback HTTP contract.

## [0.1.0] - 2026-11-04

First bootstrap of the Echo Agent Development Kit (Commander order 2026-11-04).

### Added
- `echo_adk.core.types`: `Role`, `Skill`, `Capability`, `Lane`+`Budget`, `Lease`, `Proof`, `EchoAgent`,
  `Envelope` with strict JSON (de)serialisation (unknown keys refused, 32-hex ids, budget caps
  120 calls / 5 USD / 4800 s, `untrusted` always true, `envelope_version` 1).
- `echo_adk.core.policy`: default-deny `CapabilityRegistry` (seeded with 12 capabilities verified live via
  `echo.caps.detail`), tier classification, allowlist + Lease scope + grant + budget + params checks ->
  `allowed|gated|denied` with `needs`/`how`.
- `echo_adk.core.models`: `LoopbackModel` (OpenAI-compatible, loopback origin only, 1 MiB cap),
  `CliModel` ported from Prime `providers.ts` (claude/codex/grok/argon specs, stdin rules, 28k argv cap
  for agy, allowlisted child env), `ProviderUnavailable`, `Answered`, strict models config.
- `echo_adk.core.broker`: `GateBroker` for `POST {ECHO_GATE_URL}/sdk/invoke`, key from
  `ECHO_ADK_GATE_KEY` at call time, local lease check before network, redacted `Envelope` results.
- `echo_adk.core.runner`: `run(agent, prompt, lease) -> Proof` with the one-JSON-Action protocol,
  append-only JSONL ledger, Proof hash, PASS/FAIL/UNKNOWN verdicts, stop events, cost accounting.
- `echo_adk.core.skills`: Agent-Skills loader/validator with progressive L1/L2/L3 loading.
- `echo_adk.agents`: `.json` loader plus a strict minimal YAML subset; shipped `agents/knowledge-scout.json`
  and `agents/forge-steward.json`; `docs/examples/knowledge-scout.yaml`.
- `echo_adk.api`: the frozen echo-adk-api contract on a loopback-only `ThreadingHTTPServer`, SQLite state,
  worker pool, budget clamps, service-wide daily cap; agent definitions managed over HTTP
  (`POST /agents` 201, `PUT /agents/{name}`, `DELETE /agents/{name}` with a 409 while a bot references the
  agent) saved as `<agents-dir>/<name>.json` with `origin:{by, prompt_sha256?, created_at}` (contract
  addition of 2026-11-04 20:12, "Echo autonomously makes ADKs and echoBots from the user's prompts").
- `echo_adk.bots`: echoBots (paused on creation, per-bot Lease and memory scope, scheduler, inbox,
  daily cost cap, groups of 2..6, delete leaves nothing behind).
- `echo_adk.mcp`: zero-dependency stdio JSON-RPC MCP server (`initialize`, `tools/list`, `tools/call`).
- `echo_adk.a2a`: Agent2Agent card generator and `echo-a2a/1.0` translator.
- `echo_adk.adk` (extra `adk`): `EchoModel(BaseLlm)`, `EchoToolset(BaseToolset)`,
  `EchoGovernancePlugin(BasePlugin)`, `app(agent)`; import-guarded; drift test against the core registry.
- `echo-adk` CLI: `run`, `validate`, `serve`, `card`, `mcp`.
- Deploy unit `deploy/echo-adk-api.service` and runbook; CI (pytest 3.10/3.12 + ruff).
