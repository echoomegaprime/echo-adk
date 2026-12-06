# Changelog

All notable changes to echo-adk. The format follows Keep a Changelog; versions follow SemVer.

## [Unreleased]

Owner order 2026-12-05: Echo Bots and Echo ADK are to be perfected. Nothing below changes a field or a
status code that the frozen contract already defines; additions are listed in `docs/CONTRACT.md`
("Additions after the freeze").

### Fixed
- **Restart recovery.** A run left `queued` or `running` and a bot left `running` by a dead process were
  stranded for good (`tick` only dispatches `idle` bots and nothing looked at old runs). `AdkService.recover()`
  now runs at start: queued runs are submitted again; a run interrupted during a model step starts again
  (at most twice); a run with a recorded capability step, or with a capability call in flight, is closed as
  `failed` / `unavailable` with a message starting `interrupted:` and is never run again; a run that had
  reached its final step is closed as `done`. Bots follow their run and return to `idle` (or `paused` when a
  pause was pending), never to `error`. Unfinished groups resume at the first bot without a message. Every
  case is recorded in the run's `interruptions`; the interrupted attempt's ledger file is kept as
  `<run_id>.attempt-<n>.jsonl`. A Lease that expired during the downtime is minted again with the same scopes
  (never one that carries a `grant_ref`).
- **Health that tells the truth.** `GET /health` said `ok` while the model lane was dead. It now also
  reports `status` (`ok` | `degraded`), `lanes` (per model endpoint: `reachable`, `model_present`, `error`,
  `checked_at`, `latency_ms`) and a `recovery` summary. A background `LaneMonitor` (`echo_adk.core.lanes`)
  probes `GET /v1/models` with a 2 s timeout every 30 s; the route only reads its cache, so a hanging model
  endpoint cannot slow it. `GET /health?strict=1` answers `503` when `status` is not `ok`.

### Changed
- **Model lane configuration in one place** (`parse_models_config`, used by `serve`, `run` and the new
  `echo-adk lanes`). The default lane is now the fleet's Ollama, `http://127.0.0.1:11434` with tag
  `huihui_ai/Qwen3.8-abliterated:27b` (was `:11441` / `qwen`); `deploy/echo-adk-api.service` sets both and puts
  `--state-dir` before the subcommand, as the installed drop-in already does. `serve` probes every lane at
  start and logs what is unreachable or which tag is missing; `--strict-lanes` / `ECHO_ADK_LANES_STRICT=1`
  refuses to start instead (exit 2, problems listed).

### Added
- **Fallback-lane list** (`fallbacks` in the models config, or `ECHO_ADK_MODEL_FALLBACKS`): ordered loopback
  lanes that stand in for the default lane while its health probe fails. Empty by default; chosen once before a
  run starts; recorded in every model envelope as `data.lane`; never a retry of a failed call (R2, see
  `SECURITY.md` and the decision note in `docs/SLICES.md`).
- `echo-adk lanes`: probe the configured lanes once and print the result (exit 0 only when the default lane is
  healthy).
- **Run receipts.** `proof.receipts` was always `[]`. Every capability call that reaches the broker now leaves a
  receipt `{step, capability, tier, request_sha256, response_sha256, status, http_status, started_at, finished_at,
  duration_ms, audit_id, gate_run_id}`, written to the run record as the call returns (so it survives a crash),
  carried in the Proof (run record, `proofs/<run_id>.json`) and returned by `GET /runs/{id}`. Hashes are over
  redacted content. The Google ADK session's Proof carries them too. Still open from slice 6: capturing the
  Proof to ECF and the build log.
- **Resume authority** (owner's ruling of 2026-12-05: the head seat may resume bots). `POST /bots/{id}/resume`
  accepts `{by?, reason?}`: the owner (the default when `by` is absent, as the original call) and the configured
  head seat (`ECHO_ADK_HEAD_SEAT`, default `echo`; `ECHO_ADK_HEAD_SEAT_RESUME=0` withdraws it) may resume; any
  other principal gets `403 gated`. A principal other than the owner must give a reason. Every attempt, allowed
  or refused, is recorded with who and why: `GET /bots/{id}/audit`, bridge tool `bot_audit`, log event
  `bot_resume`. The bridge sends its own configured principal (`ECHO_ADK_PRINCIPAL`), never a tool argument.
  `plugins/README.md` and every package's rule text now state the ruling.
- **Per-bot computer capability family** (`echo_adk.core.computer`): `echo.adk.computer.exec`, `.fs.read`,
  `.fs.write`, `.browser.fetch`, served by `ComputerBroker` and bound to the run's `bot_id` (never to model
  params; a run that is not a bot turn is refused). Work is delegated to an injected `ComputerBackend` protocol
  (`--computer-backend module:factory` / `ECHO_ADK_COMPUTER_BACKEND`); with no backend the capabilities are not in
  the registry. Requests are validated before the lease is consumed (relative paths, no `..`, argv without a
  shell, public http(s) URLs only); output beyond the inline budget is stored whole in the bot's workspace under
  `.echo/` and paged with `fs.read`. `DELETE /bots/{id}` destroys the bot's computer first and refuses (`503`)
  if it cannot. **Not shipped:** a container runtime. The interface, the governance and a fake backend are.
- **Optional bearer token** on the loopback API, off by default: set `ECHO_ADK_API_TOKEN` (name configurable with
  `ECHO_ADK_API_TOKEN_ENV`) and every route except `/health` needs `Authorization: Bearer <token>` (`401 gated`
  otherwise). Read per request, compared in constant time, never logged. The bridge sends it to a loopback base
  URL only.
- **SQLite WAL checkpointing**: every `ECHO_ADK_WAL_CHECKPOINT_S` seconds (default 300) from the scheduler loop
  and on close, so the database file no longer lags weeks behind its `-wal` file.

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
