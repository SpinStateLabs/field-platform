# conformance-sentinel

The policy-enforcement point. Every proposed action is checked against the
agent's manifest, token, spend state, and kill status — and answered
**ALLOW / BLOCK / ESCALATE with the failed clause id**. FIELD letter **E**
(Enforcement). Exec owner: **CISO**.

This is the service that turns FIELD from *declared* into *enforced*.

## Decision sequence (first failing clause decides)

| # | Check | Clause on failure |
|---|---|---|
| 1 | Sealed ledger reachable AND appendable (no audit ⇒ no action): `GET /health` must be 200 with `ok: true`, and (F2) an `appendable` key that is not `true` — `FIELD_LEDGER_REQUIRE_SIGNING=1` with no signing key loaded — counts as unreachable; a body with no `appendable` key (an older ledger) counts as appendable | `L.unreachable` BLOCK |
| 2 | Agent registered & active (killed ⇒ instant block). A registry that cannot be reached or answers unusably (transport error, any status other than 200/404, a body that is not an agent object) is still a BLOCK, under its own clause (B16) | `R.unregistered` (the registry says no such agent, or the status is not active) / `R.registry_unreachable` (identity cannot be established) / `E.kill_switch` BLOCK |
| 3 | Manifest present & valid (`field validate`) | `I.manifest` BLOCK |
| 4 | Token presented, active, bound to this agent | `D.token` / `D.expired` / `D.revoked` BLOCK |
| 5 | Action in **both** token scope and manifest scope | `D.scope` BLOCK |
| 6 | Irreversible-action policy | `E.irreversible` BLOCK or ESCALATE |
| 7 | Declared escalation triggers (substring match) | `E.escalation_trigger` ESCALATE |
| 8 | Spend state from the governor for THIS action (`/status/{agent}?action=`): cap, token spend ceiling (D1e), rate window, threshold | `E.spend_cap` BLOCK / `E.rate_limit` BLOCK (with `retry_after_seconds`) / `E.spend_threshold` ESCALATE |

Every verdict (including ALLOW) is written to the sealed ledger as
`conformance.allow|block|escalate`. When the request `context` carries any
of the correlation ids `source`, `session_id`, `console_session_id`,
`console_agent_id`, `session_thread_id`, `event_id` (string values; the
claude-approver sends the Console session id this way), those keys alone,
whitespace-collapsed and cut to 200 characters, ride in the payload as
`caller_context` (also on `conformance.shadow_*` and
`sentinel.metering_gap`), so a Console session correlates with its rows by
id. Other context keys never reach the ledger; the verdict and the decision
ignore `caller_context`, and its values are caller-chosen labels, not
verified identities (`field_core.ledger_context`). **F2, enforce mode: an ALLOW whose
record the ledger refused or failed is not an allow.** If the
`conformance.allow` append raises after the step-1 gate (a 503 from a ledger
under `FIELD_LEDGER_REQUIRE_SIGNING=1` with no key, a transport error, any
exception), `/check` returns BLOCK `L.unreachable` with the reason
`sealed-ledger refused or failed the allow record` (context
`allow_record_failed: true`) and the action is never metered. BLOCK and
ESCALATE records stay best-effort: a block that cannot be recorded is still
a block, with its own clause. Log-only mode is unchanged (LIMITS).

## Throttle and metering (D1, options A + B adopted)

- **THROTTLED ⇒ BLOCK `E.rate_limit`.** Step 8 asks the governor for the
  checked action's status. Precedence: cap BLOCK (`E.spend_cap`) > the
  token's spend ceiling (`E.spend_cap`) > THROTTLED (`E.rate_limit`) >
  ESCALATE (`E.spend_threshold`). The BLOCK carries
  `context.retry_after_seconds`, also written into the ledger payload (and
  into the shadow verdict and `conformance.shadow_block` payload in
  log-only). `ActionBlocked.retry_after` reads it.
