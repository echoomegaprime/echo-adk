# Deploying echo-adk-api on FORGE

`echo-adk-api` is a loopback-only service (`127.0.0.1:8378`) consumed by Echo Prime on the same host. It
needs: Python >= 3.10 (FORGE has 3.12.3), the Echo SDK gate on `127.0.0.1:8000`, and a loopback
OpenAI-compatible model endpoint for the `qwen-local` lane (the fleet's Ollama on `127.0.0.1:11434`, model tag
`huihui_ai/Qwen3.8-abliterated:27b`; both set in the unit).

## Install

```bash
# as forge
cd /home/forge
git clone https://github.com/echoomegaprime/echo-adk.git
cd echo-adk
python3 -m pip install --user -e .            # or run from the checkout: python3 -m echo_adk.cli ...
python3 -m echo_adk.cli validate agents/      # exit 0, "ok": true

# as root
install -d -o forge -g forge -m 0750 /var/lib/echo/echo-adk
install -m 0644 deploy/echo-adk-api.service /etc/systemd/system/echo-adk-api.service
install -d -m 0750 /etc/echo
# the ONLY place the gate key lives for this service; never in git, never in the unit.
# Mint a dedicated SDK key in arcanum_sdk.sdk_keys with scopes_json limited to the read scopes the shipped
# agents use (knowledge.read, docs.read, caps.read, monitor.read) and write it here:
umask 077; printf 'ECHO_ADK_GATE_KEY=%s\n' "<scoped sdk key>" > /etc/echo/echo-adk.env
chown root:forge /etc/echo/echo-adk.env; chmod 0640 /etc/echo/echo-adk.env
systemctl daemon-reload
systemctl enable --now echo-adk-api
```

Only fall back to the sovereign key (`/home/forge/.echo_sovereign_key`) for a short smoke test, and rotate to the
scoped key before leaving the service enabled.

The unit is hardened for the `qwen-local` lane: `IPAddressDeny=any` (loopback only) and `ProtectHome=read-only`
mean the CLI lanes (`claude`, `codex`, `grok`, `argon`) cannot reach the network or their `$HOME` login stores
from inside this service. That is the intended FORGE posture; CLI lanes are for workstation use of `echo-adk run`.
`ReadWritePaths` covers the state dir and `/home/forge/echo-adk/agents` because `POST/PUT/DELETE /agents`
write `<agents-dir>/<name>.json`.

## Verify

```bash
curl -s http://127.0.0.1:8378/health | python3 -m json.tool
# {"ok": true, "service": "echo-adk-api", "profile": "ECHO_ADK", ..., "status": "ok",
#  "lanes": [{"name": "default", "endpoint": "...", "model": "...", "reachable": true, "model_present": true, ...}]}
# "status": "degraded" means the default model lane is down or does not serve its tag: runs would fail.
curl -s -o /dev/null -w '%{http_code}\n' 'http://127.0.0.1:8378/health?strict=1'   # 200 healthy, 503 degraded
curl -s -X POST http://127.0.0.1:8378/runs -H 'Content-Type: application/json' \
  -d '{"agent":"forge-steward","prompt":"How is node forge?"}'
# {"run_id": "<32 hex>", "status": "queued"}
curl -s http://127.0.0.1:8378/runs/<run_id> | python3 -m json.tool   # steps, proof.verdict
journalctl -u echo-adk-api -n 50 --no-pager                            # JSON lines; ECHO_ADK_DEBUG=1 for more
ss -tlnp 'sport = :8378'                                               # 127.0.0.1 only
```

## Operate

| Need | Command |
|---|---|
| Restart after a code pull | `sudo systemctl restart echo-adk-api` |
| Extend the capability registry | drop `capabilities.json` (`{"capabilities":[...]}` or `{"caps":[<echo.caps.detail payloads>]}`) into `/var/lib/echo/echo-adk/` or set `ECHO_ADK_CAPS_FILE`, then restart |
| Change the model endpoint / tag | `ECHO_ADK_MODEL_ENDPOINT` (loopback only) / `ECHO_ADK_MODEL_NAME` in the unit; a value in `/etc/echo/echo-adk.env` wins over the unit, so check that file for the same names (names only, never print it) |
| Check the model lanes without starting anything | `python3 -m echo_adk.cli lanes` with the service's `ECHO_ADK_MODEL_*` variables: prints each lane, exit 0 only when the default lane answers and serves its tag |
| Add a stand-in lane | `ECHO_ADK_MODEL_FALLBACKS='[{"endpoint":"http://127.0.0.1:<port>","model":"<tag>"}]'` in the unit; used only while the default lane's probe fails, and recorded on every model step |
| Refuse to start on a dead lane | `--strict-lanes` on `serve` or `ECHO_ADK_LANES_STRICT=1` (exit 2 listing what is unreachable or missing). Off by default so a reboot does not crash-loop the service while Ollama is still loading |
| Raise/lower the service daily cap | `ECHO_ADK_DAILY_CAP_USD` (default 200) in `/etc/echo/echo-adk.env` |
| Require a token on the loopback API | put `ECHO_ADK_API_TOKEN=<random, 24+ chars>` in `/etc/echo/echo-adk.env` (never in the unit or in git) and restart; every consumer (Prime, the bridge) must then send `Authorization: Bearer <token>`. `/health` stays open. Off unless the variable is set |
| SQLite WAL | checkpointed every `ECHO_ADK_WAL_CHECKPOINT_S` seconds (default 300) and on a clean stop, so `echo-adk.sqlite3` alone is current to within that interval |
| Ledger / proofs / memory | `/var/lib/echo/echo-adk/{ledger,proofs,memory}/`, SQLite `echo-adk.sqlite3` (WAL) |
| Rollback | `git -C /home/forge/echo-adk checkout <previous sha> && sudo systemctl restart echo-adk-api`; state is forward-compatible within 0.x |

Port 8378 is the contract default (Prime `adk.baseUrl`/`bots.baseUrl`). Register it in the FORGE port
registry before enabling so the port guard does not flag it (see the FORGE port-drift note in the fleet
memory).

## Placement

CPU-light: the service runs no inference itself; the `qwen-local` lane calls the already-running loopback
Qwen endpoint. `MemoryHigh=300M / MemoryMax=400M` keep it well under the FORGE gate budget (#31853).
