# echo-adk-api ↔ Echo Prime contract (v1, frozen 2026-11-04)

Loopback HTTP service `echo-adk-api` (Python, package `echo_adk.api`, repo `echoomegaprime/echo-adk`) consumed by Echo Prime (`src/prime/agents.ts`, `src/prime/bots.ts`) exactly the way `src/prime/swarm.ts` consumes the Maximalist worker: plain `fetch`, `redirect:'error'`, loopback origin only, 5 s health / 15 s mutate / 10 s poll timeouts, 1 MiB response cap, every string redacted before it reaches the UI, no fallback of any kind.

- Default base URL: `http://127.0.0.1:8378` (Prime config sections `adk` and `bots`, each `{baseUrl?, defaultBudget?}`; unknown keys and non-loopback origins refused; sections absent = feature off, picker/nav shows "off").
- All ids are 32 lowercase hex chars (`run_id`, `bot_id`, `group_id`, `message_id`). Prime refuses anything else before building a URL.
- Every response is JSON with `Content-Type: application/json`. Errors: `{error: "<code>", message: "<redacted text>"}` with 4xx/5xx. Codes: `not_found`, `invalid`, `gated` (needs a Lease; body carries `needs`, `how`), `budget_exceeded`, `unavailable` (a provider or dependency is down; `provider` named; never rerouted).
- Service identity: `GET /health` → `{ok:true, service:"echo-adk-api", profile:"ECHO_ADK", version:"<semver>", agents:<n>, bots:<n>, runs_active:<n>}`. Prime refuses the service when `profile !== "ECHO_ADK"` (same rule as the swarm `MAXIMALIST_RECONSTRUCTED` check).

## Agents (Echo ADK definitions)

- `GET /agents` → `{agents:[EchoAgent]}`; `EchoAgent = {name, role, skills:[string], capabilities:[string], lane:{node, model, budget:{max_calls, max_cost_usd, max_wall_s}}, max_steps, instruction?:string, source:"<relative path>"}`.
- `GET /agents/{name}` → `EchoAgent` (404 `not_found`).
- Added 2026-11-04 20:12 (Commander: "Echo autonomously makes ADKs and echoBots from the user's prompts"): `POST /agents` body = `EchoAgent` without `source` → `201 EchoAgent` (validated like a file definition: name `^[a-z0-9][a-z0-9-]{1,62}$`, capabilities must be known cap ids, lane budget clamped, unknown keys refused; saved as `<agents-dir>/<name>.json`; `409 invalid` if the name exists); `PUT /agents/{name}` → `200 EchoAgent` (replace); `DELETE /agents/{name}` → `{name, deleted:true}` (refused with `409 invalid` while a bot references it). Every created definition carries `origin:{by:"echo"|"owner", prompt_sha256?, created_at}` so the UI can show "Echo built this from your prompt".
- `POST /runs` body `{agent:string, prompt:string (<= 12000 chars), budget?:{max_calls?, max_cost_usd?, max_wall_s?}, lease?:{scopes:[exact cap ids], ttl_s, max_uses}}` → `202 {run_id, status:"queued"}`. Budget is clamped server-side to the agent lane maxima and to the service caps (`max_calls` 120, `max_cost_usd` 5, `max_wall_s` 4800); default cost 0 (lane `qwen-local`).
- `GET /runs/{id}` → `{run_id, agent, status:"queued"|"running"|"gated"|"done"|"failed", started_at, finished_at?, steps:[Envelope], proof?:Proof, error?:{code, message, provider?}, budget:{...}, spent:{calls, cost_usd, wall_s}}`.
  - `Envelope` is spec §3 exactly: `{envelope_version:1, run_id, step, kind:"cap"|"model"|"shell"|"memory"|"artifact"|"final", capability?, tier?, verdict:"allowed"|"gated"|"denied", ok, untrusted:true, redacted:<n>, audit_id?, duration_ms, needs?, how?, data:{}}`. `kind:"final"` carries `data.text`. `kind:"model"` carries `data.answered:{provider, requested, model, reported}` (the actual model that answered; `reported:false` when the provider does not say).
  - `Proof = {run_id, lease_id, events_sha256, actions:[{cap, tier, verdict, audit_id}], artifacts:[], receipts:[], verdict:"PASS"|"FAIL"|"UNKNOWN"}`.