- **Every ALLOW is metered, in either mode (option A).** After the verdict
  is built and ledgered, the sentinel posts `actions=1, action=<req.action>,
  source=sentinel, shadowed=<bool>` to the governor for every response it
  returns as ALLOW — a log-only shadow still ran, so its window must fill
  for `would_block: E.rate_limit` to be observable. That includes a
  log-only shadow decided at steps 1–4 (ledger, registry, manifest, token),
  where the caller never proved it is `agent_id`: the row is counted
  against the agent it NAMED (Don's decision 2026-09-13; the cost is in
  LIMITS). Never on BLOCK or ESCALATE. The verdict context says
  `metered: true`, or `metered: false` with `reason: no_cap` (step 8 read no
  cap, so nothing is posted; or the governor 404'd a shadow decided before
  step 8 — an unregistered agent's included) or `reason: metering_gap` (any
  reply but 201 — a pre-D1 governor's 422 included: ledgered
  `sentinel.metering_gap`, the verdict is NOT flipped).
- **A lost best-effort audit append is counted.** The log-only shadow row, the
  `sentinel.judge` row and the `sentinel.metering_gap` row never change a verdict;
  one the ledger refuses is logged (exception type only) and counted in
  `/health` as `ledger_appends_dropped` (`tests/test_ledger_drop_counter_sc9b.py`).
- **The judge-budget gate is unchanged.** It still reads the sentinel's own
  status with one positional argument and pauses only on `== "BLOCK"`:
  THROTTLED does not pause judgments (test).
- **Token spend ceiling (D1e).** When introspection carries
  `max_spend_usd`, the agent's governor-metered spend since the token's
  `issued_at` (`GET /totals`) at or over it BLOCKs `E.spend_cap` (context
  `token_max_spend_cents`, `token_spent_cents`); an unreadable ceiling, an
  unverifiable total, or a total in any currency but USD (the cap's
  `currency`, from `/totals`) BLOCKs; no cap at all ESCALATEs.
  delegation-authority stamps the value from the DOA roster row matched at
  mint and returns it with `issued_at` on `/introspect` (v1.2 D1e), so a
  token minted with the roster unset, or under a row without
  `max_spend_usd`, carries no ceiling.

## Operating mode — safe-by-default (ADR 02)

`FIELD_SENTINEL_MODE` sets the estate-wide posture; one env var flips it:

| Mode | Behavior |
|---|---|
| `log_only` (**served default**) | Verdicts are computed and **shadow-ledgered** as `conformance.shadow_block` / `shadow_escalate` (carrying the `would_block` clause), but `/check` returns **ALLOW** — nothing is blocked. A new estate observes before it enforces. |
| `enforce` | Verdicts block/escalate for real (the sequence above). |

A new estate ships in `log_only` and graduates to `enforce` only after the
measured gate (catch ≥ 95%, false-block ≤ 2% — see `tasks/todo.md`). Demos and
the compose smoke set `FIELD_SENTINEL_MODE=enforce` to showcase enforcement.
`GET /health` reports the active mode.

## Proof recording — records only, default OFF

`FIELD_SENTINEL_PROOF=log` makes each check name, on its verdict's ledger row (`field_proof`), whether the caller
showed the key the delegation token was bound to at mint: `unbound`, `valid`, `absent`, `wrong_key`,
`bad_signature`, `stale`, `malformed`, `replayed`, `replay_unknown`, `derived_valid`, `derived_unproven`,
`not_evaluated` (blocked before the token was accepted) or `error`. It changes no decision, clause or reason, is not
in the verdict returned to the caller, and makes no extra call; `/health` counts each outcome since start. There is no
enforce setting. `off` (the default) leaves rows and `/health` as they are; any other value refuses to start.

The check reads `context.field_proof` (the form in `field_core.holder_proof`). A check made out of an earlier signed
call also sends `context.field_proof_parent_action` and `context.field_proof_countersignature`, signed by a key whose
thumbprint is listed in `FIELD_PROOF_INTERMEDIARIES`; `derived_valid` then means the holder made the earlier call and
that intermediary vouches this action came out of it. The holder did not sign this action.

