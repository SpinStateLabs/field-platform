"""FastAPI surface for delegation-authority.

Order of operations on mint (ENFORCED, fail-closed):
1. registry confirms the agent exists and is active;
2. the DOA roster gate, when ``FIELD_DOA_ROSTER`` is set (see below);
3. the ledger acknowledges the mint event;
4. only then is the token persisted and returned.
Revoke follows the same ledger-first rule.

DOA roster gate (only when ``FIELD_DOA_ROSTER`` is set — unset is today's
behaviour exactly, recorded as ``doa_checked: false``). In this order:

* roster load — missing/unreadable/invalid ⇒ **503, before any ledger write**
  (a roster that cannot be read never degrades into an unchecked mint);
* ``granted_by`` on the roster and ``active`` ⇒ else **403 D.grantor**;
* requested scope ⊆ that grantor's ``allowed_scope`` ⇒ else **403 D.grantor**;
* the agent manifest resolved from the registry record's ``manifest_ref``
  (field-core's one resolver) — no ref / missing / invalid ⇒ **422 D.scope**,
  fail closed;
* requested scope ⊆ ``manifest.delegation.scope`` ⇒ else **422 D.scope**;
* ``manifest.delegation.expiry`` parseable and not in the past ⇒ else
  **422 D.manifest_expired** (PROVISIONAL id);
* token lifetime ≤ ``max_ttl_days`` (both the ``ttl_seconds`` and the
  ``expires_at`` form) ⇒ else **403 D.grantor**;
* token ``expires_at`` ≤ ``manifest.delegation.expiry`` (refused, never
  clamped) ⇒ else **422 D.manifest_expired**.

A ``ttl_seconds`` too large to represent as a date is **422** (``ttl_seconds is
out of range``), not an unhandled 500; it is computed after the registry
lookup (404/409/502) and before the roster steps. Refusals write no ledger event.

``holder``: a mint may bind its token to a public key, by the key's thumbprint,
or end the agent's binding with ``none``. A mint that says nothing takes the
binding written last for that agent. The mint's ledger event carries it,
``/introspect`` returns it, no token answer does. This service checks no proof.

``max_spend_usd`` (v1.2 D1e): the matched roster row's value is recorded on
the ledger row (``doa_row``) AND stamped on the token (``DelegationToken.
max_spend_usd``); ``/introspect`` returns it with ``issued_at``. This service
never enforces it — conformance-sentinel does, as ``E.spend_cap`` on the
agent's governor-metered spend since ``issued_at``. A mint with the roster
unset, or under a row without the key, carries no ceiling.
"""

from __future__ import annotations

import contextlib
import threading
import uuid

import os
import urllib.parse
from typing import Annotated
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request

from field_core import operator_auth, operator_health
from field_core.ids import REGISTRY_ID_MAX_LENGTH, REGISTRY_ID_PATTERN, registry_id_ok
from field_core.startup import warn_open
from starlette.concurrency import run_in_threadpool

from field_core.authn import install as install_authn
from field_core.http_errors import install_validation_handler
from field_core.buildinfo import build_sha
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

from delegation_authority import __version__
from delegation_authority.clients import (
    AgentNotActiveError,
    AgentNotRegisteredError,
    LedgerClient,
    LedgerUnreachableError,
    RegistryClient,
    RegistryUnreachableError,
)
from delegation_authority.doa import DoaRosterError, load_roster, roster_path
from delegation_authority.store import HolderChangedError, MintHolder, TokenNotFoundError, TokenStore
from field_core.clients import resolve_manifest_detail
from field_core.delegation import DelegationToken, IntrospectionResult, TokenStatus
from field_core.holder_proof import WEAK_THUMBPRINTS
from field_core.validation import parse_expiry

#: PROVISIONAL clause id (no existing D.* id fits a lapsed or overrun manifest
#: expiry; D.expired is the sentinel's token-status clause). Pending a ruling.
MANIFEST_EXPIRED = "D.manifest_expired"