- `POST /runs/{id}/stop` → `{run_id, status}` (stops after the current step; the UI says a running provider call is not interrupted).
- `GET /runs?agent=&limit=` → `{runs:[{run_id, agent, status, started_at}]}` (newest first, limit <= 50).

## echoBots (always-on governed agents)

- `Bot = {bot_id, name, agent, mode:"personal"|"team", status:"paused"|"idle"|"running"|"error", schedule:{every_s}|null, instruction?:string, plugins:[string] (skill names), memory:{scope:"bot:<bot_id>"}, lease:{scopes:[exact cap ids], max_uses, ttl_s}, daily_cost_cap_usd, spent_today_usd, inbox_depth, last_run_at?, last_error?, created_at}`.
- `GET /bots` → `{bots:[Bot]}`; `GET /bots/{id}` → `Bot`.
- `POST /bots` body `{name (<= 64), agent, mode?, schedule?:{every_s >= 60}, instruction?, plugins?, lease?, daily_cost_cap_usd? (<= 5)}` → `201 Bot` with `status:"paused"` (bots start paused; the owner resumes).
- `POST /bots/{id}/resume` / `POST /bots/{id}/pause` → `Bot`.
- `DELETE /bots/{id}` → `{bot_id, deleted:true}` (Prime asks for confirmation in the UI).
- `POST /bots/{id}/message` body `{text (<= 12000)}` → `202 {message_id, run_id}` (queues one bot turn; the bot answers through its run; a paused bot still accepts the message and answers when resumed).
- `GET /bots/{id}/messages?since=<message_id>&limit=` → `{messages:[{message_id, role:"user"|"bot"|"system", text, created_at, run_id?}]}` (oldest first, limit <= 200).
- Groups (2 to 6 bots in one chat): `POST /groups {name, bots:[bot_id x2..6], prompt}` → `202 {group_id, run_ids:[...]}`; `GET /groups/{id}` → `{group_id, name, bots, status, messages:[{bot_id, text, created_at}], summary?}`.
- Every bot turn is a normal run (`GET /runs/{run_id}` works) with the bot's own Lease; bot memory is written under `memory.scope` only. Bots never hold tokens, never share a shell, and never share a Lease (deliberate divergence from Grok Bots, which share one cloud computer and credentials).

## Non-negotiables on both sides

- Prime never forwards tokens or credentials to the service; the service is reached only on loopback and takes its own broker token from its systemd environment.
- No silent fallback anywhere: a failed provider ends the step with `unavailable` and names the provider.
- Owner-only on Prime (`/api/prime/adk/*`, `/api/prime/bots/*` classified `owner` in `server.ts`); the UI must not poll them while anonymous (see hotfix 6a973a2).
- Contract test on both sides: the service ships `tests/test_contract.py` asserting these shapes; Prime ships `tests/prime-adk.test.ts` / `tests/prime-bots.test.ts` against a stand-in worker implementing this file.

---

## Implementation notes (echo-adk 0.1.0, service side)

Copied from `echo-cli` `docs/echo-code/ECHO_ADK_API_CONTRACT.md` at `4ec3cd8` (2026-11-04, incl. the 20:12 agents addition).
Choices the contract leaves open, as implemented in `echo_adk.api` and asserted by `tests/test_contract.py`:

| Point | Choice |
|---|---|
| Malformed id in a path (`/runs/not-an-id`) | `404 not_found` (the route only matches 32 lowercase hex; nothing else is ever looked up) |
| Unknown route / known route with the wrong method | `404 not_found` / `405 invalid` |
| `POST /runs` with an unknown agent | `404 not_found` (body otherwise valid); malformed body -> `400 invalid` |
| `limit` above the maximum (50 runs / 200 messages) | clamped, not refused; non-integer or < 1 -> `400 invalid` |
| `budget_exceeded` as an HTTP error (service-wide daily cap on `POST /runs`) | `429` |
| Body larger than 1 MiB | `413 invalid` |
| Status of a stopped run | `done` with `proof.verdict = "UNKNOWN"` and no `error`; a queued run stops immediately, a running run after its current step |
| `spent.calls` | model calls + capability calls (each counts one against `budget.max_calls`) |
| `spent.cost_usd` | provider-reported cost when the model reply carries one, else the model's declared per-call cost (0 for `qwen-local` and subscription CLIs) |
| Run status after a `denied` envelope | `failed` with `error.code = "denied"` (`budget_exceeded` when a budget tripped); after a `gated` envelope `gated` with no `error` |
| `proof.verdict` | `PASS` final within budget, `FAIL` denied/unavailable/budget, `UNKNOWN` gated/stopped/out of steps |
| Lease supplied on `POST /runs` | must be exact ids inside the agent allowlist, no `*`; the API lease has no `grant_ref`, so tier >= 2 capabilities are always `gated` through the API (fail-closed) |
| `POST /agents` | body is an `EchoAgent` without `source` (a `source` key is `400 invalid`); `origin` may be given as `{by, prompt_sha256?}` and the service stamps `created_at`; absent -> `{by:"owner", created_at}`; the file is written atomically as `<agents-dir>/<name>.json` |
| `PUT /agents/{name}` | replace; the body `name` must equal the path name (`400 invalid` otherwise); a missing agent is `404 not_found` (PUT does not create); `origin.created_at` of the original is kept, `origin.updated_at` is added |
| `DELETE /agents/{name}` | `409 invalid` while any bot references the agent (`message` lists the bot ids); runs already recorded keep their `agent` name |
| File-shipped agents | have no `origin` (the key is omitted); `source` is the file name relative to `--agents-dir` |
| `daily_cost_cap_usd` on `POST /bots` | `0` is accepted (the Prime client sends 0 for the local lane); default when omitted is 1.0; maximum 5 |
| Group bot id that does not exist / duplicates / size outside 2..6 | `400 invalid` |
| Group turns and paused bots | a group turn runs even for a paused bot (the owner created the group); the per-bot daily cap still applies and refuses the turn |
| Bot `status` after a failed turn | `error` with `last_error`; `resume` clears it |
| `inbox_depth` | pending user messages whose run has not started |
| Message roles | `user` (inbox), `bot` (final text of the turn), `system` (refusals and failed turns) |
| Service identity | `GET /health` reports `profile: "ECHO_ADK"`, `service: "echo-adk-api"`, semver `version` |

---

## Additions after the freeze (echo-adk, 2026-12-05)

Owner order 2026-12-05 ("Echo Bots and Echo ADK are to be perfected"). Everything here is **additive**: no
field, status code or error code defined above changes, a consumer that ignores unknown keys is unaffected,
and `tests/test_contract.py` passes unchanged in meaning. The Prime side has not yet acknowledged these; until
it does, treat them as service-side extensions, not as contract v2.

### Restart recovery (`GET /runs/{id}`)

- New optional field `interruptions:[{at, prior_status:"queued"|"running", steps_recorded, reason, requeued:bool,
  steps_discarded?, ledger_kept_as?, lease_replaced?:{expired, minted}}]`, present only when the service restarted
  while the run was unfinished.
- A run that could not safely be run again ends `failed` with `error:{code:"unavailable", message:"interrupted: ..."}`
  and `proof.verdict:"FAIL"`. "Safely" means: no capability step on record and no capability call in flight
  (the service journals an in-flight marker before every broker call). Inference alone is repeatable, so a run
  interrupted during a model step is queued again, at most twice.
- A bot whose turn was interrupted keeps its standing (`idle`, or `paused` if a pause was pending) with
  `last_error` describing the interruption; it is not moved to `error`, so no resume is needed after a restart.
  The sender gets a `system` message with the reason.

### Health (`GET /health`)

- The seven frozen fields are unchanged and the plain route still answers `200` with `ok:true` whenever the
  service is up (`ok` is about the contract service itself).
- New fields: `status:"ok"|"degraded"`, `lanes_monitored:bool`,
  `lanes:[{name, role:"default"|"fallback", endpoint, model, reachable:bool|null, model_present:bool|null, ok, checked_at, latency_ms, error}]`
  and `recovery:{at, runs_requeued, runs_completed, runs_interrupted, bots_reset, groups_resumed}` (counts from the
  last start).
- `status` is `ok` only when the **default** model lane is reachable and lists its configured model tag;
  otherwise `degraded` (a run on that lane would end `unavailable`). `reachable:null` means "not probed yet".
- Lane fields come from a background probe (`GET <endpoint>/v1/models`, 2 s timeout, every 30 s). The route
  never opens a connection itself.