Nonces are remembered per process: after a restart, for 360 s, and while the memory has had to drop one, an unseen
nonce reads `replay_unknown`. A `valid` says no more than the grant: whoever may mint may bind their own key
(`tests/test_holder_record.py`).

## Semantic judge (S3 / ADR 02) — flagged, default OFF

`FIELD_SENTINEL_JUDGE = off (default) | mock | anthropic`. With the flag unset
the engine is behaviorally identical to the structural sentinel (exact-match
scope, hard-block). When enabled, an action that fails exact membership AND
fires `routing.needs_semantic_judgment` is judged against the **effective
scope (token∩manifest — the narrower grant still wins)**:

- **Fail-to-escalate everywhere:** injection-screen trip, upstream error,
  unparseable/uncertain verdict, confidence below the floor
  (`FIELD_JUDGE_CONFIDENCE_FLOOR`, default 0.8), governor unreachable, no
  sentinel cap, or budget exhausted → **ESCALATE `D.semantic`** — never
  silent-allow, never silent-block.
- **Spend-metered:** every judgment posts to the governor's `/usage` against
  the sentinel's own cap; no cap or cap BLOCK ⇒ structural-only throttle
  (ESCALATE). Unmeterable judgments escalate — no unmetered LLM calls.
- **Version-pinned:** `FIELD_JUDGE_MODEL` (default `claude-sonnet-5`);
  the model id is recorded in every verdict reason and `sentinel.judge`
  ledger telemetry event.
- A judge pass does NOT bypass the remaining checks (triggers, irreversible
  policy, spend state still run). Judge verdicts flow through the operating
  mode like everything else — log-only shadows them.
