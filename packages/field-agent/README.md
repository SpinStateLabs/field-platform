# field-agent

Client SDK: put a Python agent under FIELD governance in a few lines —
sentinel-checked actions, metered LLM usage, kill-switch liveness. A
**client, not an authority**: it adds ZERO new power; every decision is made
server-side, and the SDK's only local capability is refusal (raising before
ungoverned work runs). **FIELD letter:** all five (client edge).
**Exec owner:** CTO.

```python
from field_agent import FieldAgent, ActionBlocked, ActionEscalated, AgentKilled

agent = FieldAgent("invoicing-agent", token_id=TOKEN, heartbeat_max_age=30.0)

@agent.governed("draft invoices")            # hook 1: ACTIONS
def draft_invoice(row): ...

agent.ensure_alive()                         # hook 3: LIVENESS (halts if killed)
agent.checkin()                              # hook 3: LIVENESS check-in (POST; records last_seen)
resp = client.messages.create(...)
agent.report_usage_from(resp, note="INV-001")  # hook 2: USAGE (strict)
```

A gateway or other process that wants only the standard library in its FIELD
client, against one estate URL, uses `FieldClient` instead of the facade:

```python
from field_agent.field_client import FieldClient, FieldStop, Escalated

field = FieldClient(ESTATE_URL, "my-gateway-agent", TOKEN_ID,
                    shared_secret=SECRET)    # sent only over https or to a loopback/private address
try:
    field.guard("open report pull request")  # kill-switch first, then /sentinel/check; never retries
    do_the_write()
    field.report_usage("claude-sonnet-5-5", input_tokens, output_tokens)  # Unmetered unless 200/201
except Escalated:
    ...                                      # a human holds it; this client will not re-check that action
except FieldStop as stop:
    ...                                      # Halted / Blocked / Unmetered: stop, report stop.verdict
```

## What's here

| Module | Provides |
|---|---|
| `field_agent.FieldAgent` | facade: `check` / `governed` / `report_spend` / `report_usage[_from]` / `heartbeat` / `checkin` / `ensure_alive` / `cross` |
| `field_agent.actions` | pure re-export of `conformance_sentinel.governed` — `Governor`, `@governed`, `ActionBlocked`, `ActionEscalated` (the sentinel's own classes, identity-tested) |
| `field_agent.usage` | `UsageClient`, `extract_usage()` (Anthropic response → token counts), typed report models |
| `field_agent.liveness` | `LivenessClient`, `Heartbeat` |
| `field_agent.federation` | `FederationClient` (`FIELD_FEDERATION_URL`), `CrossingBlocked`; `cross()` ASKS federation-broker `POST /crossing` for a decision — it never relays or carries cross-org traffic |
| `field_agent.errors` | `AgentKilled` ⊃ `HeartbeatUnreachable`, `UsageReportError` ⊃ `NoSpendCapError`, `BootstrapError` |
| `field_agent.field_client` | `FieldClient` (re-exported with its base stop `FieldStop`): a stdlib-only client for ONE path-routed estate URL (`/sentinel`, `/governor`, `/killswitch`) with the five fail-closed rules of `rest-api.md` built in. `guard(action)` (heartbeat, then `/check`) returns the `Verdict` on ALLOW and otherwise raises `Halted` / `Escalated` / `Blocked`; `report_usage(...)` raises `Unmetered` unless the governor answered 200/201. Lifted from `SpinStateLabs/cost-optimizer` (817aace, decision P28(c)) for FIELD-guarded gateways (deploy guide pattern D); two changes since the lift (C-53): an empty `ProxyHandler` so an environment proxy never receives `x-field-auth`, and a 64 KiB bound on the reply read. The source copy has the same two gaps (not edited from here). C-W7-09 (ADR-0180 P1) added cost-optimizer's `estate_usage(start, end)` (one fail-closed read of every agent's `usage.recorded` events from the sealed ledger, `GET /ledger/events`, returning `UsageRecord`s or raising `FieldClientError` with no partial data), with this module's transport checks on its path and a 64 MiB reply cap of its own (`MAX_LEDGER_BYTES`; the other three calls keep 64 KiB). The real spend-governor does not write `payload.cache_read_tokens` (or any cache-write count) today; per ADR-0180 P7a (owner ruling 2026-12-12) `estate_usage` returns those records with `cache_read_tokens` None and `not_computable` naming it (no zero assumed, no cost from it), while a present but invalid count still fails the read (`tests/test_field_client.py`, contract test). Fix round after red-team review: a repeated `Link` / `X-Total-Count` header, a `rel` list holding `next` (RFC 8288), a repeated hash or event_id, a repeated JSON key, a count above `MAX_COUNT` (the governor's own bound), a body of more than `MAX_STRUCTURE` values (refused before parsing), a non-ASCII `X-Total-Count`, a timestamp that overflows, and a call that outlives the client `deadline` (default: the `timeout`; all calls) all fail closed. Second fix round: a `deadline` or `timeout` above `threading.TIMEOUT_MAX` is refused at construction; a call abandoned at its deadline shuts its socket even while the server is still sending headers (the default opener hands its sockets to the call; an injected opener that hangs before returning a reply is a residual); `hash` and `payload.event_id` must be non-empty exact strings (no surrounding whitespace, never case-folded), so an int, empty, missing or padded one fails the read. Third and fourth fix rounds: a stalled TLS handshake leaves no call thread; the deadline only shuts a call's sockets (it never closes or detaches a descriptor another thread may own, which let an abandoned TLS object use an unrelated connection's descriptor) and each socket waits in 0.1 s ticks that look at the call's abort flag, so the thread ends within about a tick of the deadline on Linux and Windows; a DNS lookup or connect in progress, a send blocked on a full buffer and a custom opener that hangs before it returns can outlive the deadline up to `timeout` (the call still fails closed), and a Windows `localhost` is tried as `::1` then `127.0.0.1`; `deadline` and `timeout` are read once per call; a hash or `payload.event_id` is 1 to 128 characters of `A-Z a-z 0-9 . _ : -` (vectors version 5). Vectors for every rule and the usage read: `contract/field-client-vectors.json`, run by `tests/test_field_client_vectors.py` |
| `field_agent.bootstrap` | operator-side `register()` / `mint()` — deliberately NOT re-exported; agents don't self-authorize |
| `field_agent.canary` | v1.2 X3 canary agent, NOT re-exported: `python -m field_agent.canary serve` (the GB10 `canary-agent` compose service, profile `x3`: `POST /halt`, `GET /status`, `GET /health` on :8090) and `python -m field_agent.canary x3-check --agent canary-gb10` (the X3 live check, run inside the kill-switch container) |
| `examples/` | copy-paste `agent_template.py` + one sample per hook + a raw-REST equivalent; `examples/run_all.sh` runs the lot against an ephemeral stack |

