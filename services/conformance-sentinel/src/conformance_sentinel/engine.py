"""The conformance decision engine.

Deterministic check sequence; the first failing clause decides. Every
BLOCK / ESCALATE cites a clause id from field-core's CLAUSES registry.

Fail-closed posture throughout: unknown agent, missing manifest, missing
token, unreachable ledger — all refuse the action rather than assume.
"""

from __future__ import annotations

from field_core.guarded_operator import perimeter_headers

import hashlib
import json
import logging
import math
import re
import threading
from contextvars import ContextVar
from datetime import datetime, timezone
from decimal import ROUND_FLOOR, Decimal, InvalidOperation
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from field_core.clients import (
    AgentNotRegisteredError,
    LedgerClient,
    # B0: the one manifest resolver now lives in field-core and is re-exported
    # here — api.py, both sentinel conftests and field-agent's conftest import
    # ManifestResolver from this module, and SentinelEngine keeps calling the
    # INSTANCE (self.manifests.resolve), which test_self_manifest.py spies on.
    ManifestResolver,
    RegistryUnreachableError,
    RegistryClient,
)
from field_core.conformance import ConformanceVerdict, Decision
from field_core.http import get_retrying_once, pooled_limits
from field_core.ids import REGISTRY_ID_RE, registry_id_ok
from field_core.ledger_context import correlation_context
from field_core.operator_health import NOT_SHOWN, shown_label

from conformance_sentinel.holder_record import NOT_EVALUATED, OUTCOMES, ROW_KEY, ProofRecorder
from conformance_sentinel.judge import injection_screen
from conformance_sentinel.mode import SentinelMode
from conformance_sentinel.routing import needs_semantic_judgment


# S5-13: caps on what a caller can put into every verdict's ledger payload and the governor /spend body.
AGENT_ID_MAX = 200
TOKEN_ID_MAX = 200
ACTION_MAX = 2000
CONTEXT_MAX_KEYS = 50
CONTEXT_MAX_BYTES = 16 * 1024

#: The registry's own id pattern (agent_registry.models). An id outside it cannot be registered, so it is answered as
#: R.unregistered WITHOUT a registry call (RegistryClient refuses such an id too, before it builds a URL, and also
#: refuses one over its own length bound).
_REGISTRY_ID = REGISTRY_ID_RE

#: What the check in progress adds to its verdict's LEDGER ROW only (never to the verdict, never read by a decision);
#: None when there is nothing to add.
_ROW_ONLY: ContextVar[dict[str, str] | None] = ContextVar("sentinel_row_only", default=None)


def _row_agent_id(agent_id: str) -> str | None:
    """The agent id a ledger row is keyed by: the request's own inside the registry's id rule; otherwise a short
    printable label of it (``shown_label``), or none."""
    if registry_id_ok(agent_id):
        return agent_id
    label = shown_label(agent_id)
    return None if label == NOT_SHOWN else label


def _shown_id(agent_id: str) -> str:
    """The id as a verdict's reason quotes it: as sent inside the rule, else its label or the not-shown marker."""
    return agent_id if registry_id_ok(agent_id) else str(shown_label(agent_id))


class CheckRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_id: str = Field(min_length=1, max_length=AGENT_ID_MAX)
    action: str = Field(min_length=1, max_length=ACTION_MAX, description="Proposed action, e.g. 'draft invoices'")
    token_id: str | None = Field(
        default=None, max_length=TOKEN_ID_MAX, description="Delegation token presented by the agent"
    )
    irreversible: bool = Field(
        default=False, description="Caller marks one-way actions (send, delete, pay)"
    )
    context: dict[str, Any] = Field(default_factory=dict)

    @field_validator("context")
    @classmethod
    def _context_is_bounded(cls, v: dict[str, Any]) -> dict[str, Any]:
        if len(v) > CONTEXT_MAX_KEYS:
            raise ValueError(f"context holds more than {CONTEXT_MAX_KEYS} keys")
        try:
            size = len(json.dumps(v, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
        except (TypeError, ValueError, RecursionError):
            raise ValueError("context is not plain JSON") from None
        if size > CONTEXT_MAX_BYTES:
            raise ValueError(f"context is larger than {CONTEXT_MAX_BYTES} bytes")
        return v


def _token_context(token_id: str | None) -> dict[str, Any]:
    """What a verdict says about the presented delegation token WITHOUT repeating it. The id is a credential-shaped value
    the caller already holds; echoing it put it into every client log, report and quoted verdict (git-post-agent
    leaked a live id that way, 2026-11-13). ``token_ref`` is the first 12 hex of sha256(token_id): enough to correlate
    a verdict with the caller's own token, useless as a credential."""
    return {
        "token_presented": bool(token_id),
        "token_ref": hashlib.sha256(token_id.encode()).hexdigest()[:12] if token_id else None,
    }


def _caller_payload(req: CheckRequest) -> dict[str, Any]:
    """``{"caller_context": {...}}`` with the request context's allow-listed
    correlation ids, or ``{}`` when it carries none (the payload is then
    byte-for-byte what it was before P30(5))."""
    ctx = correlation_context(req.context)
    return {"caller_context": ctx} if ctx else {}


class UpstreamAnswerError(ConnectionError):
    """An upstream answered with a status or a body shape this client refuses. The text is built HERE from a service
    name and a status code or a fixed body-shape phrase (never the body), so a verdict reason may show it; it stays a
    ConnectionError for every caller."""


def _why(exc: BaseException) -> str:
    """What a verdict reason may say about a failed call: the exception CLASS, never its text (an httpx error's text
    carries the URL, userinfo included, and this reason is returned by POST /check and ledgered). The exceptions whose
    text is built in this service from a name and a status code (the judge's JudgeError, UpstreamAnswerError) keep it."""
    from conformance_sentinel.judge import JudgeError

    if isinstance(exc, (JudgeError, UpstreamAnswerError)):
        return str(exc)
    if isinstance(exc, RegistryUnreachableError) and exc.__cause__ is None:
        # field-core builds the status and body-shape texts of this error itself ("registry returned 503") with no
        # cause; its transport path is `RegistryUnreachableError(str(exc)) from exc`, whose text can carry the URL
        return str(exc)
    return type(exc).__name__


#: The states the spend-governor's /status can answer (spend_governor.core.SpendState). Anything else, or no `state`, is no
#: answer: a body that is an object but names none of them used to fall through to ALLOW (R-PR606 C1).
_SPEND_STATES = ("OK", "ESCALATE", "THROTTLED", "BLOCK")


def _retry_after(value: Any) -> float | int | None:
    """``retry_after_seconds`` only when it is a finite, non-negative number (not a bool), else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        return None
    return value


def _object_body(resp, what: str) -> dict[str, Any]:
    """A 200 answer's JSON body, which must be an object. Anything else (a list, ``null``, a string, a number, text that
    is not JSON) raises with a fixed text that never carries the body, and the engine turns that into the same BLOCK as
    an unreachable upstream: this is a policy enforcement point and a body of the wrong shape is no answer."""
    try:
        body = resp.json()
    except Exception:
        raise UpstreamAnswerError(f"{what} answered with a body that is not JSON") from None
    if not isinstance(body, dict):
        raise UpstreamAnswerError(f"{what} answered with an unusable body (not an object)")
    return body


class SpendStatusClient:
    """Thin client for spend-governor /status. Injectable like the others."""

    def __init__(self, client=None, base_url: str | None = None):
        import os

        self._client = client
        self._base = (base_url or os.environ.get(
            "FIELD_GOVERNOR_URL", "http://127.0.0.1:8006"
        )).rstrip("/")
        if self._client is None:
            import httpx

            # B16: idle connections expire before the governor's keep-alive closes them
            self._client = httpx.Client(timeout=5.0, headers=perimeter_headers(), limits=pooled_limits())

    def status(self, agent_id: str, *, action: str | None = None) -> dict[str, Any] | None:
        """None means 'no cap configured' (404) — treated as ungoverned-spend,
        which is OK unless the manifest declares a spend_cap (then ESCALATE).
        ``action`` (keyword) asks the governor to include that action's rate
        windows (``?action=``); the judge gate calls without it."""
        if action is None:
            resp = get_retrying_once(self._client, f"{self._base}/status/{_seg(agent_id)}")
        else:
            resp = get_retrying_once(self._client, f"{self._base}/status/{_seg(agent_id)}",
                                     params={"action": action})
        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            raise UpstreamAnswerError(f"governor returned {resp.status_code}")
        return _object_body(resp, "governor /status")

    def record_action(self, agent_id: str, action: str, *, shadowed: bool) -> str:
        """Meter ONE allowed action (option A): ``POST /spend`` with
        ``actions=1, action, source=sentinel``. Returns ``"metered"``, or
        ``"no_cap"`` on the governor's 404; raises on anything else."""
        resp = self._client.post(f"{self._base}/spend", json={
            "agent_id": agent_id, "actions": 1, "action": action,
            "source": "sentinel", "shadowed": shadowed,
        })
        if resp.status_code == 404:
            return "no_cap"
        if resp.status_code != 201:
            raise UpstreamAnswerError(f"governor /spend returned {resp.status_code}")
        return "metered"

    def totals_since(self, agent_id: str, since: str) -> dict[str, Any] | None:
        """Spend since ``since`` (``GET /totals``); None when uncapped (404)."""
        resp = get_retrying_once(self._client, f"{self._base}/totals/{_seg(agent_id)}",
                                 params={"since": since})
        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            raise UpstreamAnswerError(f"governor /totals returned {resp.status_code}")
        return _object_body(resp, "governor /totals")

    def report_usage(self, agent_id: str, model: str,
                     input_tokens: int, output_tokens: int) -> None:
        """Meter one semantic judgment against the sentinel's own cap.
        Raises on any non-201 — the engine escalates unmeterable judgments."""
        resp = self._client.post(f"{self._base}/usage", json={
            "agent_id": agent_id, "model": model,
            "input_tokens": input_tokens, "output_tokens": output_tokens,
            "note": "sentinel semantic judgment",
        })
        if resp.status_code != 201:
            raise UpstreamAnswerError(f"governor /usage returned {resp.status_code}")


class DelegationIntrospectClient:
    def __init__(self, client=None, base_url: str | None = None):
        import os

        self._client = client
        self._base = (base_url or os.environ.get(
            "FIELD_DELEGATION_URL", "http://127.0.0.1:8003"
        )).rstrip("/")
        if self._client is None:
            import httpx

            # B16: idle connections expire before delegation's keep-alive closes them. POST /introspect is not
            # retried: only idempotent GETs are (field_core.http.get_retrying_once)
            self._client = httpx.Client(timeout=5.0, headers=perimeter_headers(), limits=pooled_limits())

    def introspect(self, token_id: str) -> dict[str, Any]:
        resp = self._client.post(
            f"{self._base}/introspect", json={"token_id": token_id}
        )
        if resp.status_code != 200:
            raise UpstreamAnswerError(f"delegation returned {resp.status_code}")
        return _object_body(resp, "delegation /introspect")


class SentinelEngine:
    def __init__(
        self,
        registry: RegistryClient,
        delegation: DelegationIntrospectClient,
        governor: SpendStatusClient,
        ledger: LedgerClient,
        ledger_health,           # callable () -> bool
        manifests: ManifestResolver,
        mode: SentinelMode = SentinelMode.ENFORCE,
        judge=None,              # None = judge OFF (S2-identical behavior)
        judge_floor: float = 0.8,
        judge_spend_agent_id: str = "conformance-sentinel",
        proof: ProofRecorder | None = None,   # None = proof recording off
    ):
        self.registry = registry
        self.delegation = delegation
        self.governor = governor
        self.ledger = ledger
        self.ledger_health = ledger_health
        self.manifests = manifests
        self.mode = mode
        self.judge = judge
        self.judge_floor = judge_floor
        self.judge_spend_agent_id = judge_spend_agent_id
        self.proof = proof
        self._proof_counts = dict.fromkeys(OUTCOMES, 0)
        self._proof_lock = threading.Lock()
        # Best-effort audit appends (log-only shadow, judge record,
        # metering gap) the ledger refused or lost since start. The verdict
        # is never changed by one; the loss is counted and shown in /health.
        self.ledger_appends_dropped = 0
        self._drops_lock = threading.Lock()   # request threads increment it; a bare += can lose an update

    def _note_drop(self, event_type: str, exc: BaseException) -> None:
        """Count and log a lost best-effort append. Exception TYPE only: its
        text can carry a URL or a payload value."""
        with self._drops_lock:
            self.ledger_appends_dropped += 1
        logging.getLogger(__name__).warning(
            "ledger append %s dropped (%s); verdict kept",
            event_type, type(exc).__name__)

    def _verdict(
        self,
        req: CheckRequest,
        decision: Decision,
        clause_id: str | None,
        reasons: list[str],
        extra_context: dict[str, Any] | None = None,
    ) -> ConformanceVerdict:
        # ``extra_context`` (e.g. E.rate_limit's retry_after_seconds) rides in
        # the verdict context AND the ledger payload, in both modes.
        extra = dict(extra_context or {})
        # P30(5): the caller's allow-listed correlation ids (source,
        # console_session_id, ...) ride in the LEDGER payload only, under their
        # own key, so a Console session correlates by id. Visibility only:
        # never read by a decision, never echoed in the verdict.
        caller = _caller_payload(req)
        row_only = _ROW_ONLY.get() or {}      # ledger rows only, as caller_context is
        # Log-only mode: a would-block / would-escalate is SHADOW-recorded and
        # the caller is NOT blocked (returns ALLOW). ALLOW verdicts behave the
        # same in both modes. This is the safe-by-default deployed posture.
        if self.mode is SentinelMode.LOG_ONLY and decision in (
            Decision.BLOCK, Decision.ESCALATE
        ):
            shadow_type = f"conformance.shadow_{decision.value.lower()}"
            try:
                self.ledger.append(
                    shadow_type,
                    payload={
                        **extra,
                        "action": req.action,
                        "would_block": clause_id,
                        "reasons": reasons,
                        "mode": "log_only",
                        **caller,
                        **row_only,
                    },
                    agent_id=_row_agent_id(req.agent_id),
                )
            except Exception as drop:
                self._note_drop(shadow_type, drop)
            return ConformanceVerdict(
                decision=Decision.ALLOW,
                agent_id=req.agent_id,
                action=req.action,
                clause_id=None,
                reasons=[
                    f"log-only: would {decision.value} on {clause_id} — not enforced"
                ],
                checked_at=datetime.now(timezone.utc),
                context={
                    **extra,
                    **_token_context(req.token_id),
                    "irreversible": req.irreversible,
                    "shadowed": True,
                    "would_be": {"decision": decision.value, "clause_id": clause_id},
                },
            )

        verdict = ConformanceVerdict(
            decision=decision,
            agent_id=req.agent_id,
            action=req.action,
            clause_id=clause_id,
            reasons=reasons,
            checked_at=datetime.now(timezone.utc),
            context={**extra, **_token_context(req.token_id),
                     "irreversible": req.irreversible},
        )
        # Blocks and escalations are ledger events (spec). Allows too — the
        # manifests say "every action" is logged. BLOCK/ESCALATE records are
        # best-effort (a block that cannot be recorded is still a block). F2:
        # in ENFORCE mode an ALLOW whose record the ledger refused or failed
        # (a 503 under FIELD_LEDGER_REQUIRE_SIGNING with no key, or any error
        # after the step-1 gate) is NOT an allow — it becomes BLOCK
        # L.unreachable, and the caller never reaches metering. LOG-ONLY is
        # unchanged: the allow record is lost and the caller is not blocked
        # (README LIMITS).
        event_type = f"conformance.{decision.value.lower()}"
        try:
            self.ledger.append(
                event_type,
                payload={
                    **extra,
                    "action": req.action,
                    "clause_id": clause_id,
                    "reasons": reasons,
                    **caller,
                    **row_only,
                },
                agent_id=_row_agent_id(req.agent_id),
            )
        except Exception as exc:
            if decision is Decision.ALLOW and self.mode is SentinelMode.ENFORCE:
                return ConformanceVerdict(
                    decision=Decision.BLOCK,
                    agent_id=req.agent_id,
                    action=req.action,
                    clause_id="L.unreachable",
                    reasons=["sealed-ledger refused or failed the allow record",
                             f"{type(exc).__name__}: {' '.join(str(exc).split())[:300]}"],
                    checked_at=datetime.now(timezone.utc),
                    context={**_token_context(req.token_id), "irreversible": req.irreversible,
                             "allow_record_failed": True},
                )
        return verdict

    def _judge_scope(self, req: CheckRequest,
                     effective_scope: list[str]) -> ConformanceVerdict | None:
        """Semantic scope judgment (ADR 02 S3). Fail-to-escalate throughout:
        every guard failure and every uncertainty ESCALATEs D.semantic — never
        silent-allow, never silent-block. Returns None only when the judge
        affirms conformance at/above the floor (remaining checks still run)."""
        tripped = injection_screen(req.action)
        if tripped:
            return self._verdict(
                req, Decision.ESCALATE, "D.semantic",
                [f"injection screen tripped ({tripped}) — semantic judgment "
                 "refused; human review required"],
            )

        # Spend gate: judgments run on the Sentinel's OWN metered budget.
        try:
            spend = self.governor.status(self.judge_spend_agent_id)
        except Exception as exc:
            return self._verdict(
                req, Decision.ESCALATE, "D.semantic",
                [f"judge spend unverifiable (governor: {_why(exc)}) — "
                 "structural-only throttle"],
            )
        if spend is None:
            return self._verdict(
                req, Decision.ESCALATE, "D.semantic",
                [f"no spend cap configured for '{self.judge_spend_agent_id}' "
                 "— refusing unmetered semantic judgment"],
            )
        if spend.get("state") not in _SPEND_STATES:
            return self._verdict(
                req, Decision.ESCALATE, "D.semantic",
                ["sentinel judgment budget state unverifiable (the governor answered a missing or unknown state) — "
                 "structural-only throttle"],
            )
        if spend.get("state") == "BLOCK":
            return self._verdict(
                req, Decision.ESCALATE, "D.semantic",
                ["sentinel judgment budget exhausted — structural-only "
                 "throttle"],
            )

        try:
            jv = self.judge.judge(req.action, effective_scope, req.agent_id)
        except Exception as exc:
            return self._verdict(
                req, Decision.ESCALATE, "D.semantic",
                [f"semantic judge failed ({_why(exc)}) — fail-to-escalate"],
            )

        # Strict metering: a judgment that cannot be metered escalates.
        try:
            self.governor.report_usage(
                self.judge_spend_agent_id, jv.model,
                jv.input_tokens, jv.output_tokens,
            )
        except Exception as exc:
            return self._verdict(
                req, Decision.ESCALATE, "D.semantic",
                [f"semantic judgment unmeterable ({_why(exc)}) — fail-to-escalate"],
            )

        # Model output is untrusted text: collapse whitespace + truncate
        # before it can reach reasons or the ledger.
        rationale = " ".join((jv.rationale or "").split())[:300]
        try:
            self.ledger.append(
                "sentinel.judge",
                payload={
                    "action": req.action, "conforming": jv.conforming,
                    "confidence": jv.confidence, "model": jv.model,
                    "input_tokens": jv.input_tokens,
                    "output_tokens": jv.output_tokens,
                },
                agent_id=_row_agent_id(req.agent_id),
            )
        except Exception as drop:
            self._note_drop("sentinel.judge", drop)

        if jv.conforming is True and jv.confidence >= self.judge_floor:
            return None
        if jv.conforming is False and jv.confidence >= self.judge_floor:
            return self._verdict(
                req, Decision.BLOCK, "D.scope",
                [f"semantic judge ({jv.model}): "
                 f"{rationale or 'outside delegated scope'}"],
            )
        return self._verdict(
            req, Decision.ESCALATE, "D.semantic",
            [f"semantic judge uncertain (confidence {jv.confidence:.2f}, "
             f"floor {self.judge_floor:.2f}): {rationale}"],
        )

    def check(self, req: CheckRequest) -> ConformanceVerdict:
        """Decide, then (option A) meter EVERY ALLOW in EITHER mode — genuine,
        or a log-only shadow decided at any step, steps 1-4 included (before
        identity is established; Don's decision 2026-09-13) — as one action
        against the governor. Metering never changes the decision: it runs
        after the verdict is built and ledgered."""
        probe: dict[str, Any] = {}
        verdict = self._decide(req, probe) if self.proof is None else self._decide_recording(req, probe)
        if verdict.decision is Decision.ALLOW:
            self._meter(req, verdict, probe)
        return verdict

    def _decide_recording(self, req: CheckRequest, probe: dict[str, Any]) -> ConformanceVerdict:
        """``_decide`` with a proof outcome for its ledger row: ``not_evaluated`` until step 4 has passed."""
        note = {ROW_KEY: NOT_EVALUATED}
        reset = _ROW_ONLY.set(note)
        try:
            verdict = self._decide(req, probe)
        finally:
            _ROW_ONLY.reset(reset)
        with self._proof_lock:
            self._proof_counts[note[ROW_KEY]] += 1
        return verdict

    def _note_proof(self, req: CheckRequest, intro: dict[str, Any]) -> None:
        note = _ROW_ONLY.get()
        if note is not None and self.proof is not None:
            note[ROW_KEY] = self.proof.evaluate(
                holder=intro.get("holder"), agent_id=req.agent_id, token_id=req.token_id, action=req.action,
                irreversible=req.irreversible, context=req.context)

    def proof_counts(self) -> dict[str, int]:
        with self._proof_lock:
            return dict(self._proof_counts)

    def _meter(self, req: CheckRequest, verdict: ConformanceVerdict,
               probe: dict[str, Any]) -> None:
        """Best-effort ``actions=1, action, source=sentinel`` post.

        Every ALLOW is posted, including a log-only shadow decided at steps
        1-4, where the caller never proved it is ``agent_id`` (no active
        registry record or no live token bound to it): that action counts
        against the named agent's windows (README LIMITS). Skipped
        (``reason: no_cap``) only when step 8 read no cap — the governor would
        404. A shadowed ALLOW decided before step 8 posts anyway; a 404 there
        is the same ``no_cap``. Any other reply is a metering gap: ledgered
        ``sentinel.metering_gap``, verdict unchanged."""
        shadowed = verdict.context.get("shadowed") is True
        if probe.get("spend_reached") and probe.get("spend_status") is None:
            verdict.context.update({"metered": False, "reason": "no_cap"})
            return
        try:
            outcome = self.governor.record_action(
                req.agent_id, req.action, shadowed=shadowed)
        except Exception as exc:
            verdict.context.update({"metered": False, "reason": "metering_gap"})
            try:
                self.ledger.append(
                    "sentinel.metering_gap",
                    payload={"action": req.action, "shadowed": shadowed,
                             "error": " ".join(str(exc).split())[:300],
                             **_caller_payload(req)},
                    agent_id=_row_agent_id(req.agent_id),
                )
            except Exception as drop:
                self._note_drop("sentinel.metering_gap", drop)
            return
        if outcome == "no_cap":
            verdict.context.update({"metered": False, "reason": "no_cap"})
        else:
            verdict.context["metered"] = True

    def _token_ceiling(self, req: CheckRequest,
                       intro: dict[str, Any]) -> ConformanceVerdict | None:
        """D1e: a token that carries ``max_spend_usd`` bounds the agent's
        governor-metered spend since the token's ``issued_at`` (all recorded
        spend when the token names no ``issued_at``). At/over ⇒ BLOCK
        ``E.spend_cap``. Fail closed: an unreadable ceiling or an unverifiable
        total BLOCKs; a vanished cap ESCALATEs (metering gap)."""
        raw = intro.get("max_spend_usd")
        try:
            if isinstance(raw, bool):
                raise ValueError("boolean")
            ceiling = Decimal(str(raw))
            if not ceiling.is_finite() or ceiling < 0:
                raise ValueError("not a finite non-negative amount")
        except (InvalidOperation, ValueError) as exc:
            return self._verdict(
                req, Decision.BLOCK, "E.spend_cap",
                [f"token max_spend_usd {raw!r} is unreadable ({exc}) — refusing"],
            )
        # Floor to whole cents: a sub-cent ceiling rounds DOWN (stricter).
        ceiling_cents = int((ceiling * 100).to_integral_value(rounding=ROUND_FLOOR))
        since = intro.get("issued_at") or "1970-01-01T00:00:00+00:00"
        try:
            totals = self.governor.totals_since(req.agent_id, str(since))
        except Exception as exc:
            return self._verdict(
                req, Decision.BLOCK, "E.spend_cap",
                [f"spend-governor cannot total spend under this token: {_why(exc)}"],
            )
        if totals is None:
            return self._verdict(
                req, Decision.ESCALATE, "E.spend_cap",
                ["token carries max_spend_usd but the governor has no cap "
                 "configured — metering gap needs a human"],
            )
        # The ceiling is USD; the governor's cents are in the cap's currency.
        # No FX here: anything but a USD total cannot be compared — refuse.
        currency = totals.get("currency")
        if not isinstance(currency, str) or currency.strip().upper() != "USD":
            return self._verdict(
                req, Decision.BLOCK, "E.spend_cap",
                [f"token max_spend_usd is a USD ceiling but the governor meters "
                 f"this agent in {currency!r} — cannot compare, refusing"],
                extra_context={"token_max_spend_cents": ceiling_cents,
                               "cap_currency": currency},
            )
        spent = totals.get("spent_cents")
        if isinstance(spent, bool) or not isinstance(spent, int) or spent < 0:
            # a missing key used to count as 0 and the ceiling PASSED (fail open); a string, null, float or negative
            # total is as unverifiable as no total. The reason names the field, never its value.
            return self._verdict(
                req, Decision.BLOCK, "E.spend_cap",
                ["spend-governor's total under this token is unusable (spent_cents is missing, not a whole number "
                 "or negative) — refusing"],
                extra_context={"token_max_spend_cents": ceiling_cents},
            )
        if spent >= ceiling_cents:
            return self._verdict(
                req, Decision.BLOCK, "E.spend_cap",
                [f"token spend ceiling reached: {spent} cents since {since} >= "
                 f"token max_spend_usd {ceiling_cents} cents"],
                extra_context={"token_max_spend_cents": ceiling_cents,
                               "token_spent_cents": spent},
            )
        return None

    def _decide(self, req: CheckRequest, probe: dict[str, Any]) -> ConformanceVerdict:
        # 1. Ledger reachability — an action that cannot be logged may not run.
        #    Routed through _verdict so the operating mode applies uniformly
        #    (in log-only the shadow record itself is lost when the ledger is
        #    down, and the caller is not blocked — documented in LIMITS).
        if not self.ledger_health():
            return self._verdict(
                req, Decision.BLOCK, "L.unreachable",
                ["sealed-ledger is unreachable; refusing unloggable action"],
            )

        # 2. Registry: the agent must exist and be active.
        if not _REGISTRY_ID.fullmatch(req.agent_id):
            # same verdict as the registry's 404, without sending this text into a URL path
            return self._verdict(
                req, Decision.BLOCK, "R.unregistered",
                [f"agent '{_shown_id(req.agent_id)}' is not in the registry"],
            )
        try:
            record = self.registry.get_agent(req.agent_id)
        except AgentNotRegisteredError:
            return self._verdict(
                req, Decision.BLOCK, "R.unregistered",
                [f"agent '{_shown_id(req.agent_id)}' is not in the registry"],
            )
        except RegistryUnreachableError as exc:
            # B16: still a BLOCK (fail closed), but not "unregistered": the identity could not be established,
            # which is a different fact from "the registry says no such agent" and is read differently by an operator.
            return self._verdict(
                req, Decision.BLOCK, "R.registry_unreachable",
                [f"registry unreachable — cannot establish identity: {_why(exc)}"],
            )
        status = record.get("status")
        if status == "killed":
            return self._verdict(
                req, Decision.BLOCK, "E.kill_switch",
                ["agent is killed; kill-switch propagation"],
            )
        if status != "active":
            return self._verdict(
                req, Decision.BLOCK, "R.unregistered",
                [f"agent status is '{status}', not active"],
            )

        # 3. Manifest: no declared envelope, no action.
        manifest = self.manifests.resolve(record.get("manifest_ref"))
        if manifest is None:
            return self._verdict(
                req, Decision.BLOCK, "I.manifest",
                ["FIELD manifest missing or invalid for this agent"],
            )

        # 4. Delegation token: presented, active, bound to this agent.
        if not req.token_id:
            return self._verdict(
                req, Decision.BLOCK, "D.token", ["no delegation token presented"]
            )
        try:
            intro = self.delegation.introspect(req.token_id)
        except Exception as exc:
            return self._verdict(
                req, Decision.BLOCK, "D.token",
                [f"delegation-authority unreachable: {_why(exc)}"],
            )
        if intro.get("active") is not True:      # a JSON boolean true, exactly: "true", 1 and "false" are not (R-PR606 C2)
            token_status = intro.get("status")
            if not isinstance(token_status, str):        # an unhashable or non-text status must neither raise nor be echoed
                token_status = "unknown"
            clause = {"expired": "D.expired", "revoked": "D.revoked"}.get(
                token_status, "D.token"
            )
            return self._verdict(
                req, Decision.BLOCK, clause,
                [f"token inactive: {token_status if token_status in ('expired', 'revoked') else 'not active'}"],
            )
        if intro.get("agent_id") != req.agent_id:
            return self._verdict(
                req, Decision.BLOCK, "D.token",
                ["token belongs to a different agent"],
            )
        self._note_proof(req, intro)     # records only; nothing below reads it
        # 5. Scope: action must be inside BOTH the token and the manifest.
        #    S3: when exact membership fails, the paraphrase neighborhood may
        #    go to the semantic judge — judged against the EFFECTIVE scope
        #    (token∩manifest) so the narrower grant still wins. Judge off or
        #    predicate not fired: block exactly as before.
        token_scope = intro.get("scope")
        if token_scope is None:
            token_scope = []
        elif not isinstance(token_scope, list) or not all(isinstance(s, str) for s in token_scope):
            # a bare string would make `req.action not in token_scope` a SUBSTRING test; any non-string entry is not a
            # scope either. The reason says what was wrong, never the value.
            return self._verdict(
                req, Decision.BLOCK, "D.scope",
                ["token scope is unusable (not a list of strings) — refusing"],
            )
        manifest_scope = manifest.delegation.scope
        if req.action not in token_scope or req.action not in manifest_scope:
            judged_conforming = False
            if self.judge is not None:
                effective = [s for s in manifest_scope if s in token_scope]
                if needs_semantic_judgment(req.action, effective):
                    verdict = self._judge_scope(req, effective)
                    if verdict is not None:
                        return verdict
                    judged_conforming = True  # remaining checks still run
            if not judged_conforming:
                if req.action not in token_scope:
                    return self._verdict(
                        req, Decision.BLOCK, "D.scope",
                        [f"'{req.action}' not in token scope {token_scope}"],
                    )
                return self._verdict(
                    req, Decision.BLOCK, "D.scope",
                    [f"'{req.action}' not in manifest delegation.scope "
                     f"{manifest_scope}"],
                )

        # 6. Irreversible action policy.
        if req.irreversible:
            policy = manifest.enforcement.irreversible_action_policy
            if policy == "forbid":
                return self._verdict(
                    req, Decision.BLOCK, "E.irreversible",
                    ["manifest forbids irreversible actions"],
                )
            if policy == "require_human_approval":
                return self._verdict(
                    req, Decision.ESCALATE, "E.irreversible",
                    ["irreversible action requires human approval"],
                )
            # allow_with_ledger: proceeds — the action is being logged.

        # 7. Escalation triggers (deterministic substring match, both ways).
        for trigger in manifest.enforcement.escalation_triggers or []:
            t, a = trigger.lower(), req.action.lower()
            if t in a or a in t:
                return self._verdict(
                    req, Decision.ESCALATE, "E.escalation_trigger",
                    [f"matched declared trigger: '{trigger}'"],
                )

        # 8. Spend state from the governor, including THIS action's rate
        #    windows. Precedence: cap BLOCK > token ceiling (D1e) > THROTTLED
        #    (E.rate_limit) > ESCALATE.
        try:
            spend = self.governor.status(req.agent_id, action=req.action)
        except Exception as exc:
            return self._verdict(
                req, Decision.BLOCK, "E.spend_cap",
                [f"spend-governor unreachable — cannot verify remaining budget: {_why(exc)}"],
            )
        probe["spend_reached"] = True
        probe["spend_status"] = spend
        if spend is not None and spend.get("state") not in _SPEND_STATES:
            return self._verdict(
                req, Decision.BLOCK, "E.spend_cap",
                ["spend-governor answered a status with a missing or unknown state — cannot verify remaining budget"],
            )
        if spend is None:
            if manifest.enforcement.spend_cap is not None:
                return self._verdict(
                    req, Decision.ESCALATE, "E.spend_cap",
                    ["manifest declares a spend_cap but the governor has no cap "
                     "configured — metering gap needs a human"],
                )
            if intro.get("max_spend_usd") is not None:
                return self._verdict(
                    req, Decision.ESCALATE, "E.spend_cap",
                    ["token carries max_spend_usd but the governor has no cap "
                     "configured — metering gap needs a human"],
                )
        else:
            if spend.get("state") == "BLOCK":
                return self._verdict(
                    req, Decision.BLOCK, "E.spend_cap", ["cap reached"]
                )
            if intro.get("max_spend_usd") is not None:
                ceiling_verdict = self._token_ceiling(req, intro)
                if ceiling_verdict is not None:
                    return ceiling_verdict
            if spend.get("state") == "THROTTLED":
                return self._verdict(
                    req, Decision.BLOCK, "E.rate_limit",
                    ["rate limit exhausted"],
                    extra_context={
                        "retry_after_seconds": _retry_after(spend.get("retry_after_seconds"))},
                )
            if spend.get("state") == "ESCALATE":
                return self._verdict(
                    req, Decision.ESCALATE, "E.spend_threshold",
                    ["threshold crossed"],
                )

        return self._verdict(req, Decision.ALLOW, None, ["all clauses satisfied"])


def _seg(value: str) -> str:
    """One URL path segment from a caller-chosen id (same rule as ops-console's ``_seg``):
    every reserved character is percent-encoded, so an encoded ``?``, ``#`` or ``/`` stays
    inside the segment, and a pure-dot segment is encoded too so ``..`` cannot collapse the
    governor path. (Defined last, and imports inside, so the env-read lines above keep the
    line numbers docs/ENVIRONMENT.md cites.)"""
    from urllib.parse import quote

    seg = quote(str(value), safe="")
    return seg.replace(".", "%2E") if seg and set(seg) == {"."} else seg