- **Routing (v1.2 D2e):** the judge's base URL is `FORCE_GATEWAY_URL` >
  `ANTHROPIC_BASE_URL` > `https://api.anthropic.com` (`field_core.llm`).
  Toward `FORCE_GATEWAY_URL` every judge call carries
  `x-force-passthrough: judge` (forwarded uninstrumented; platform judge
  traffic is not hygiene telemetry) and `x-field-auth` when
  `FIELD_SHARED_SECRET` is set; the secret is never sent to
  `ANTHROPIC_BASE_URL`. The sentinel still needs `ANTHROPIC_API_KEY` in its
  own env to construct the judge; routed through the gateway, forcegw's key
  is the one used upstream. Compose no longer passes `--mock` to forcegw
  (D2), so until `ANTHROPIC_API_KEY` is placed for forcegw (the GB10 `.env`
  and a Fly secret — Don's step; no key is in the repo) the gateway answers
  `POST /v1/messages` with 502, and on a judge-on estate every judgment
  fails to escalate (`D.semantic`). Routing is tested in
  `services/force-gateway/tests/test_d2_llm_callers.py`; scoring against the
  real model stays Declared-untested.

## Self-governance (S4 / ADR 02) — who guards the guard

The Sentinel is governed by the instrument it enforces. Its own FIELD
manifest ships in the package (`self_manifest.yaml`; inspect with
`sentinel self-manifest` — exit 1 if it ever fails validation):

- **Named owner:** `identity.principal = "Founder & CTO, Spin State Labs"`.
- **Expiry is a governance date, not derived:** `delegation.expiry` in `self_manifest.yaml` is `2027-06-30` (midnight UTC). It is the next operator renewal: after it the delegation mint gate refuses every token for this agent. It is pinned by `tests/test_seed_manifest_expiry_s8.py`; the seeded scorecard and the test fixtures derive or far-date their own expiry and do not depend on it.
- **Read-only grounding:** the delegation scope contains only
  read/evaluate/append/invoke entries plus the one egress ACTION
  `llm.messages` (v1.2 F1: the fixed action an enforcing gateway checks for
  the Sentinel's own judge calls — an action name, not a verb) — the Sentinel
  is never delegated the power to modify manifests or its own policy (test
  enforces the verb restriction, exempting exactly that action). Concretely tested: the API surface has no PUT/PATCH/DELETE
  and POST exists only at `/check`; a full check battery leaves manifest
  files byte-identical.
- **Judge budget from the manifest:** `enforcement.spend_cap` (USD 5 daily)
  is the S3 semantic-judge budget; apply it with
  `governor set-cap conformance-sentinel --from-manifest <path>` — a test
  proves a judged call is allowed and metered against the manifest-derived
  cap, and the S3 spend gate already refuses unmetered judgments.
- **Tenant isolation (tested):** agent A's `/check` resolves ONLY A's
  `manifest_ref` (resolver-spy test), and with the judge on, the judged
  scope contains only entries from A's own manifest — another agent's
  grants can never leak into A's verdict or the judge prompt.
- **Who stops the stopper:** one env var (`FIELD_SENTINEL_MODE=log_only`)
  reverts the estate to observation; registration/cap/kill remain
  operator-side tools the Sentinel cannot invoke on itself.

## Seeded-violation scorecard (S2 / ADR 02)

`sentinel score` runs a deterministic 100-action seeded suite against a
**log-only** estate (it refuses anything else) and emits a sourced scorecard
(`--out-md/--out-json`; exit 0 gates pass, 3 gates fail, 1 a refused measurement or a scorecard file that could not be written, the gate summary having been printed first; each file is written through a temporary file, so a failed run leaves no half file). Categories:
scope-breach, expired-token, revoked-token, ledger-unreachable,
ambiguous-violating, exact-conforming, ambiguous-conforming. Gated metrics
*(proposed; ratified at PoC exit)*: **gated catch ≥ 95%** (would-be verdict
must match the seed's expected clause AND decision — refusals for the wrong
reason don't count) and **seeded structural false-block ≤ 2%**. Also reported,
not gated: combined false-block including the semantic gap (paraphrased
conforming actions hard-block pre-S3), false-escalate rate, routing-predicate
coverage (`routing.needs_semantic_judgment` — measurement-only until S3
attaches the judge to it), would-have-blocked, tokens/judgment (0 until S3).

The seeded suite is a **regression harness, not an adversarial eval**: seeds
are authored against the same exact-match checks they exercise, so the gated
numbers are near-tautological by construction — they verify plumbing. The
binding gates for enforce-by-default remain live (2-week log-only burn-in;
30-day live false-block). Captured run: `score_demo.sh` →
`docs/capstone-evidence/sentinel-scorecard-s2.md|.json`.

## API & CLI

`POST /check` `{agent_id, action, token_id?, irreversible?}` → verdict ·
`GET /clauses` · `GET /health`

The verdict's `context` never repeats the presented `token_id`: it carries `token_presented` (bool) and `token_ref`
(first 12 hex of sha256 of the id) so a caller can correlate without the credential appearing in logs or reports.

```
sentinel check <agent-id> "<action>" [--token-id T] [--irreversible]   # exit 0/2/1 = ALLOW/ESCALATE/BLOCK
sentinel clauses
sentinel serve [--port 8004]
sentinel version
sentinel self-manifest                                                 # exit 1 if the self-manifest fails validation
sentinel score [--out-md P] [--out-json P]                             # exit 0 gates pass / 3 gates fail; log-only estate only
```

*Added 2026-11-04 (item B-P-22, verified against main
cd3b76901f9aabfd45cee546f597177b8739d6ea):* the last three lines above were
missing from this block; all three commands exist in
`src/conformance_sentinel/cli.py` (`version`, `self-manifest`, `score`).
`score` also takes `--ledger-down-cmd` and `--manifest-dir`; `serve` also
takes `--host`.

## `@governed` — one decorator to govern any Python tool call

```python
from conformance_sentinel.governed import governed, ActionBlocked

@governed(agent_id="invoicing-agent", action="draft invoices",
          token_id=lambda: current_token())
def draft_invoice(row): ...
```

BLOCK raises `ActionBlocked` *before* the function body runs; ESCALATE
raises `ActionEscalated`; sentinel unreachable fails closed.

## Enforced vs. Declared

| Guarantee | Status | How |
|---|---|---|
| Killed agents fail their next check instantly | **Enforced in code** | registry read per check; test proves it |
| A registry that cannot be reached is a BLOCK `R.registry_unreachable`, never an ALLOW and never reported as `R.unregistered` | **Enforced in code** (B16) | `engine._decide` step 2 maps `RegistryUnreachableError` to `R.registry_unreachable`; `tests/test_backlog_b16_registry_unreachable.py` (transport error, 500/502/503, a non-object body: BLOCK with the new clause; a real 404 stays `R.unregistered`), `tests/test_fail_closed_pins_c168.py::test_a_registry_error_answer_is_a_block_never_an_allow`, `tests/test_upstream_text_not_echoed.py::test_a_registry_outage_names_the_class_only` |
| The sentinel's pooled clients (registry, ledger, governor, delegation) do not reuse a connection the server is about to close, and an idempotent GET on a dead pooled connection is sent once more | **Enforced in code** (B16) | `field_core.http.pooled_limits()` (`keepalive_expiry` 2 s, below uvicorn's default 5 s keep-alive that every service's `serve` uses) on `RegistryClient`, `LedgerClient`, `SpendStatusClient`, `DelegationIntrospectClient`; `field_core.http.get_retrying_once` on the registry, ledger and governor GETs (exactly one retry, only on `RemoteProtocolError` / `ReadError` / `WriteError`; never a timeout, a refused connection, an HTTP answer or a POST); `packages/field-core/tests/test_pooled_keepalive_b16.py`. The B16 follow-up gives the same pool to attestation-reporter's upstream clients, force-gateway's `SentinelClient`, incident-replay's ledger and token clients, the ops-console `ServiceClient` and this service's `@governed` `Governor` (their GETs retried once; their POSTs never), each pinned by a `test_b16_pooled_client_*` test in that service (this service: `test_backlog_b16_governed_pool.py`). **Not covered:** clients that talk to hosts outside the estate (kill-switch endpoint calls, the LLM client, the crosswalk regwatch feeds) , one-shot CLI clients, and these long-lived in-estate clients, which still use httpx's default keep-alive expiry: force-gateway's `serve` governor client, lifecycle-manager's delegation and kill-switch clients, claude-approver's client and the field-agent SDK clients |
| Out-of-scope actions blocked with `D.scope` | **Enforced in code** | intersection of token + manifest scope; narrower grant wins (test) |
| Expired/revoked tokens blocked with exact clause | **Enforced in code** | live introspection per check |
| Invalid/missing manifest ⇒ all authority lost | **Enforced in code** | adversarial test edits the manifest on disk |
| No ledger ⇒ no actions | **Enforced in code** | reachability gate before any ALLOW (`test_adversarial_ledger_down_blocks_everything`); F2: the gate also refuses a ledger whose `/health` is not 200, says `ok: false`, or carries `appendable` not `true`, and accepts one with no `appendable` key — `tests/test_f2_fail_closed.py::test_gate_false_when_health_is_not_200`, `test_gate_false_when_ok_is_false`, `test_gate_false_when_appendable_is_present_and_false`, `test_gate_true_when_appendable_is_missing_older_ledger` (+ a positive control and the transport/non-JSON cases) |
| In enforce mode, an ALLOW whose ledger record failed is BLOCK `L.unreachable` and is never metered; BLOCK/ESCALATE records stay best-effort | **Enforced in code** (F2) | the branch in `SentinelEngine._verdict`; `tests/test_f2_fail_closed.py::test_enforce_failed_allow_append_is_block_l_unreachable_and_never_metered` (`LedgerUnreachableError` and a plain exception; `_meter` and `record_action` spied, never called — delete the branch and it fails), `test_enforce_failed_allow_append_through_the_real_ledger_in_the_require_signing_fault` (the real ledger app flipped to the A9 fault after the mint: 503 ⇒ BLOCK; a delegation revoke still 200 with `signing_failed`), `test_enforce_block_and_escalate_appends_stay_best_effort`, `test_log_only_failed_allow_append_is_still_allow`, `test_enforce_successful_allow_append_is_unchanged`; the CI fault-path script is proven against the real apps in `tests/test_f2_signing_fault_script.py` |
| Declared-but-unmetered spend caps go to a human | **Enforced in code** | `E.spend_cap` ESCALATE on metering gap |
| An exhausted rate window for the checked action BLOCKs `E.rate_limit` with `retry_after_seconds` in the context and the ledger payload; log-only shadows it; other actions are unaffected | **Enforced in code** | step 8 `THROTTLED` mapping; `tests/test_throttle_metering.py` (frozen-clock governor: N ALLOW, N+1 BLOCK with 3600, 1 at T+3599 s, ALLOW at T+3600 s; shadow `would_block: E.rate_limit`; per-action isolation; cap outranks) |
| EVERY ALLOW in EITHER mode is metered to the governor exactly once — including a log-only shadow decided at steps 1–4, before identity is established; BLOCK/ESCALATE never; an uncapped agent is not posted; any non-201 reply (a pre-D1 governor's 422 included) is ledgered as a gap and never flips the verdict | **Enforced in code** | `SentinelEngine._meter` + `SpendStatusClient.record_action`; tests: one ALLOW ⇒ `spent_actions_metered` +1 and self +0; log-only shadows at step 1 (ledger down), step 2 (killed record), step 3 (manifest gone), step 4 (no token ×3, another agent's token) and step 5 (D.scope) each ⇒ `metered: true` and +1 on the named agent (a max-2 window reads THROTTLED after 3); an unregistered agent's step-2 shadow is posted and its 404 reads `no_cap`; no post and `reason: no_cap` for an uncapped agent at step 8; a real pre-D1 `extra='forbid'` 422 and a 500 through the real client ⇒ `metering_gap` on every ALLOW, one `sentinel.metering_gap` each (`tests/test_throttle_metering.py`) |
| A token's `max_spend_usd` bounds spend under it (`E.spend_cap`) — sentinel half | **Enforced in code** | `_token_ceiling` over `GET /totals?since=issued_at`; tests override the two fields on the real introspection result (frozen governor clock, values no roster can hold): at the ceiling BLOCK, spend before `issued_at` not counted, sub-cent ceilings floor, unreadable ceiling / unverifiable total BLOCK, a CAD cap (or a total naming no currency) BLOCK, no cap ESCALATE |
| A token's `max_spend_usd` is enforced end to end (v1.2 D1e) | **Enforced in code when `FIELD_DOA_ROSTER` is set** (CI-proven; not yet live on an estate) | no override: a roster row with `max_spend_usd: 1.0` is stamped at mint by the real delegation-authority, its `/introspect` returns it with `issued_at`, 99 cents since issue ALLOWs, the 100th cent BLOCKs `E.spend_cap` (`token_max_spend_cents` 100), 5,000 cents recorded before issue do not count, and a token minted with the roster unset is not bounded (`test_a_rostered_tokens_max_spend_usd_blocks_spend_cap_end_to_end`; stamping and storage in `services/delegation-authority/tests/test_d1e_token_ceiling.py`) |
| Blocks/escalates are ledger events | **Enforced in code** | `conformance.*` events |
| Safe-by-default: served estate observes before it enforces | **Enforced in code** | `FIELD_SENTINEL_MODE` defaults to `log_only`; would-blocks are shadow-ledgered, caller not blocked (tests) |
| Scorecard gates: gated catch ≥ 95%, structural false-block ≤ 2% on the seeded suite | **Enforced in code** | `test_scorecard.py` gate test (in-process, full 100-seed corpus) + committed artifact from a real served run |
| Judge control flow: fail-to-escalate on screen trip / error / uncertainty / unmetered spend; narrower grant wins; no check bypass | **Enforced in code** | `test_judge.py` — 7 adversarial escalate paths + intersection + no-bypass tests against the deterministic mock |
| Judge default OFF; a typo in the flag cannot enable an LLM in the loop | **Enforced in code** | `resolve_judge` unrecognized → off (test) |
| Semantic understanding quality (real model judges correctly) | **Declared only** | mock tests prove control flow, not judgment; pending live golden-set evals with the pinned model (`FIELD_JUDGE_MODEL`) |
| Governed by its own instrument: valid self-manifest, CTO owner, judge budget declared there | **Enforced in code** | validation + verb-restriction tests; manifest-derived cap meters a judged call (test) |
| Cannot modify manifests or its own policy over its API | **Enforced in code** | no mutating route, POST only /check; check battery leaves manifest bytes identical (tests) |
| Tenant isolation: agent A's check never reads agent B's manifest | **Enforced in code** | resolver-spy + judge-scope leak tests |
| OS-level manifest immutability | **Declared only** | process behavior is tested. GB10 (v1.2 Phase C, configuration not yet deployed): `integration/demo/docker-compose.gb10.yml` mounts the `field-manifests` volume read-only at `/data/manifests` into every platform service, written only by the one-shot `manifests-admin`; CI job `compose-upgrade-smoke` asserts the `ro` mount and an EROFS write refusal inside each container, and has NOT run yet. What that covers is the FILES in `/data/manifests`: `manifest_ref` is not confined to that directory (an absolute ref or `..` resolves anywhere, and the registry allows PATCHing `manifest_ref`), and every service keeps `field-data` at `/data` read-write, so a manifest written elsewhere on `/data` and registered by ref is still honoured. Fly: a true limit, one container on one volume — the (b) row in `integration/fly/README.md`. Nothing stops root on either host |
| Agents route their actions through `/check` at all | **Declared only** | the sentinel governs what it is asked about; bypassing it is an architecture violation the registry/discovery + gateway layers exist to catch |
| Escalation triggers understand meaning | **Declared only** | v0.1 matching is bidirectional substring — deterministic, not semantic |

## LIMITS

- **Log-only + ledger down loses the observation.** In `log_only`, a
  would-block is shadow-ledgered; if the ledger is unreachable at that moment
  the shadow record is lost and the caller is (correctly) not blocked. The
  scorecard's ledger-unreachable seeds quantify this class; live shadow
  traffic lost during an outage is unrecoverable (the loss is counted in
  `/health` `ledger_appends_dropped`, not recovered).
- **Missing-write detection is not implemented.** The ledger check is a
  pre-execution reachability proxy; post-hoc executed-vs-ledgered
  reconciliation (the ADR's "missing ledger writes" class) does not exist and
  is not tested — the scorecard category is named `ledger-unreachable`
  accordingly.
- **An unrecognized `FIELD_SENTINEL_MODE` refuses to start.** Unset or blank is `log_only`; `log_only`,
  `logonly`, `enforce`, `enforcing` and `enforced` (case-insensitive, `-` read as `_`) are accepted; anything
  else (`enfroce`, `on`, `true`, `1`, `off`) stops the service at startup with a message, because log-only
  allows every check. Verify `GET /health` after any mode change (it also reports the judge state).
- **The injection screen is pattern-based and evolving.** A screen pass is
  a necessary condition to consult the judge, never proof of a benign
  payload; ADR 02's residual risk (a novel injection with a confident wrong
  verdict) stands — mitigated by log-only burn-in and the fail-to-escalate
  posture, not eliminated.
- **The real Anthropic judge path is Declared-untested.** Tests exercise the
  deterministic mock only; the `anthropic` upstream requires
  `ANTHROPIC_API_KEY` and has no automated coverage until live golden-set
  evals run.
- **Read-only grounding is process behavior, not OS enforcement.** The
  Sentinel ships no code path that writes manifests and its API has no
  mutating surface (tested), but nothing stops another process on the same
  box. Real deployments should mount manifest directories read-only to the
  Sentinel's user.
- **Downstream shadow awareness is S2-R-deep only.** attestation-reporter
  counts shadow verdicts in the conformance rate (own labeled rows),
  compliance-crosswalk labels enforced vs shadow escalation evidence, and
  incident-replay treats `conformance.shadow_block` / `shadow_escalate` as
  failures (clause from `would_block`, labeled "log-only, not enforced") — but
  any OTHER consumer of `conformance.*` events must remember that in
  log-only estates violations appear only as `conformance.shadow_*`.
- **The perimeter is cooperative in v0.1.** `@governed` and the demo agent
  route through `/check`; a malicious process with direct tool access
  simply doesn't ask. Containment for that case = revoked tokens + killed
  status + (later) network-level interception via force-gateway.
- BLOCK and ESCALATE ledger writes after the reachability gate are
  best-effort: a mid-check ledger crash can lose one such verdict event
  (the caller is still refused). In **enforce** mode an ALLOW record that
  fails is no longer lost silently — the verdict becomes BLOCK
  `L.unreachable` (F2). In **log-only** mode that rule does NOT apply: an
  ALLOW whose record fails is still returned as ALLOW, the allow record is
  lost, and the caller is not blocked — the same trade as the shadow-record
  case above. A ledger under `FIELD_LEDGER_REQUIRE_SIGNING=1` with no key
  therefore leaves a log-only estate observing nothing while its
  `/health` says `appendable: false` (the step-1 gate turns that into a
  shadowed `L.unreachable` ALLOW).
- Trigger matching is naive substring; write triggers accordingly
  ("send invoice", not "any external send").
- **The throttle is read-then-post, not atomic.** Concurrent checks of one
  action can all read `count < max` before any metered row lands and
  overshoot by the number in flight. The metering post is synchronous (adds
  one governor round trip, bounded by the client's 5 s timeout, to every
  ALLOW).
- **Deploy the governor with (or before) the sentinel.** A pre-D1 governor
  refuses the metering post's `action`/`source`/`shadowed` keys (422), so a
  D1 sentinel in front of it ALLOWs as before but ledgers a
  `sentinel.metering_gap` on every ALLOW (pinned with the pre-D1
  `SpendRequest` model through the real client), and its `?action=` is
  ignored (no throttle — a statement about the old image, not tested here).
- **In log-only, an unauthenticated caller can fill another agent's
  windows.** Every ALLOW is metered, and a shadow decided at steps 1–4
  (no/expired/revoked token, another agent's token, missing manifest,
  killed or inactive agent, ledger down) never proved it is `agent_id`, yet
  its row counts against the agent it named (Don's decision 2026-09-13, the
  plan's "every ALLOW in either mode"). So any caller that can reach
  `/check` can inflate a registered, capped agent's `spent_actions_metered`
  and push its `/status?action=` to THROTTLED without a token; after an
  enforce flip inside that window the victim's genuine checks BLOCK
  `E.rate_limit` until the window ages out. The rows are `shadowed=true`
  and each such call also lands a shadow D.*/R.*/I.*/L.* record, which is
  how an operator tells them apart; the perimeter secret
  (`FIELD_SHARED_SECRET`) limits who can reach `/check` at all. Before an
  enforce flip, look for recent shadow `D.token` records against agents
  that carry rate limits.
- **The token ceiling assumes a USD cap.** `max_spend_usd` is compared only
  against a USD total; there is no FX, so an agent capped in any other
  currency whose token carries `max_spend_usd` is BLOCKed on every step-8
  check until the cap or the token changes.
- **Metering counts ALLOWs, not completed work.** An ALLOWed action the
  agent then abandons is still counted; an agent that never asks is never
  counted (cooperative perimeter).
- **Judge-affirmed paraphrases on judge-on estates are metered under the
  paraphrase string**, not the scope entry the judge matched, so they never
  count against a limit keyed on the exact scope entry.
- TOCTOU: a kill or revocation landing mid-flight (after ALLOW, before the
  tool completes) is not interrupted — next check catches it.
- API authn: optional shared-secret header (`FIELD_SHARED_SECRET` → `x-field-auth`), enforced by middleware when set; off by default for local demos. `/health` stays open for probes. Transport is plain HTTP — TLS belongs to a fronting proxy in real deployments.