#: Bounds on a mint request's scope list (a token's scope is matched by EXACT string, so a blank entry can only ever
#: match a blank action) and on the /oauth/introspect form body.
MAX_SCOPE_ENTRIES = 100
MAX_SCOPE_ENTRY_CHARS = 200
OAUTH_INTROSPECT_MAX_BODY = 16 * 1024
#: A holder is an unpadded base64url SHA-256 (43 characters; the last one carries four bits, so only these sixteen
#: spellings exist) or the word that ends a binding. Anything else could never be matched by a key.
HOLDER_PATTERN = r"^(?:[A-Za-z0-9_-]{42}[AEIMQUYcgkosw048]|none)$"
HOLDER_CHANGED_DETAIL = ("the agent's holder binding changed while this token was being minted; "
                         "nothing was stored, mint again")


class MintRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_id: str = Field(min_length=1, max_length=REGISTRY_ID_MAX_LENGTH, pattern=REGISTRY_ID_PATTERN)
    granted_by: str = Field(min_length=1, description="Human grantor — never an agent")
    scope: list[Annotated[str, StringConstraints(max_length=MAX_SCOPE_ENTRY_CHARS)]] = Field(
        min_length=1, max_length=MAX_SCOPE_ENTRIES)
    ttl_seconds: int | None = Field(default=None, gt=0)
    expires_at: datetime | None = None
    holder: str | None = Field(
        default=None, pattern=HOLDER_PATTERN,
        description="Thumbprint of the key that will hold the token, or 'none' to end the agent's binding")

    @field_validator("holder")
    @classmethod
    def _holder_can_hold(cls, value: str | None) -> str | None:
        """A small-order public key proves no possession of a secret: its thumbprint binds nothing and is refused."""
        if value in WEAK_THUMBPRINTS:
            raise ValueError("a weak public key cannot hold a token")
        return value

    @field_validator("granted_by")
    @classmethod
    def _grantor_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be blank")
        return value

    @field_validator("scope")
    @classmethod
    def _clean_scope(cls, value: list[str]) -> list[str]:
        """Refuse a blank entry and one with leading or trailing whitespace (an authority does not rewrite what it was
        asked to grant, and scope is matched by exact string); drop exact duplicates, keeping the first one's place."""
        if any(not entry.strip() for entry in value):
            raise ValueError("scope entries must not be blank")
        if any(entry != entry.strip() for entry in value):
            raise ValueError("scope entries must not have leading or trailing whitespace")
        return list(dict.fromkeys(value))

    @model_validator(mode="after")
    def _exactly_one_expiry(self) -> "MintRequest":
        if (self.ttl_seconds is None) == (self.expires_at is None):
            raise ValueError("provide exactly one of ttl_seconds or expires_at")
        return self


class IntrospectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token_id: str


class HealthResponse(operator_health.OperatorHealthFields):
    ok: bool
    service: str = "delegation-authority"
    version: str = __version__
    token_count: int
    build_sha: str | None = None  # FIELD_BUILD_SHA; "unknown" when unset


async def _read_capped(request: Request, limit: int) -> bytes:
    """The request body, or 413 once it is over `limit` bytes: a declared Content-Length over the cap is refused
    before a byte is read, and a body with none (chunked) is counted as it streams and abandoned at the cap, so an
    oversize body is never held in memory or decoded. Fixed text; the body is never echoed."""
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > limit:
        raise HTTPException(413, "request body too large")
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > limit:
            raise HTTPException(413, "request body too large")
        chunks.append(chunk)
    return b"".join(chunks)


def data_path() -> Path:
    root = Path(os.environ.get("FIELD_DATA_DIR", "./var"))
    return root / "delegation" / "tokens.sqlite3"


def _epoch(value: datetime) -> int:
    """Seconds since the epoch. A naive stored value is read as UTC — never as
    the server's local zone, which would shift `exp` by the UTC offset."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return int(value.timestamp())


def _clause(status: int, clause_id: str, message: str) -> HTTPException:
    """Refusal carrying the field-core clause id that fired."""
    return HTTPException(status, {"clause_id": clause_id, "message": message})


def stable_revocation_id(token_id: str) -> str:
    """The revocation id of a token is a function of its id (C-725, reviewer C-701 objections 1 and 2). A revoke that is
    retried after a crash between the ledger and the store, and the loser of a race between two processes, therefore
    write the SAME id: the ledger may hold more than one `delegation.revoke` event for a token (at least once: the
    ledger call precedes the write), but never two different revocation ids, and no event carries an id the token
    does not store."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"field:delegation-revoke:{token_id}"))