- `GET /health?strict=1` returns the same body with `503` when `status` is not `ok`, for monitors that want
  an HTTP signal. Contract consumers keep using the plain route.

### Model lanes

- Default lane of `qwen-local`: `http://127.0.0.1:11434`, model tag `huihui_ai/Qwen3.8-abliterated:27b`
  (configurable; see README "Model lanes"). `lanes[0]` in `/health` is always the default lane.
- When a configured fallback lane stands in for the default lane, every `kind:"model"` envelope of that run
  carries `data.lane:{name, role:"fallback", endpoint, model, instead_of:"default", reason}` next to
  `data.answered`. Absent on the default lane, so envelopes of ordinary runs are unchanged.

### Receipts (`proof.receipts`)

The frozen shape is `receipts:[]`; the list is now filled. One entry per capability call that reached the broker
(a call refused by policy never reaches it and has no receipt; its `denied`/`gated` envelope is the record):

`{step, capability, tier, request_sha256, response_sha256|null, status, http_status|null, started_at, finished_at, duration_ms, audit_id|null, gate_run_id|null}`

- `request_sha256` = SHA-256 of the canonical JSON (sorted keys, compact) of `{capability, params}` with `params`
  redacted exactly as they are stored in an envelope.
- `response_sha256` = SHA-256 of the canonical JSON of that step's envelope `data` as returned by this API, so
  `steps[n].data` can be checked against its receipt. `null` when the broker could not complete the call.
- `status`: `ok` (the gate answered and did not report failure), `error` (it answered with a failure), `gated` /
  `denied` (refused by the broker's own lease check), `unavailable` / `invalid` (no answer).
- `gate_run_id` is the gate's own `run_id` for the invocation when its answer carried one; `audit_id` as on the envelope.
- Receipts are written to the run record as each call returns, so an interrupted run's Proof still carries them.

### Resume authority (`POST /bots/{id}/resume`, `GET /bots/{id}/audit`)

Owner's ruling of 2026-12-05: Echo, the head seat, may resume bots. "Bots start paused; the owner resumes" above
becomes "the owner or the head seat resumes".

- Body `{}` (the frozen call) still works and is recorded as `by:"owner"` with the reason `(no reason given)`.
- Body `{by?:"<principal>", reason?:"<= 500 chars>"}`; `by` matches `^[a-z0-9][a-z0-9_.-]{0,63}$`. Allowed: `owner`,
  and the head-seat principal (`ECHO_ADK_HEAD_SEAT`, default `echo`) unless `ECHO_ADK_HEAD_SEAT_RESUME=0`. A principal
  other than `owner` must give a reason (`400 invalid` otherwise).
- Any other principal: `403 {error:"gated", message, needs:"resume authority", how}`; the bot is unchanged.
- `GET /bots/{id}/audit?limit=` -> `{audit:[{at, action:"resume", by, reason, allowed:bool, from:<status>, to:<status>}]}`
  (oldest first, the newest `limit` <= 200). Refused attempts are listed with `allowed:false`. The trail is removed
  with the bot (`DELETE` leaves nothing behind); the `bot_resume` log event in the journal is not.
- The principal is declared by the caller, not authenticated: the service is loopback-only. It is an audited rule
  between cooperating seats. The shared bridge reads its principal from its own environment so a model cannot choose
  the name it is recorded under.

### A computer for every bot (`echo.adk.computer.*`)

Present only when the service is started with a computer backend (`--computer-backend package.module:factory` or
`ECHO_ADK_COMPUTER_BACKEND`). Without one these ids are not in the registry: an agent that lists them is refused
(`400 invalid`, "not in the registry (default-deny)"). They are ordinary capabilities in every other respect: an agent
must list them, a bot's lease must scope them (exact ids), each call is one model action, one Envelope and one receipt.
They are served inside the ADK and never sent to the Echo gate. (The gate's own `echo.bot.*` ids are a different
system; this family deliberately lives under `echo.adk.`.)

| Capability | Tier | Params | `data` of the Envelope |
|---|---|---|---|
| `echo.adk.computer.exec` | 1 | `argv*:[string]` (1..64, no shell), `cwd?` (workspace-relative), `timeout_s?` (1..600, default 60) | `ok` (exit 0 and not timed out), `exit_code`, `stdout`, `stderr`, `timed_out?` |
| `echo.adk.computer.fs.read` | 0 | `path*`, `offset?` (bytes, default 0), `max_bytes?` (1..64000, default 16000) | `content`, `offset`, `next_offset`, `size`, `eof`, `how?` |
| `echo.adk.computer.fs.write` | 1 | `path*`, `content*` (text, <= 60000 chars), `append?` | `path`, `bytes_written`, `append` |
| `echo.adk.computer.browser.fetch` | 1 | `url*` (public http/https, no credentials), `timeout_s?` (1..120, default 30) | `ok` (status 2xx/3xx), `status`, `content_type`, `final_url`, `body` |

- **Binding.** The computer is the one that belongs to the run's `bot_id`, which the service sets for a bot turn.
  A param that tries to name a computer (`bot_id`, or any undeclared key) is `denied`. A run that is not a bot turn
  (`POST /runs`) is `denied`: "this run is not a bot turn, so it has no computer". Group turns are bot turns.
- **Paths** are relative to the bot's workspace: no leading `/` or `~`, no `..`, no backslash, no control characters,
  at most 512 characters. `.echo/` is the service's own area inside the workspace: readable, not writable by the bot.
- **URLs**: literal loopback, private, link-local and `localhost`/`.local`/`.internal` hosts are refused by the ADK;
  the backend must refuse names that *resolve* to such addresses and must give a computer no network unless it was
  provisioned with one.
- **Nothing is cut.** `stdout`, `stderr` or `body` longer than 8000 characters is stored whole in the bot's workspace
  (`.echo/outputs/<run_id>-<step>.stdout|.stderr`, `.echo/fetch/<run_id>-<step>.body`); the Envelope then carries the
  first 8000 characters plus `<name>_complete:false`, `<name>_bytes`, `<name>_path` and `<name>_how`. `fs.read` pages
  any file: repeat with `offset = next_offset` until `eof`. If the output cannot be stored it is returned whole.
  (The runner still shortens what it replays to the *model* at 24000 characters per result; the Envelope in
  `GET /runs/{id}` is complete.)
- **Results and refusals.** A malformed request is a `denied` envelope with `data.code:"invalid"`; nothing ran and the
  lease is not consumed. A computer that answers "no" (missing file, no network, non-zero exit, timeout) is an
  `allowed` envelope with `ok:false`, so the bot can react. A backend failure ends the run `failed` /
  `unavailable` with `provider:"echo-computer"`.
- **Tiers.** `fs.read` is tier 0; `exec`, `fs.write` and `browser.fetch` are tier 1, because their effect is confined
  to the bot's own computer. A lease made through this API has no `grant_ref`, so tier 2 would make them unusable by
  any bot. This tiering is the builder's proposal, not a value verified with `echo.caps.detail` (these ids do not
  exist at the gate).