## Environment

Defaults below are the defaults for a local single-host run; they say nothing about either estate. An explicit constructor argument (`base_url=`, `registry_url=`, `delegation_url=`) always wins over the variable.

| Variable | Default | Read by |
|---|---|---|
| `FIELD_REGISTRY_URL` | `http://127.0.0.1:8001` | `bootstrap.register` |
| `FIELD_DELEGATION_URL` | `http://127.0.0.1:8003` | `bootstrap.mint` |
| `FIELD_KILLSWITCH_URL` | `http://127.0.0.1:8005` | `LivenessClient` |
| `FIELD_GOVERNOR_URL` | `http://127.0.0.1:8006` | `UsageClient` |
| `FIELD_FEDERATION_URL` | `http://127.0.0.1:8010` | `FederationClient` (`DEFAULT_FEDERATION_URL`) |
| `FIELD_LEDGER_URL` | none (must be set) | `canary x3-check`, which refuses with exit 2 when this, `FIELD_KILLSWITCH_URL` or `FIELD_REGISTRY_URL` is unset |
| `FIELD_SHARED_SECRET` | unset (no header sent) | `AuthedClient`: sent as `x-field-auth`, read on every request |
| `FIELD_CANARY_AGENT_ID` | `canary-gb10` | `canary serve` (`--agent-id`) |
| `FIELD_CANARY_HOST` | `0.0.0.0` | `canary serve` (`--host`) |
| `FIELD_CANARY_PORT` | `8090` | `canary serve` (`--port`) |
| `FIELD_CANARY_WORK_EVERY` | `5.0` seconds | `canary serve` (`--work-every`) |
| `FIELD_CANARY_HEARTBEAT_EVERY` | `0.0` seconds (off) | `canary serve` (`--heartbeat-every`) |

## CLI

