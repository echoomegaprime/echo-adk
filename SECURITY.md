# Security

echo-adk binds an agent loop to Echo's existing governance. Five rules are enforced in the core, by
construction, and adapters can only narrow them.

| # | Rule | Where it lives |
|---|---|---|
| R1 | **Agents never hold tokens.** Model paths are a credential-free loopback origin (`LoopbackModel`, `validate_endpoint`) or a vendor CLI whose child environment is allowlisted and drops anything matching `KEY\|TOKEN\|SECRET\|PASSWORD\|CREDENTIAL` (`child_env`). Models config refuses `api_key`-shaped fields. The gate key is read from one environment variable at call time (`ECHO_ADK_GATE_KEY`, name configurable via `ECHO_ADK_GATE_KEY_ENV`), never stored, logged or written. | `echo_adk/core/models.py`, `echo_adk/core/broker.py` |
| R2 | **No silent fallback.** A missing, signed-out, timed-out or unreadable provider raises `ProviderUnavailable(provider)` ("...; no fallback was used") and ends the step. Nothing retries against another model or provider; the ADK adapter never enables model routing or `RetryConfig`. A *configured* fallback lane (`ECHO_ADK_MODEL_FALLBACKS`, empty by default, loopback and credential-free like every lane) is chosen only before a run starts, only when the default lane's health probe has failed, and is written into every model envelope of that run (`data.lane`) and into the log; it is never a retry of a failed call. | `echo_adk/core/models.py`, `echo_adk/core/lanes.py`, `echo_adk/core/runner.py`, `echo_adk/adk/model.py` |
| R3 | **Scoped broker.** A Lease lists exact capability ids (no `*`), has a TTL and `max_uses`; the local lease check runs before any network call. Tier >= 2 additionally needs a `grant_ref` (ESH signed grant / SOL broker grant). The gate's own tier/HMAC checks remain the backstop. | `echo_adk/core/types.py` (`Lease`), `echo_adk/core/policy.py`, `echo_adk/core/broker.py` |
| R4 | **Proof gates.** Every run emits a `Proof` (`events_sha256` over the envelopes, actions, verdict). Ledger lines are append-only JSONL. | `echo_adk/core/runner.py`, `echo_adk/core/ledger.py` |
| R5 | **Fail-closed.** The capability registry is default-deny: unknown capability, unknown tier, missing schema, missing lease, secret-shaped parameter, out-of-budget call -> `denied`/`gated` envelope, never execution. Every envelope is `untrusted: true`; capability output never drives a later command on its own. | `echo_adk/core/policy.py`, `echo_adk/adk/toolset.py`, `echo_adk/adk/plugin.py` |

Additional posture:

- The API (`echo_adk.api`) binds to loopback only and refuses any other host at both the CLI and the socket. By default that is its only access control: any local process can call it. Setting `ECHO_ADK_API_TOKEN` (the variable's name is configurable with `ECHO_ADK_API_TOKEN_ENV`) makes every route except `/health` require `Authorization: Bearer <token>`; the token is read from the environment per request, compared in constant time, never stored on an object, logged or echoed, and must be at least 24 characters.
- Every string that leaves the process (ledger, API, MCP, logs) passes `redact()` (key/token/secret/password assignments, `Bearer` tokens, common token shapes, private key blocks). Secret-named fields are wiped outright.
- echoBots share nothing: one Lease per turn, one memory scope per bot (`bot:<id>`), no tokens, and no shell or browser unless the service is given a `ComputerBackend`. With one, the `echo.adk.computer.*` capabilities reach **that bot's own computer only**: the bot is taken from the run's `bot_id`, never from model params; a run that is not a bot turn is refused; paths are workspace-relative with no `..`; fetches to loopback, private and link-local addresses are refused; every call is an Envelope with a receipt. The isolation of the computer itself (container, network, no host environment, no credentials) is the backend's duty and is spelled out on the `ComputerBackend` protocol. `DELETE /bots/{id}` removes the record, the computer, messages, runs, ledger/proof files, memory, resume audit and spend.
- Cost: per-run budget clamped to the lane and the service caps (120 calls, 5 USD, 4800 s), per-bot `daily_cost_cap_usd <= 5` (turn refused with `budget_exceeded`), service-wide daily cap `ECHO_ADK_DAILY_CAP_USD` (default 200 USD).
- Headless everywhere. Structured JSON logs on stderr; `ECHO_ADK_DEBUG=1` adds debug records (never credentials).

## Reporting

Report vulnerabilities privately to Echo Prime Tech LLC through the repository's GitHub security advisories
(Security tab -> Report a vulnerability). Do not open a public issue for a secret leak or a policy bypass.
Include the envelope(s) or ledger lines that demonstrate the problem; they are already redacted.