- **Restart.** The in-flight marker covers these calls: a command interrupted by a restart is never run again.
- **`DELETE /bots/{id}`** destroys the bot's computer first. If that fails the answer is
  `503 {error:"unavailable", provider:"echo-computer"}` and the bot is kept.

**The backend** (`echo_adk.core.computer.ComputerBackend`) is five methods keyed on `bot_id`:
`exec(bot_id, argv, *, cwd, timeout_s) -> ExecResult`, `read_file(bot_id, path, *, offset, max_bytes) -> FileChunk`,
`write_file(bot_id, path, content, *, append) -> int`, `fetch(bot_id, url, *, timeout_s) -> FetchResult`,
`destroy(bot_id)`. Its duties (one computer per bot, symlink-proof confinement, no shell, no host environment, no
credentials, no network by default, complete output) are written on the protocol. **echo-adk ships no backend that
runs anything**: only the protocol, the broker and an in-memory fake used by the tests.

### Optional bearer token (off by default)

The frozen contract has no authentication and that remains the default. When the service's environment sets
`ECHO_ADK_API_TOKEN` (the variable name is configurable with `ECHO_ADK_API_TOKEN_ENV`; the value must be at least 24
characters), every route except `GET /health` requires `Authorization: Bearer <token>` and answers
`401 {error:"gated", message, needs:"Authorization: Bearer <token>", how}` with a `WWW-Authenticate: Bearer` header
otherwise, including for unknown routes. Switching it on is a change every consumer has to follow (Prime, the bridge);
that decision is the owner's, which is why it ships off.