```
fieldagent version
fieldagent heartbeat AGENT_ID                       # read-only poll; exit 1 killed/unknown/unreachable
fieldagent checkin AGENT_ID                         # POST a check-in; exit 1 killed/unknown/unreachable
fieldagent check AGENT_ID "action" [--token-id T] [--irreversible]     # exit 0 ALLOW / 1 BLOCK / 2 ESCALATE; a rate-limited BLOCK also prints "retry_after_seconds: N" on stderr
fieldagent cross AGENT_ID --org ORG --scope S --data-class D --manifest m.yaml [--direction outbound|inbound] [--counterparty-agent-id A] [--signature B64]   # exit 0 ALLOW / 1 BLOCK or broker unreachable
fieldagent report-usage AGENT_ID --model M [--input-tokens N] [--output-tokens N] [--cache-read-tokens N] [--note TEXT]   # token counts default to 0; exit 3 on rogue findings, exit 1 if the report did not land
fieldagent mint AGENT_ID --granted-by HUMAN --scope "read timesheets" --ttl-seconds 3600
```

## Enforced vs. Declared

A governance product that overclaims has already failed. This table is exact.

| Guarantee | Status | How |
|---|---|---|
| Actions behind `check()`/`governed()` run only on ALLOW; BLOCK/ESCALATE raise before the callable executes | **Enforced in code** | reused `conformance_sentinel.governed.Governor`; test proves the decorated body never runs on BLOCK |
| Sentinel unreachable ⇒ action blocked | **Enforced in code** | `Governor.check` fail-closed branch, pinned here by `test_adversarial_sentinel_down_blocks` (this branch had no test before this package) |
| Killed or **unknown** agent halts at `ensure_alive()` | **Enforced in code** | kill-switch answers `killed=true` for unknown agents; `AgentKilled` raised; adversarial tests |
| Kill-switch unreachable ⇒ halt | **Enforced in code** | `HeartbeatUnreachable` **subclasses** `AgentKilled` — `except AgentKilled` cannot fail open on an outage |
| Failed or uncapped usage report raises — no silent unmetered spend | **Enforced in code** | strict `report_usage`; governor 404 ⇒ `NoSpendCapError`; tests |
| A rate-limited BLOCK tells the agent when to retry | **Enforced in code** | `ActionBlocked.retry_after` (the sentinel's own class, re-export identity unchanged) reads the verdict's `retry_after_seconds`, equal to the governor's value; `fieldagent check` prints it and still exits 1 (`tests/test_throttle_sdk.py`) |
| `report_spend(action=…)` feeds that action's rate window; THROTTLED comes back on the returned status | **Enforced in code** | `action` sent only when set (a pre-D1 governor forbids the key); `SpendStatusLite.retry_after_seconds` (`tests/test_throttle_sdk.py`). Every checked action is already counted by the sentinel: report cents for it, not `actions` (option B) |
| Cross-org work behind `cross()` proceeds only on the federation-broker's ALLOW; BLOCK raises `CrossingBlocked` carrying the verdict and clause | **Enforced in code** | `FederationClient.cross`; only an exact `ALLOW` returns (`tests/test_federation_sdk.py`) |
| Federation-broker unreachable or no decision ⇒ crossing refused | **Enforced in code** | `CrossingBlocked(verdict=None)`, 'federation-broker unreachable — failing closed'; no clause invented |
| The cross-org call the agent makes after ALLOW stays inside the envelope it asked about (scope + data class) | **Declared only** | the SDK asks for a decision and returns; it never relays or inspects the traffic that follows, and an agent that crosses without asking is invisible to the broker |
| The outbound manifest `cross()` presents is the agent's registered one | **Declared only** | self-presented; the broker does not check it against the registry's `manifest_ref`, and outbound is not signature-checked |
| Every SDK HTTP call carries `x-field-auth` when the secret is set | **Enforced in code** | `auth_headers()` merged per request (`_transport.AuthedClient`); secret-estate test shows a bare client 401s where the SDK succeeds |
| An agent that never calls the SDK is governed | **Declared only** | cooperative perimeter — the SDK adds zero coverage to non-callers; compensation: the sentinel reads the registry on every `/check`, so any governed entry point still gates a killed agent |
| A check-in makes the agent visible to the kill-switch's `GET /liveness` | **Enforced in code** | `checkin()` POSTs `/heartbeat/{agent}`; tests assert `heartbeat()` writes nothing and `checkin()` records `last_seen`, and that a killed or unknown agent's check-in still answers `killed: true`. Whether a deployed agent or skill calls it is a deployment fact, recorded outside this repository (dated entries in `STATE.md`); this table states only what the code and tests prove |
| A recent check-in means the agent is healthy | **Declared only** | it records that *something* POSTed with that agent id at that instant — not that the process is doing its work, and not that a stale agent is dead |
| In-flight work stops between heartbeats | **Declared only** | the halt happens at the next `check()`/`ensure_alive()`; latency is bounded by `heartbeat_max_age` or the agent's own cadence, not zero |
| Reported token counts are truthful | **Declared only** | self-reported; route LLM calls through force-gateway `/v1/messages` + `x-field-agent-id` for observed metering |
| X3 canary: `POST /halt` without `x-field-kill-origin: kill-switch` changes nothing | **Enforced in code** | 403 for a missing, wrong or reason-only header; `/status` stays `halted: false` and the work loop keeps ticking (`tests/test_canary_agent.py`) |
| X3 canary: a halt answers 200 echoing the nonce from the kill reason, stops the work loop and the process NEVER exits | **Enforced in code** | the halt and the work tick share one lock, so no tick runs after the 200; a real `python -m field_agent.canary serve` subprocess is still running and serving `/status` after two halts; `/status` carries the latest nonce and the first halt's `since` |
| X3 canary: the real kill-switch calls it and the canary reports the kill's nonce | **Enforced in code** (tests); **not yet live** | the real kill-switch app, the real `manifests/canary-gb10.yaml` and `FIELD_KILL_ENDPOINT_ALLOWLIST=canary-agent`, over a real socket (name resolution is the only substitution): kill `x3-<nonce>` ⇒ `called` and `/status` halted with that nonce; revive ⇒ +1 `kill.revive`; drill ⇒ `endpoint_confirmed_ms`; allowlist unset ⇒ never called. On the GB10 only after A6 and `x3-check` exit 0; on Fly not until D7 |
| X3 canary: the halt came from an authorised caller | **Declared only** | `x-field-kill-origin` is a marker, not authentication: anything that can reach `canary-agent:8090` can halt the canary. No published port, so on the GB10 that is the compose network |
| `token_id` is valid and scoped for the action | **Declared only** (client-side) | the SDK carries an opaque id; validation is enforced by delegation-authority + sentinel, not here |
| `FieldClient` rule 1: sentinel unreachable, any non-200, a non-JSON body or a decision outside ALLOW/BLOCK/ESCALATE (including a non-string) ⇒ BLOCK | **Enforced in code** | `tests/test_field_client.py` (source tests ported + the real sentinel's `D.scope` BLOCK raises `Blocked`) |
| `FieldClient` rules 2 and 4: kill-switch unreachable, non-200, or anything but an explicit `killed: false` ⇒ halted; the real kill-switch's `killed: true, status: unregistered` for an unknown id halts before any `/check` | **Enforced in code** | `guard()` asks the kill-switch first and raises `Halted`; contract tests against the real kill-switch app (unknown id, killed id) |
| `FieldClient` rule 3: governor unreachable, any status but 200/201 (the real governor's no-cap 404 included), or an invalid record (empty model, negative, bool or non-int counts) ⇒ `Unmetered`; an invalid record is never sent | **Enforced in code** | contract test against the real governor's 404; a governor that would accept anything still never sees an invalid record |
| `FieldClient` rule 5: an ESCALATE raises `Escalated` and that action is never re-checked by the same client instance | **Enforced in code** | one `/check` for three `guard()` calls, on the fake estate and on the real sentinel's `E.escalation_trigger` |
| `FieldClient` never follows a redirect and never sends the secret over plain http to a public host | **Enforced in code** | `NO_REDIRECT` opener: a 302 whose target would answer ALLOW still BLOCKs and the target is never contacted; the constructor refuses a secret for `http://` unless the host is loopback/private/`localhost` |
| `FieldClient` imports only the standard library | **Enforced in code** | AST test over the module's imports, a test that the checker reports a planted third-party, relative, star, `__import__` and `importlib` import, and a load of the file alone with `python -I -S` (the package facade still imports httpx etc. when a caller imports through `field_agent`) |
| `FieldClient.estate_usage`: unreachable, non-200 (a 3xx included), a body that is not a list, a page-of-more marker, a count that differs from `X-Total-Count`, a repeated, missing, non-string, empty or whitespace-padded hash or event_id, a repeated `Link` / `X-Total-Count`, a `rel` list holding `next`, a repeated JSON key, a count above `MAX_COUNT`, a malformed event, a reply over its cap or of more than `MAX_STRUCTURE` values, or a call past the client `deadline` ⇒ `FieldClientError` (check ⇒ BLOCK, heartbeat ⇒ killed, usage ⇒ `Unmetered`), nothing returned; an absent cache count is not computable (None), never a zero (ADR-0180 P7a) | **Enforced in code** | `tests/test_field_client_estate_usage.py` (cost-optimizer's tests, ported), `tests/test_field_client_estate_usage_hardening.py` (red-team fix round: RFC 8288 table, measured memory bound, wall-clock deadline, P7a), `tests/test_field_client_p1a_estate_usage.py` (each transport check on that path), `contract/field-client-vectors.json` (the `U` and `T` vectors) |
| `FieldClient`'s escalation memory survives a restart | **Declared only** | it is an in-memory set per instance; a new process or a new instance checks the action again, and the sentinel decides again |

## LIMITS

- The SDK is a client, not an authority. It cannot grant, extend, or launder
  power; its only local capability is refusal.
- Self-reported usage trusts the reporter. The force-gateway path removes
  that trust but is optional and documented, not defaulted.
- `cross()` asks; it does not relay. Outbound crossings skip the signature
  step (the contract key is the counterparty's), so outbound authenticity
  rests on our own registry and deploy controls.
- `retry_after` is advice, not a timer: the SDK never sleeps or retries on
  its own, and a retry after it can still BLOCK if other callers of the same
  action filled the window meanwhile.
- A token burst BLOCKs every checked action, not just LLM calls. With a
  usage policy `token_rate_limit` (the plugin's `bootstrap_operator.py`
  installs 200 000 tokens/hour), `report_usage` rows that exhaust the window
  make the governor THROTTLED for every action, so behind an enforcing
  sentinel each `check()` raises `ActionBlocked` (`E.rate_limit`, with
  `retry_after`) until the window ages out. Before D1 the same burst raised
  `ActionEscalated` (the open `rogue_burst` escalation) until a human
  resolved it; resolving it no longer lifts the BLOCK early.
- No background liveness thread — a daemon thread can only set a flag the
  main thread might never read (a Declared guarantee wearing an Enforced
  costume). Liveness is checked lazily; a busy loop that never calls the SDK
  is invisible until its next governed action, which the sentinel still
  blocks post-kill.
- `checkin()` is still lazy and caller-driven: there is no timer. An agent
  that stops calling it looks stale, and an agent that calls it in a loop
  while doing nothing useful looks live. Stale is a prompt to investigate,
  never proof of death; live is never proof of health.
- `POST /heartbeat/{agent}` exists only on kill-switch v1.2 and later
  (`kill_switch/api.py`, the check-in route and its module docstring). Against
  an older kill-switch image it answers 404 or 405 and `checkin()` raises
  `HeartbeatUnreachable` (fail closed); use `heartbeat()`/`ensure_alive()` as
  the halt gate there. Which image an estate runs is not stated here: it is
  recorded outside this repository (dated entries in `STATE.md`).
- **The X3 canary's halt is sticky and proves the canary only.** A kill-switch
  `/revive` flips the registry, not the process: `canary-agent` stays halted
  until its container restarts. `outcome: called` plus `/status` halted with
  the kill's nonce proves the signal path to THIS process; it says nothing
  about whether a business agent that receives a signal stops. Heartbeat
  polling is off by default and, when on, halts on an unreachable
  kill-switch too (fail closed), which a kill-switch restart triggers.
- Sync `httpx` only; async agents wrap calls in a thread for v0.1.
- `FieldClient` is a second client, not a replacement for the facade: it
  speaks only to a path-routed estate (`prefixes` overrides the three
  paths), sends no operator identity headers, has no `checkin()`, `cross()`
  or rogue-usage parsing, and its `Escalated` messages still say the item
  "waits for Don" (kept byte-identical to the source). Importing it as
  `field_agent.field_client` runs the package `__init__`, which needs the
  package's dependencies; a process that must stay stdlib-only can vendor
  the single module file, which imports nothing else from the package.
- The package depends on `conformance-sentinel` for `governed.py` (reuse,
  never reinvent). That module imports only httpx + field_core, but the
  package dep would pull service deps from an index; the monorepo installs
  with `--no-deps` so only editable-install order matters. Promoting
  `governed.py` into field-core is a v0.2 refactor.
- `bootstrap.register/mint` exist for demos and operators; `granted_by` is a
  recorded string — operator authn is out of v0.1 scope (same line
  kill-switch draws).