class _KeyedLocks:
    """One lock per key, created on demand and dropped when nobody holds or waits for it (bounded by the revokes in
    flight). A slow ledger append for one token no longer blocks the revoke of another (C-701 objection 3)."""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._entries: dict[str, list] = {}

    @contextlib.contextmanager
    def hold(self, key: str):
        with self._guard:
            entry = self._entries.setdefault(key, [threading.Lock(), 0])
            entry[1] += 1
        try:
            with entry[0]:
                yield
        finally:
            with self._guard:
                entry[1] -= 1
                if entry[1] == 0:
                    self._entries.pop(key, None)


def create_app(
    store: TokenStore | None = None,
    ledger: LedgerClient | None = None,
    registry: RegistryClient | None = None,
) -> FastAPI:
    app = FastAPI(
        title="delegation-authority",
        version=__version__,
        description="Scoped, expiring, revocable delegation tokens (FIELD letter D).",
    )
    install_authn(app)
    install_validation_handler(app)
    app.state.store = store or TokenStore(data_path())
    app.state.ledger = ledger or LedgerClient()
    app.state.registry = registry or RegistryClient()
    app.state.revoke_locks = _KeyedLocks()    # C-725: one revoke of a TOKEN at a time in this process (not of all tokens)

    def _store() -> TokenStore:
        return app.state.store

    @app.get("/health", response_model=HealthResponse)
    def health() -> HealthResponse:
        return HealthResponse(ok=True, token_count=_store().count(),
                              build_sha=build_sha(), **op_health.health_fields())

    op_health = operator_health.install(app, ledger_getter=lambda a: a.state.ledger)
    guard_mint = op_health.guard("mint")

    @app.post("/tokens", response_model=DelegationToken, status_code=201)
    def mint(req: MintRequest, _op: object = Depends(guard_mint)) -> DelegationToken:
        # (one positional argument: `delegation doa check` calls this handler directly)
        try:
            via_alias = operator_auth.check_granted_by(operator_auth.current(), req.granted_by)
        except operator_auth.OperatorRefused as exc:
            raise op_health.http_refusal(exc, action="mint", path="/tokens", headers={},
                                         claimed=operator_auth.current().claimed) from None
        try:
            record = app.state.registry.require_active_agent(req.agent_id)
        except AgentNotRegisteredError:
            raise HTTPException(404, f"agent '{req.agent_id}' is not registered")
        except AgentNotActiveError as exc:
            raise HTTPException(409, str(exc))
        except RegistryUnreachableError as exc:
            raise HTTPException(502, f"registry unreachable — refusing to mint: {exc}")
        if via_alias:
            # P35: granted_by is the caller's own alias (no mint_for_others), so the
            # AGENT bounds it too: its manifest must list this identity (the machine
            # verifier reaches the canaries only). Before the roster and any write.
            try:
                operator_auth.check_explicitly_listed(operator_auth.current(), record.get("manifest_ref"))
            except operator_auth.OperatorRefused as exc:
                raise op_health.http_refusal(exc, action="mint", path="/tokens", headers={},
                                             claimed=operator_auth.current().claimed,
                                             agent_id=req.agent_id) from None

        now = datetime.now(timezone.utc)
        try:
            expires = req.expires_at or now + timedelta(seconds=req.ttl_seconds)
        except OverflowError:
            # ttl_seconds is an unbounded int: timedelta()/datetime addition
            # overflow past ~year 9999. A bad TTL is a 422, never a 500.
            raise HTTPException(422, "ttl_seconds is out of range")
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        if expires <= now:
            raise HTTPException(422, "expires_at is in the past")

        doa_checked = False
        doa_row: dict[str, object] | None = None
        ceiling: float | None = None  # D1e: the matched roster row's max_spend_usd
        configured = roster_path()
        if configured:
            # Fail closed: a roster we cannot read is never an unchecked mint.
            try:
                roster = load_roster(configured)
            except DoaRosterError as exc:
                raise HTTPException(
                    503, f"DOA roster unavailable — refusing to mint: {exc}"
                )
            doa_checked = True

            row = roster.find(req.granted_by)
            if row is None:
                raise _clause(
                    403,
                    "D.grantor",
                    f"grantor '{req.granted_by}' is not on the DOA roster",
                )
            if not row.active:
                raise _clause(
                    403,
                    "D.grantor",
                    f"grantor '{req.granted_by}' is on the DOA roster but inactive",
                )
            doa_row = row.ledger_row()
            ceiling = row.max_spend_usd

            beyond = row.may_delegate(req.scope)
            if beyond:
                raise _clause(
                    403,
                    "D.grantor",
                    f"grantor '{row.grantor}' may not delegate {beyond}",
                )

            manifest, reason = resolve_manifest_detail(record.get("manifest_ref"))
            if manifest is None:
                raise _clause(
                    422,
                    "D.scope",
                    f"no valid FIELD manifest for '{req.agent_id}' ({reason}) — "
                    "scope cannot be checked against the manifest, refusing to mint",
                )
            declared = set(manifest.delegation.scope)
            outside = [s for s in req.scope if s not in declared]
            if outside:
                raise _clause(
                    422,
                    "D.scope",
                    f"{outside} outside the agent manifest's delegation.scope",
                )

            # RT-MINT-1: the manifest's own delegation.expiry bounds the grant.
            # A lapsed manifest mints nothing, and no token may outlive it
            # (refused, never clamped: a silently shortened token would break
            # the renewal tools' exact-lifetime proof). Date-only values are
            # midnight UTC, as field-core's validation reads them.
            manifest_expiry = parse_expiry(manifest.delegation.expiry)
            if manifest_expiry is None:
                raise _clause(
                    422,
                    MANIFEST_EXPIRED,
                    f"agent manifest delegation.expiry "
                    f"'{manifest.delegation.expiry}' is unparseable — refusing to mint",
                )
            if manifest_expiry <= now:
                raise _clause(
                    422,
                    MANIFEST_EXPIRED,
                    f"agent manifest delegation.expiry {manifest.delegation.expiry} "
                    "is in the past — refusing to mint",
                )
            # Covers both expiry forms: ttl_seconds and expires_at collapse to
            # the same computed lifetime above.
            if expires - now > timedelta(days=row.max_ttl_days):
                raise _clause(
                    403,
                    "D.grantor",
                    f"token lifetime exceeds grantor '{row.grantor}' "
                    f"max_ttl_days={row.max_ttl_days}",
                )

            # Runs after the grantor cap: an over-cap token under a LIVE manifest is
            # 403 D.grantor. (A LAPSED manifest is refused earlier, 422, whatever the TTL.)
            if expires > manifest_expiry:
                raise _clause(
                    422,
                    MANIFEST_EXPIRED,
                    f"token expires_at {expires.isoformat()} is after the agent "
                    f"manifest's delegation.expiry {manifest.delegation.expiry}",
                )

        if not via_alias:
            # P35 review F2: a list-bound identity (the machine verifier) is bounded by
            # the AGENT for every mint, not only under its alias and not only when the
            # DOA roster is armed: with FIELD_DOA_ROSTER unset, granted_by equal to its
            # own id would otherwise mint for any agent. After the roster (which, armed,
            # refuses its own id first: no roster row names svc-verifier-*), before any
            # write. A no-op for every other identity and outside ENFORCE.
            try:
                operator_auth.check_list_bound_reach(operator_auth.current(), record.get("manifest_ref"))
            except operator_auth.OperatorRefused as exc:
                raise op_health.http_refusal(exc, action="mint", path="/tokens", headers={},
                                             claimed=operator_auth.current().claimed,
                                             agent_id=req.agent_id) from None

        token = DelegationToken(
            agent_id=req.agent_id,
            granted_by=req.granted_by,
            scope=req.scope,
            issued_at=now,
            expires_at=expires,
            max_spend_usd=ceiling,
        )
        holder = _store().next_holder(token.agent_id, req.holder)
        try:
            app.state.ledger.append(
                "delegation.mint",
                payload={
                    "token_id": token.token_id,
                    "granted_by": token.granted_by,
                    "scope": token.scope,
                    "expires_at": token.expires_at.isoformat(),
                    "doa_checked": doa_checked,
                    "doa_row": doa_row,
                    # present only when there is one: an unbound mint's event is as it was
                    **({} if holder is None else {"holder": holder}),
                },
                # keyed by the registry record's own id (the request's, already inside the rule, if it names none)
                agent_id=record["agent_id"] if registry_id_ok(record.get("agent_id")) else token.agent_id,
            )
        except LedgerUnreachableError as exc:
            # Fail closed: unauditable authority must not exist.
            raise HTTPException(502, f"ledger unreachable — refusing to mint: {exc}")
        try:
            return _store().save(token, MintHolder(requested=req.holder, recorded=holder))
        except HolderChangedError:
            raise HTTPException(409, HOLDER_CHANGED_DETAIL)

    @app.get("/tokens", response_model=list[DelegationToken])
    def list_tokens(agent_id: str | None = None) -> list[DelegationToken]:
        return _store().list(agent_id=agent_id)

    @app.get("/tokens/{token_id}", response_model=DelegationToken)
    def get_token(token_id: str) -> DelegationToken:
        try:
            return _store().get(token_id)
        except TokenNotFoundError:
            raise HTTPException(404, f"token '{token_id}' not found")

    guard_revoke = op_health.guard("revoke")

    @app.post("/tokens/{token_id}/revoke", response_model=DelegationToken)
    def revoke(token_id: str, _op: object = Depends(guard_revoke)) -> DelegationToken:
        try:
            token = _store().get(token_id)
        except TokenNotFoundError:
            auth = operator_auth.current()
            if operator_auth.list_bound_applies(auth):
                # C-13 (reviewer C-2 condition 4): on THIS route a list-bound identity does not
                # learn, by 404 versus 403, which token ids exist: an unknown token answers like a
                # token of an agent whose manifest does not name it. LIMIT (reviewer C-114
                # F-C111-2): GET /tokens and GET /tokens/{id} carry no operator guard and still
                # answer 200 or 404 to any holder of the perimeter secret, so an enumerating caller
                # learns the ids anyway; closing that needs a read guard on both (card C-116).
                raise op_health.http_refusal(
                    operator_auth.OperatorRefused(403, operator_auth.FORBIDDEN_DETAIL),
                    action="revoke", path=f"/tokens/{token_id}/revoke", headers={},
                    claimed=auth.claimed) from None
            raise HTTPException(404, f"token '{token_id}' not found")
        auth = operator_auth.current()
        if operator_auth.list_bound_applies(auth):
            # P35 review F1: a list-bound identity (the machine verifier) revokes only
            # the tokens of an agent whose manifest names it; without this it could list
            # every token and stop production agents. The registry record gives the
            # manifest_ref; an agent the registry no longer knows has none (403). Every
            # other identity, and OFF / LOG-ONLY, is unchanged (no registry call).
            try:
                agent_record = app.state.registry.get_agent(token.agent_id)
            except AgentNotRegisteredError:
                agent_record = {}
            except RegistryUnreachableError as exc:
                raise HTTPException(502, f"registry unreachable — refusing to revoke: {exc}")
            try:
                operator_auth.check_list_bound_reach(auth, agent_record.get("manifest_ref"))
            except operator_auth.OperatorRefused as exc:
                raise op_health.http_refusal(exc, action="revoke", path=f"/tokens/{token_id}/revoke",
                                             headers={}, claimed=auth.claimed,
                                             agent_id=(token.agent_id if registry_id_ok(token.agent_id)
                                                       else None)) from None
        # C-625 (reviewer C-527 F-C527-4) and C-725 (reviewer C-701): the check, the ledger event and the write are one
        # step per token in this process (a per-token lock, re-read under it; the write is conditional on the row still
        # being unrevoked, `save_revoked`). GUARANTEE, stated as it holds: at most one revocation id per token, and it
        # is the same id on every attempt (`stable_revocation_id`); the ledger gets AT LEAST ONE `delegation.revoke`
        # event, because the ledger call precedes the write (ledger-first): a crash between the two, or a second
        # process, can add a repeat event with the same id, never a different one. So `delegation.revoke` means
        # "revoke REQUESTED" (C-821, reviewer C-692 F-C692-1): until the write lands (a crash window) the token still
        # introspects active; a retry finishes it. No sweep finishes it for you: named out of scope.
        with app.state.revoke_locks.hold(token_id):
            try:
                token = _store().get(token_id)
            except TokenNotFoundError:
                raise HTTPException(404, f"token '{token_id}' not found")
            if token.revoked:
                return token  # idempotent: the first revocation id, no second event
            revoked = token.revoke().model_copy(update={"revocation_id": stable_revocation_id(token.token_id)})
            try:
                app.state.ledger.append(
                    "delegation.revoke",
                    payload={
                        "token_id": token.token_id,
                        "revocation_id": revoked.revocation_id,
                    },
                    # a token stored before the id rule may name no registry id: the revoke must still be recorded
                    agent_id=token.agent_id if registry_id_ok(token.agent_id) else None,
                )
            except LedgerUnreachableError as exc:
                # C-821 (reviewer C-692 F-C692-3): an answer from the ledger (401, 403, 422, 500 ...) is a refusal, not
                # an outage: say which (the status only, never the body); fail closed either way (502, token unrevoked)
                if exc.status_code is not None:
                    raise HTTPException(502, f"ledger refused (HTTP {exc.status_code}) — refusing to revoke")
                raise HTTPException(502, f"ledger unreachable — refusing to revoke: {exc}")
            return _store().save_revoked(revoked)

    @app.post("/introspect", response_model=IntrospectionResult)
    def introspect(req: IntrospectRequest) -> IntrospectionResult:
        try:
            token = _store().get(req.token_id)
        except TokenNotFoundError:
            return IntrospectionResult(
                token_id=req.token_id,
                active=False,
                status=TokenStatus.REVOKED,
                reason="unknown token id — treated as revoked (fail closed)",
            )
        status = token.status()
        return IntrospectionResult(
            token_id=token.token_id,
            active=status is TokenStatus.ACTIVE,
            status=status,
            agent_id=token.agent_id,
            scope=token.scope,
            expires_at=token.expires_at,
            reason=None if status is TokenStatus.ACTIVE else f"token is {status.value}",
            issued_at=token.issued_at,
            max_spend_usd=token.max_spend_usd,
            holder=_store().holder_of(token.token_id),
        )

    @app.post("/oauth/introspect", response_model=None)
    async def oauth_introspect(request: Request) -> dict[str, object]:
        """RFC 7662-shaped introspection over `application/x-www-form-urlencoded`.

        The body is parsed by hand with ``urllib.parse.parse_qs``: declaring a
        ``Form()`` parameter needs ``python-multipart``, which is not installed,
        and its absence makes ``create_app()`` raise at route registration —
        which would break every suite that builds this app.

        Deliberate response choices, also stated in the README:
        * ``scope`` is the RFC's space-delimited string, and ``scope_list``
          (an RFC-permitted extension member) carries the exact FIELD scope
          strings, because FIELD scopes contain spaces ("read timesheets") and
          the standard field alone cannot be split back apart;
        * ``token_type: "opaque"`` is this spec's choice, not an
          RFC-registered value — these tokens are database records, not
          bearer credentials;
        * revoked, expired and unknown all return exactly ``{"active": false}``
          and nothing else: an introspection response must not leak WHY.
        """
        raw = await _read_capped(request, OAUTH_INTROSPECT_MAX_BODY)
        fields = urllib.parse.parse_qs(raw.decode("utf-8", errors="replace"))
        # C-625 F-C527-5: the token id is matched EXACTLY, as POST /introspect matches it: a padded id is a different
        # string, so it is an unknown token (`{"active": false}`); only an empty or all-blank field is a 400
        token_id = (fields.get("token") or [""])[0]
        if not token_id.strip():
            raise HTTPException(
                400,
                "form field 'token' is required "
                "(application/x-www-form-urlencoded, RFC 7662 §2.1)",
            )
        try:
            # Off the event loop: this handler is async (it reads the raw
            # body), and TokenStore.get waits on the store's threading.Lock.
            # Called inline, that wait stalled every other request to the
            # service (tests/test_oauth_introspect_event_loop.py).
            token = await run_in_threadpool(_store().get, token_id)
        except TokenNotFoundError:
            return {"active": False}
        if token.status() is not TokenStatus.ACTIVE:
            return {"active": False}
        return {
            "active": True,
            "scope": " ".join(token.scope),
            "scope_list": list(token.scope),
            "exp": _epoch(token.expires_at),
            "iat": _epoch(token.issued_at),
            "sub": token.agent_id,
            "client_id": token.agent_id,
            "token_type": "opaque",
        }

    warn_open("delegation-authority", operator_layer=True)
    return app
