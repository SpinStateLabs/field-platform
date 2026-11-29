"""FastAPI surface for the sealed ledger."""

from __future__ import annotations

import asyncio
import errno
import logging
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Callable

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response

from field_core import alerts, operator_auth, operator_health
from field_core.startup import warn_open

from field_core.authn import install as install_authn
from field_core.http_errors import install_validation_handler
from field_core.buildinfo import build_sha
from pydantic import BaseModel, Field, StrictBool, TypeAdapter, field_validator, model_serializer

from field_core.ledger import ChainVerification, LedgerEvent, reject_non_finite, reject_too_deep
from field_core.signing import key_fingerprint
from sealed_ledger import __version__, operator_observer
from sealed_ledger.retention import RetentionCheck, purge_refusal, retention_check
from sealed_ledger.store import (
    CALLER_KEYRING_ENV,
    MAX_RETENTION_DAYS,
    REQUIRE_CALLER_SIGNATURE_ENV,
    REQUIRE_SIGNING_ENV,
    RESERVED_EVENT_PREFIX,
    SEAL_UNSIGNED,
    SIGN_KEY_ENV,
    ArchiveRefused,
    CallerPolicy,
    CallerRefused,
    ExportSummary,
    HoldConflict,
    InvalidTimeBound,
    LedgerBusy,
    LedgerCorrupt,
    LedgerStore,
    LegalHoldActive,
    NoAnchorKey,
    RotationRefused,
    RotationResult,
    SigningConfig,
    SigningRequired,
    load_caller_policy,
    load_signing_config,
)

ANCHOR_KEY_ENV = "FIELD_LEDGER_ANCHOR_KEY"
ARCHIVE_DIR_ENV = "FIELD_LEDGER_ARCHIVE_DIR"
OLD_ANCHOR_KEYS_ENV = "FIELD_LEDGER_ANCHOR_OLD_PUBLIC_KEYS"
_UNSET: Any = object()
_PURGE_REPLIES = (
    (LegalHoldActive, 423, "a legal hold is in place: the purge stopped"),
    (ArchiveRefused, 422, "retention purge refused, nothing deleted: a segment cannot be proven safe to delete"),
    ((NoAnchorKey, LedgerBusy, SigningRequired), 503, "retention purge unavailable: no usable anchor key, or the ledger is busy"),
    ((LedgerCorrupt, OSError), 500, "retention purge failed: verify the ledger"),
)
# S5-10: caps on the free text that lands in the hash chain (a hostile or buggy caller otherwise writes megabytes into
# every event, forever). The append PAYLOAD is deliberately not capped here: that is a separate decision.
NAME_MAX = 200
REASON_MAX = 2000

#: B-GL-heavy-route-inflight: how many whole-ledger requests (GET /verify, GET /events with no filter) one ledger
#: process runs at once. Default 1; 0 = no limit (the queueing that preceded this). A request past the limit is
#: refused at once with 503 "ledger busy: ..." and a Retry-After header, so a slow whole-chain read never queues
#: more behind it on a small machine.
HEAVY_INFLIGHT_ENV = "FIELD_LEDGER_HEAVY_INFLIGHT"
HEAVY_RETRY_AFTER_ENV = "FIELD_LEDGER_HEAVY_RETRY_AFTER_S"
DEFAULT_HEAVY_RETRY_AFTER_S = 5


def heavy_inflight_limit() -> int:
    """FIELD_LEDGER_HEAVY_INFLIGHT: a whole number >= 0 of at most 9 digits; anything else is the default 1
    (a longer value made int() raise past 4300 digits and stopped the app at start)."""
    raw = os.environ.get(HEAVY_INFLIGHT_ENV, "").strip()
    return int(raw) if raw.isascii() and raw.isdecimal() and len(raw) <= 9 else 1


def heavy_retry_after_s() -> int:
    """FIELD_LEDGER_HEAVY_RETRY_AFTER_S: a whole number >= 1 of at most 9 digits; anything else is 5 (a longer value
    made int() raise inside the refusal path, turning the 503 into a 500)."""
    raw = os.environ.get(HEAVY_RETRY_AFTER_ENV, "").strip()
    return int(raw) if raw.isascii() and raw.isdecimal() and len(raw) <= 9 and int(raw) >= 1 else DEFAULT_HEAVY_RETRY_AFTER_S


class HeavyAdmission:
    """Counts the whole-ledger requests in flight. ``try_acquire`` never blocks. The slot is given back by a
    done-callback on the executor future (``submit``), so it is released when the WORK ends, however it ends:
    finished, raised, or cancelled before it started (a client that left). A request that stops waiting does not
    free the slot while its thread is still working."""

    def __init__(self, limit: int):
        self.limit = limit  # 0 = no limit
        self._lock = threading.Lock()
        self.inflight = 0

    def try_acquire(self) -> bool:
        with self._lock:
            if self.limit and self.inflight >= self.limit:
                return False
            self.inflight += 1
            return True

    def release(self) -> None:
        with self._lock:
            self.inflight -= 1

    def submit(self, executor: ThreadPoolExecutor, fn: Callable[[], Any]):
        """Run ``fn`` on ``executor`` holding a slot taken by ``try_acquire``; the slot is released when the future is
        done (or cancelled). Returns the concurrent future."""
        try:
            fut = executor.submit(fn)
        except BaseException:
            self.release()
            raise
        fut.add_done_callback(lambda _f: self.release())
        return fut


#: B-RT1 (F-H1-3): the event types this repo emits are all lower-case dotted
#: tokens. Anything else (zero-width or BOM prefix, U+2024 dot leader, spaces,
#: upper case) is refused with the fixed 422, which never repeats the input.
EVENT_TYPE_PATTERN = r"^[a-z0-9_.-]+$"


class AppendRequest(BaseModel):
    event_type: str = Field(min_length=1, max_length=NAME_MAX, pattern=EVENT_TYPE_PATTERN)
    agent_id: str | None = Field(None, max_length=NAME_MAX)
    payload: dict[str, Any] = Field(default_factory=dict)

    @field_validator("payload")
    @classmethod
    def _payload_is_finite(cls, value: dict[str, Any]) -> dict[str, Any]:
        reject_too_deep(value)    # B101: deeper than the serializer's own limit was a bare 500 (nothing written); now a 422
        reject_non_finite(value)  # NaN/Infinity would seal an event that cannot re-verify
        return value

    # F2b (additive): the caller's claim. All three absent = a pre-F2b body.
    # A ledger without F2b ignores them (this model never forbade extras).
    # Bounded (S12-19): a valid ed25519 base64 signature is 88 characters, a caller id is at most 63.
    caller_id: str | None = Field(default=None, max_length=200)
    caller_ts: str | None = Field(default=None, max_length=64)
    caller_signature: str | None = Field(default=None, max_length=200)

    @field_validator("event_type")
    @classmethod
    def _event_type_not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("event_type must not be blank")
        return v

    def caller_claim(self) -> dict[str, Any] | None:
        """The three caller fields, or None when the body carried none."""
        claim = {"caller_id": self.caller_id, "caller_ts": self.caller_ts,
                 "caller_signature": self.caller_signature}
        return None if all(v is None for v in claim.values()) else claim


class RotateRequest(BaseModel):
    operator: str = Field(min_length=1, max_length=NAME_MAX)
    reason: str = Field(min_length=1, max_length=REASON_MAX)


class HoldRequest(BaseModel):
    by: str = Field(min_length=1, max_length=NAME_MAX)
    reason: str = Field(min_length=1, max_length=REASON_MAX)


class HoldReleaseRequest(BaseModel):
    by: str = Field(min_length=1, max_length=NAME_MAX)


class HoldStatus(BaseModel):
    held: bool
    hold: dict[str, Any] | None = None


class RetentionApplyRequest(BaseModel):
    days: int = Field(ge=0, le=MAX_RETENTION_DAYS,
                      description="archive closed segments closed more than this many days ago")
    operator: str = Field(min_length=1, max_length=NAME_MAX)
    archive_dir: str | None = Field(
        None, description="default FIELD_LEDGER_ARCHIVE_DIR, else FIELD_DATA_DIR/ledger-archive"
    )
    allow_external: StrictBool = False


class RetentionApplyResult(BaseModel):
    archived_segments: list[int]
    completed_moves: list[int]
    pending_moves: list[dict[str, Any]]
    archive_dir: str
    retention_event_hash: str | None = None
    closeouts_written: list[int] = Field(default_factory=list)   # needs FIELD_LEDGER_ANCHOR_KEY


class RetentionPurgeRequest(BaseModel):
    days: int = Field(ge=0, le=MAX_RETENTION_DAYS,
                      description="delete the archive files of segments closed more than this many days ago")
    operator: str = Field(min_length=1, max_length=NAME_MAX)


class RetentionPurgeResult(BaseModel):
    purged_segments: list[int]
    intent_event_hash: str | None = None
    purged_event_hash: str | None = None


class HealthResponse(operator_health.OperatorHealthFields):
    ok: bool
    service: str = "sealed-ledger"
    version: str = __version__
    event_count: int  # GLOBAL chain length (== /verify length)
    head_hash: str
    earliest_live_index: int = 0  # > 0 once old segments are archived
    earliest_live_ts: str | None = None
    build_sha: str | None = None  # FIELD_BUILD_SHA; "unknown" when unset
    # F2 per-event signing (every field always present except key_error):
    appendable: bool = True  # false exactly when signing is required and no key is loaded
    signing: str = "off"  # "on" | "off" | "error" (path set, key not loadable)
    key_fingerprint: str | None = None  # sha-256 over the raw 32-byte public key
    seal_algorithm: str = SEAL_UNSIGNED  # ed25519-signed-chain when on, sha-256-chain otherwise
    require_signing: bool = False  # FIELD_LEDGER_REQUIRE_SIGNING=1
    key_error: str | None = None  # ONLY when signing == "error" (omitted otherwise)
    # F2b caller signatures (always present):
    caller_keyring: str = "off"  # "on" when FIELD_LEDGER_CALLER_KEYRING names a directory
    caller_keys: int = 0  # <caller_id>.pub.pem files in it (0 when off or unreadable)
    require_caller_signature: bool = False  # FIELD_LEDGER_REQUIRE_CALLER_SIGNATURE=1
    # S8-22: a non-blank value that is not a recognised on/off spelling reads as OFF (the pinned parse);
    # these say so, so a typo does not look like a deliberate off.
    require_signing_value_ignored: bool = False
    require_caller_signature_value_ignored: bool = False
    # G23: ntfy alert counters (field_core.alerts.health_fields; never the topic, token or URL), always present:
    alerts_channel: str = "ntfy"
    alerts_configured: bool = False
    alerts_config_error: str | None = None
    alerts_sent: int = 0
    alerts_failed: int = 0
    alerts_content_withheld: int = 0
    alerts_last_failure_reason: str | None = None
    alerts_last_failure_class: str | None = None
    alerts_last_failure_at: str | None = None
    alerts_last_success_at: str | None = None
    # S11-20: the served read-lane width and whether FIELD_LEDGER_READ_CONCURRENCY was refused (never the value):
    read_concurrency: int = 1
    read_concurrency_invalid: bool = False

    # No return annotation on purpose (OpenAPI keeps the fields; see ledger.py).
    @model_serializer(mode="wrap")
    def _omit_key_error_unless_error(self, handler):
        data = handler(self)
        if isinstance(data, dict) and data.get("signing") != "error":
            data.pop("key_error", None)
        return data


_log = logging.getLogger(__name__)

MAX_OUT_DIR = 4096


def _bad_out_dir(value: str) -> bool:
    """A NUL byte, a lone surrogate or more than 4096 characters: Path() and mkdir would raise
    ValueError (a 500) before any handler. Checked before the path is touched."""
    if len(value) > MAX_OUT_DIR or "\x00" in value:
        return True
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return True
    return False


def data_root() -> Path:
    return Path(os.environ.get("FIELD_DATA_DIR", "./var"))


def data_path() -> Path:
    return data_root() / "ledger" / "events.jsonl"


_log = logging.getLogger(__name__)

_FLAG_ON = ("1", "true", "yes", "on")
_FLAG_OFF = ("0", "false", "no", "off")


def flag_value_ignored(env_name: str) -> bool:
    """True when ``env_name`` holds a non-blank value that is neither a recognised ON nor a recognised
    OFF spelling. The parse still reads it as OFF (pinned), so a typo such as ``enabled`` or ``treu``
    silently leaves a fail-closed policy off: this makes that visible (S8-22)."""
    raw = os.environ.get(env_name, "").strip().lower()
    return bool(raw) and raw not in _FLAG_ON and raw not in _FLAG_OFF


def require_signing_from_env() -> bool:
    """FIELD_LEDGER_REQUIRE_SIGNING: exactly ``1`` (or true/yes/on, any case)
    arms the fail-closed policy; unset, blank, ``0`` or anything else is off
    (the default, today's behaviour)."""
    return os.environ.get(REQUIRE_SIGNING_ENV, "").strip().lower() in ("1", "true", "yes", "on")


def signing_config_from_env() -> SigningConfig:
    """F2: FIELD_LEDGER_SIGN_KEY (a PEM path; blank = no key) and
    FIELD_LEDGER_REQUIRE_SIGNING, read ONCE at store/app start. A missing,
    unreadable or malformed key never raises: ``signing: error`` on /health
    and behaviour follows the require flag. The anchor key
    (FIELD_LEDGER_ANCHOR_KEY) is a separate key and is not read here."""
    return load_signing_config(os.environ.get(SIGN_KEY_ENV), require_signing_from_env())


def require_caller_signature_from_env() -> bool:
    """FIELD_LEDGER_REQUIRE_CALLER_SIGNATURE: the same parse as
    ``require_signing_from_env`` (exactly 1/true/yes/on arms it)."""
    return os.environ.get(REQUIRE_CALLER_SIGNATURE_ENV, "").strip().lower() in ("1", "true", "yes", "on")


def caller_policy_from_env() -> CallerPolicy:
    """F2b: FIELD_LEDGER_CALLER_KEYRING (a directory of ``<caller_id>.pub.pem``;
    blank = no keyring, every caller claim refused) and
    FIELD_LEDGER_REQUIRE_CALLER_SIGNATURE, read ONCE at store/app start. A
    missing directory never raises: ``caller_keys: 0`` on /health and every
    caller is unknown."""
    return load_caller_policy(os.environ.get(CALLER_KEYRING_ENV), require_caller_signature_from_env())


def open_store(path: str | Path | None = None) -> LedgerStore:
    """A store on ``path`` (default the served data path) with the F2 signing
    policy and the F2b caller policy from the environment — the served app
    and every CLI verb open stores through this, so an offline ``ledger
    append --path`` on the box signs with the same key the service does
    (and, as the ledger's own append, carries no caller fields)."""
    return LedgerStore(path if path is not None else data_path(), signing=signing_config_from_env(),
                       caller=caller_policy_from_env())


def default_archive_dir() -> Path:
    """FIELD_LEDGER_ARCHIVE_DIR when set (blank = unset), else FIELD_DATA_DIR/ledger-archive."""
    raw = os.environ.get(ARCHIVE_DIR_ENV, "").strip()
    return Path(raw) if raw else data_root() / "ledger-archive"


def old_anchor_public_keys() -> tuple[str, ...]:
    """The PEM files named (comma-separated) by FIELD_LEDGER_ANCHOR_OLD_PUBLIC_KEYS: public halves of anchor keys
    used before. One that cannot be read is ``NoAnchorKey``: a purge then deletes nothing."""
    pems: list[str] = []
    for name in os.environ.get(OLD_ANCHOR_KEYS_ENV, "").split(","):
        if not name.strip():
            continue
        try:
            pem = Path(name.strip()).read_text(encoding="ascii")
            key_fingerprint(pem)
        except (OSError, UnicodeError, ValueError, TypeError, UnsupportedAlgorithm) as exc:
            raise NoAnchorKey(f"an old anchor public key is unusable ({type(exc).__name__})") from None
        pems.append(pem)
    return tuple(pems)


def load_anchor_key(key_path: str | Path | None = None) -> str:
    """The rotation signing key: the PEM file ``key_path``, else the one named
    by FIELD_LEDGER_ANCHOR_KEY, read on every call (the served route calls it
    per request). Every failure is ``NoAnchorKey`` (HTTP 503) — never a
    process exit, never an unsigned rotation. Messages name the failure, never
    key material."""
    source = "--key" if key_path else ANCHOR_KEY_ENV
    key_path = key_path or os.environ.get(ANCHOR_KEY_ENV)
    if not key_path:
        raise NoAnchorKey("no anchor key configured")
    try:
        pem = Path(key_path).read_text(encoding="ascii")
    except (OSError, UnicodeError, ValueError) as exc:
        raise NoAnchorKey(f"anchor key unreadable ({source}): {type(exc).__name__}") from None
    try:
        key = serialization.load_pem_private_key(pem.encode("ascii"), password=None)
    except (TypeError, ValueError, UnicodeError, UnsupportedAlgorithm) as exc:
        raise NoAnchorKey(
            f"anchor key unusable ({source}): not a PEM private key ({type(exc).__name__})"
        ) from None
    if not isinstance(key, Ed25519PrivateKey):
        raise NoAnchorKey(f"anchor key unusable ({source}): not Ed25519")
    return pem


def _open_default_store() -> LedgerStore:
    """The served store. A crashed rotation is finished (or undone) at startup,
    and ONLY if one is pending: a clean ledger is never written at startup.
    If reconcile cannot run, the service still starts: reads report the break
    and every write answers 500/503 until an operator acts."""
    store = open_store()  # F2: the signing key is loaded here, once; never a process exit
    try:
        if store.needs_reconcile():
            store.reconcile()
    except (LedgerCorrupt, LedgerBusy):
        pass
    return store


def create_app(store: LedgerStore | None = None, registry: Any = _UNSET,
               observe_fetch: Callable[[str], Any] | None = None) -> FastAPI:
    """``registry`` feeds ``/retention/check`` (anything with ``list_agents()``).
    Not given: disabled when ``store`` is injected (deterministic, no network —
    every test stack), else a ``RegistryClient()`` built per request from the
    environment (the ledger starts before the registry). ``None`` disables:
    the check then answers ``unavailable``.

    Phase G C-6: when FIELD_LEDGER_OBSERVE_EVERY arms it, the operator observer
    (``sealed_ledger.operator_observer``) runs on a daemon thread for the life
    of the app and writes ``operator.mode_changed`` /
    ``operator.registry_changed`` through the ledger's own store append.
    ``observe_fetch`` replaces its HTTP GET (tests)."""

    @asynccontextmanager
    async def _lifespan(app: FastAPI):
        observer = app.state.operator_observer
        if observer is not None:
            app.state.operator_observer_thread = threading.Thread(
                target=observer.run_every,
                args=(app.state.operator_observer_every, app.state.operator_observer_stop),
                name="ledger-operator-observer", daemon=True)
            app.state.operator_observer_thread.start()
        try:
            yield
        finally:
            app.state.operator_observer_stop.set()
            t = app.state.operator_observer_thread
            if t is not None:
                t.join(operator_observer.FETCH_TIMEOUT_S * 2)

    app = FastAPI(
        title="sealed-ledger",
        version=__version__,
        description="Append-only, sha-256 hash-chained event ledger (FIELD letter L).",
        lifespan=_lifespan,
    )
    install_authn(app)
    install_validation_handler(app)
    # Phase G. operator.unauthenticated (log-only mode) goes through the
    # ledger's own store: no HTTP hop to itself. PG0-CORE-R1-13: the ledger
    # has no identity (design 2.2.1), so its own guards' records are stamped
    # ``self_reported: true``, like every identity-less caller's (C-15).
    class _SelfLedger:
        def append(self, event_type, payload, agent_id=None):
            if event_type in operator_auth.SELF_REPORTABLE_EVENT_TYPES:
                payload = {**payload, "self_reported": True}
            app.state.store.append(event_type, payload, agent_id)

    # C-8 / C-16: the /health operator block and operator.refused, both
    # through the same self-append (never an HTTP hop to itself).
    op_health = operator_health.install(app, ledger_getter=lambda a: _SelfLedger())
    guard_rotate = op_health.guard("rotate")
    guard_export = op_health.guard("export")
    guard_retention = op_health.guard("retention")
    guard_hold = op_health.guard("hold")
    app.state.store = store if store is not None else _open_default_store()
    app.state.flags_ignored = {}
    for env_name, field in ((REQUIRE_SIGNING_ENV, "require_signing_value_ignored"),
                            (REQUIRE_CALLER_SIGNATURE_ENV, "require_caller_signature_value_ignored")):
        app.state.flags_ignored[field] = flag_value_ignored(env_name)
        if app.state.flags_ignored[field]:
            # The value is NOT echoed (a variable pointed at a secret by mistake must not land in a log).
            _log.warning("%s is set to a value that is not a recognised on/off spelling (%d characters); it "
                         "is read as OFF. Use 1/true/yes/on to arm it or 0/false/no/off to say off.",
                         env_name, len(os.environ.get(env_name, "").strip()))
    if registry is _UNSET and store is not None:
        registry = None
    app.state.registry = registry
    # C-6: the ledger's own append (never an HTTP caller) of the operator
    # mode / registry changes it observes; None unless the env arms it.
    app.state.operator_observer, app.state.operator_observer_every = operator_observer.from_env(
        dict(os.environ),
        append=lambda event_type, payload: app.state.store.append(event_type, payload, None),
        self_health=op_health.health_fields, fetch=observe_fetch,
        # key rotation R2 (design 5.1, S11): the ledger's own parse and counters
        self_slots=operator_health.slot_witness,
        self_counters=lambda: {"retired_hash_seen": operator_auth.retired_hash_seen})
    app.state.operator_observer_stop = threading.Event()
    app.state.operator_observer_thread = None
    # Lanes (C2 perf): Starlette runs every sync route on one 40-thread pool, so
    # 40 heavy reads queued on the read gate used to starve /health and
    # appends. /health and POST /events get their own threads; /verify, GET
    # /events and /export queue as work items (no thread held) on a pool no
    # wider than the store's read gate, and serialize their JSON there too.
    read_width = getattr(app.state.store, "read_concurrency", 1) or 32
    app.state.lanes = {
        "health": ThreadPoolExecutor(4, thread_name_prefix="ledger-health"),
        "append": ThreadPoolExecutor(8, thread_name_prefix="ledger-append"),
        "read": ThreadPoolExecutor(read_width, thread_name_prefix="ledger-read"),
    }
    # B-GL-heavy-route-inflight: admission for the whole-ledger reads only (never /health or an append).
    app.state.heavy = HeavyAdmission(heavy_inflight_limit())

    def _store() -> LedgerStore:
        return app.state.store

    def _registry() -> Any:
        if app.state.registry is _UNSET:
            from field_core.clients import RegistryClient

            return RegistryClient()
        return app.state.registry

    async def _in_lane(lane: str, fn: Callable[[], Any]) -> Any:
        return await asyncio.get_running_loop().run_in_executor(app.state.lanes[lane], fn)

    async def _in_heavy_lane(fn: Callable[[], Any]) -> Any:
        """A whole-ledger read: admitted if a slot is free, else refused at once (503 + Retry-After)."""
        admission = app.state.heavy
        if not admission.try_acquire():
            retry = heavy_retry_after_s()
            raise HTTPException(
                status_code=503, headers={"Retry-After": str(retry)},
                detail=f"ledger busy: a whole-ledger request is already in flight; retry after {retry} s")
        return await asyncio.wrap_future(admission.submit(app.state.lanes["read"], fn))

    def _json(adapter: TypeAdapter, value: Any, status_code: int = 200) -> Response:
        # what FastAPI's default response path does, but in the worker thread
        return Response(content=adapter.dump_json(value, by_alias=True), status_code=status_code,
                        media_type="application/json")

    events_json = TypeAdapter(list[LedgerEvent])
    verification_json = TypeAdapter(ChainVerification)
    export_json = TypeAdapter(ExportSummary)
    event_json = TypeAdapter(LedgerEvent)

    @app.get("/health", response_model=HealthResponse)
    async def health() -> HealthResponse:
        # Never locks, never walks the chain: the cached global count and head,
        # re-counted without pydantic only if another process changed the files.
        info = await _in_lane("health", _store().health_info)
        # C-8: mode, operators-file sha256 prefix + row count, own identity,
        # counters. Reads the operators file (when one is configured) in the
        # health lane, never on the event loop.
        operator = await _in_lane("health", op_health.health_fields)
        # F2: appendable / signing / key_fingerprint / seal_algorithm /
        # require_signing (+ key_error only on "error") from the config loaded
        # at start — no key file is read here. F2b: caller_keyring /
        # caller_keys (one directory listing) / require_caller_signature.
        return HealthResponse(ok=True, build_sha=build_sha(), **info, **app.state.flags_ignored,
                              read_concurrency=_store().read_concurrency,
                              read_concurrency_invalid=_store().read_concurrency_invalid,
                              **_store().signing.health_fields(),
                              **_store().caller_policy.health_fields(), **alerts.health_fields(), **operator)

    @app.post("/events", response_model=LedgerEvent, status_code=201)
    async def append_event(req: AppendRequest, request: Request) -> Response:
        """Append one event. F2: signed when the ledger holds a key; with
        FIELD_LEDGER_REQUIRE_SIGNING=1 and no key loaded, a start-type event
        is 503 (detail names the env var) and a stop-type event
        (delegation.revoke, kill.*, lifecycle.decommissioned) is 201 with
        ``signing_failed: true`` stamped by the ledger. F2b: a body carrying
        ``caller_id`` / ``caller_ts`` / ``caller_signature`` is stored with
        them only after the claim verified against the keyring (unknown
        caller, bad signature, ``caller_ts`` outside the replay window, no
        keyring configured: 403, nothing written); with
        FIELD_LEDGER_REQUIRE_CALLER_SIGNATURE=1 a start-type body without
        them is 403 (detail names the env var) and a stop-type body without
        them — or whose claim does not verify — is 201 with the claim
        dropped and ``caller_unsigned: true`` stamped (a stop is never
        refused by a caller-key fault)."""
        # Phase G C-10 / C-15 (operator_auth.admit_ledger_event): every
        # operator.* type is refused from HTTP callers except
        # operator.unauthenticated / operator.refused, which any shared-secret
        # caller may write (reserved keys stripped, ``self_reported`` stamped
        # true unless the caller authenticates with ledger_attribute); on any
        # other type the reserved operator keys survive only for a caller whose
        # ledger_attribute event_prefixes cover it. Flags OFF: untouched. The
        # policy may read the operators file, so it runs in the append lane;
        # a refusal is counted and, under ENFORCE, ledgered (C-16).
        def admit() -> dict:
            try:
                return operator_auth.admit_ledger_event(
                    req.event_type, req.payload, request.headers)
            except operator_auth.OperatorRefused as exc:
                op_health.note_refused(exc, action="append_event", path=request.url.path,
                                       headers=request.headers,
                                       extra={"event_type_refused": req.event_type})
                raise

        try:
            payload = await _in_lane("append", admit)
        except operator_auth.OperatorRefused as exc:
            raise HTTPException(exc.status, exc.detail) from None

        def run() -> Response:
            if not req.event_type.strip():
                raise HTTPException(status_code=422, detail="event_type must not be blank")
            if req.event_type.startswith(RESERVED_EVENT_PREFIX):
                raise HTTPException(status_code=403,
                                    detail="event types under 'ledger.' are written by the ledger itself")
            event = _store().append_for_caller(
                event_type=req.event_type, payload=payload, agent_id=req.agent_id,
                claim=req.caller_claim(),
            )
            return _json(event_json, event, status_code=201)

        try:
            return await _in_lane("append", run)
        except CallerRefused as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except (LedgerBusy, SigningRequired) as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except LedgerCorrupt as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @app.get("/events", response_model=list[LedgerEvent])
    async def list_events(
        agent_id: str | None = None,
        event_type: str | None = None,
        since: str | None = Query(None, description="ISO 8601 lower bound (inclusive)"),
        until: str | None = Query(None, description="ISO 8601 upper bound (inclusive)"),
        limit: int | None = Query(None, ge=1, le=10_000),
    ) -> Response:
        def run() -> Response:
            return _json(events_json, _store().events(
                agent_id=agent_id,
                event_type=event_type,
                since=since,
                until=until,
                limit=limit,
            ))

        bounded = any(v is not None and str(v).strip() for v in (agent_id, event_type, since, until, limit))
        try:
            return await (_in_lane("read", run) if bounded else _in_heavy_lane(run))
        except InvalidTimeBound as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except LedgerBusy as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @app.get("/verify", response_model=ChainVerification)
    async def verify() -> Response:
        # a snapshot that cannot stabilise is ok=false "ledger busy: …", HTTP 200
        return await _in_heavy_lane(lambda: _json(verification_json, _store().verify()))

    @app.post("/export", response_model=ExportSummary)
    async def export(
        _op: object = Depends(guard_export),
        out_dir: str | None = Query(
            None,
            description="Server-side directory; the bundle lands in out_dir/<stamp>/ "
            "on the LEDGER HOST (default <ledger dir>/exports).",
        ),
        since: str | None = Query(None, description="ISO 8601 lower bound (inclusive)"),
        until: str | None = Query(None, description="ISO 8601 upper bound (inclusive)"),
        agent_id: str | None = None,
        event_type: str | None = None,
    ) -> Response:
        """Write an auditor export bundle. The served export is never signed
        (`signed: false`); signing is `ledger export --sign-key` only."""
        s = _store()
        if out_dir is not None and _bad_out_dir(out_dir):
            # S7-25 (rebuild of PR 873): Path()/mkdir raise ValueError (a bare 500) on these
            raise HTTPException(422, "out_dir must be a path of at most 4096 characters, "
                                "without NUL bytes or unencodable characters")
        # In every operator mode, OFF included (Backlog B10), the bundle may only land under the export root
        # (FIELD_EXPORT_ROOT, default <ledger dir>/exports): no absolute path outside it, no traversal. A relative
        # out_dir is joined to the root; no out_dir is the root itself. Before B10 an unarmed ledger wrote to any
        # path the process could write, reachable by any perimeter-secret holder.
        root = Path(os.environ.get("FIELD_EXPORT_ROOT", "").strip()
                    or (s.path.parent / "exports")).resolve()
        if out_dir:
            given = Path(out_dir)
            target = (given if given.is_absolute() else root / given).resolve()
        else:
            target = root
        if target != root and root not in target.parents:
            raise HTTPException(422, "out_dir must be inside the export root "
                                "(FIELD_EXPORT_ROOT)")

        def run() -> Response:
            return _json(export_json, s.export(
                target,
                since=since,
                until=until,
                agent_id=agent_id,
                event_type=event_type,
            ))

        try:
            return await _in_lane("read", run)
        except InvalidTimeBound as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except LedgerBusy as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except OSError as exc:
            # the errno NAME only: str(exc) carries the server's absolute path
            _log.warning("export failed: %s", type(exc).__name__)
            name = errno.errorcode.get(exc.errno or 0, type(exc).__name__)
            raise HTTPException(status_code=500, detail=f"export failed ({name})") from exc
        except ValueError as exc:  # e.g. a stored event whose ts is not ISO 8601 (S7-25, rebuild of PR 873)
            _log.warning("export failed: %s", type(exc).__name__)
            raise HTTPException(status_code=500,
                                detail="export failed: a stored event could not be read") from exc

    @app.post("/rotate", response_model=RotationResult)
    def rotate(req: RotateRequest, _op: object = Depends(guard_rotate)) -> RotationResult:
        """Close the open segment (retention by rotation). Signed with the key
        at FIELD_LEDGER_ANCHOR_KEY; unset, unreadable or unusable => 503 and
        nothing is written. The rotation event (operator, reason, signed
        anchor) is the ledger record; ship `anchor` off-box."""
        req.operator = operator_auth.bind_body_operator(req.operator)
        if not req.operator.strip() or not req.reason.strip():
            raise HTTPException(status_code=422, detail="operator and reason must not be blank")
        try:
            pem = load_anchor_key()
            return _store().rotate(private_key_pem=pem, operator=req.operator, reason=req.reason)
        except (NoAnchorKey, LedgerBusy, SigningRequired) as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except RotationRefused as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except LedgerCorrupt as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @app.get("/hold", response_model=HoldStatus)
    def hold_status() -> HoldStatus:
        try:
            hold = _store().hold_status()
        except OSError as exc:
            raise HTTPException(status_code=503, detail=f"ledger busy: hold marker unreadable ({type(exc).__name__})") from exc
        return HoldStatus(held=hold is not None, hold=hold)

    @app.post("/hold", status_code=201)
    def place_hold(req: HoldRequest, _op: object = Depends(guard_hold)) -> dict[str, Any]:
        """Place the legal hold (retention apply refuses while it exists).
        Ledgered as ``ledger.legal_hold.placed``. 409 if one is in place."""
        req.by = operator_auth.bind_body_operator(req.by)
        if not req.by.strip() or not req.reason.strip():
            raise HTTPException(status_code=422, detail="by and reason must not be blank")
        try:
            return _store().place_hold(by=req.by, reason=req.reason)
        except HoldConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (LedgerBusy, SigningRequired) as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except LedgerCorrupt as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @app.post("/hold/release")
    def release_hold(req: HoldReleaseRequest, _op: object = Depends(guard_hold)) -> dict[str, Any]:
        """Release the legal hold, ledgered as ``ledger.legal_hold.released``
        (written before the marker is removed). 409 if none is in place."""
        req.by = operator_auth.bind_body_operator(req.by)
        if not req.by.strip():
            raise HTTPException(status_code=422, detail="by must not be blank")
        try:
            return _store().release_hold(by=req.by)
        except HoldConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (LedgerBusy, SigningRequired) as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except LedgerCorrupt as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @app.post("/retention/apply", response_model=RetentionApplyResult)
    def retention_apply(req: RetentionApplyRequest,
                        _op: object = Depends(guard_retention)) -> RetentionApplyResult:
        """Archive closed segments closed more than ``days`` ago (never the open
        one). 423 under a legal hold; 422 for an archive dir inside the live
        ledger dir, outside FIELD_DATA_DIR (unless ``allow_external``) or on
        another filesystem; 503 busy; 500 if a segment does not verify (then
        nothing of it is archived)."""
        req.operator = operator_auth.bind_body_operator(req.operator)
        if not req.operator.strip():
            raise HTTPException(status_code=422, detail="operator must not be blank")
        try:
            result = _store().archive_closed_segments(
                older_than_days=req.days,
                archive_dir=Path(req.archive_dir) if req.archive_dir else default_archive_dir(),
                operator=req.operator,
                allow_external=req.allow_external,
                data_dir=data_root(),
            )
        except LegalHoldActive as exc:
            raise HTTPException(status_code=423, detail=str(exc)) from exc
        except ArchiveRefused as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except (LedgerBusy, SigningRequired) as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except LedgerCorrupt as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        except OSError as exc:                  # S5-10: the OS text carries the server path
            raise HTTPException(status_code=500, detail=f"retention apply failed ({type(exc).__name__})") from exc
        closeouts: list[int] = []
        try:    # the archive stands without them; a purge writes any that are missing, or refuses
            closeouts = _store().write_closeouts(load_anchor_key())
        except NoAnchorKey:
            pass
        except (LedgerBusy, LedgerCorrupt, OSError) as exc:
            _log.warning("segment close-out records were not written (%s)", type(exc).__name__)
        return RetentionApplyResult(**result, closeouts_written=closeouts)

    @app.post("/retention/purge", response_model=RetentionPurgeResult)
    def retention_purge(req: RetentionPurgeRequest,
                        _op: object = Depends(guard_retention)) -> RetentionPurgeResult:
        """DELETE the archive files of segments closed more than ``days`` ago. Shared sandbox only: 403 unless
        FIELD_LEDGER_PURGE_ESTATE and the platform's app name both say so and operator auth is enforced. Signed
        close-out records stay, so anchors still verify. 423 under a legal hold; 422 when a segment cannot be proven
        safe to delete; 503 busy or no anchor key; 500 if the ledger does not verify."""
        refused = purge_refusal(os.environ, operator_auth.mode())
        if refused is not None:
            raise HTTPException(status_code=403, detail=refused)
        req.operator = operator_auth.bind_body_operator(req.operator)
        if not req.operator.strip():
            raise HTTPException(status_code=422, detail="operator must not be blank")
        try:
            result = _store().purge_archived_segments(
                older_than_days=req.days, operator=req.operator, private_key_pem=load_anchor_key(),
                old_public_keys=old_anchor_public_keys())
        except (LegalHoldActive, ArchiveRefused, NoAnchorKey, LedgerBusy, SigningRequired, LedgerCorrupt, OSError) as exc:
            # fixed texts only, in the reply (no path, file or stored text); the log gets the class name
            _log.warning("retention purge stopped (%s)", type(exc).__name__)
            status, text = next((s, t) for kinds, s, t in _PURGE_REPLIES if isinstance(exc, kinds))
            raise HTTPException(status_code=status, detail=text) from exc
        return RetentionPurgeResult(**result)

    @app.get("/retention/check", response_model=RetentionCheck)
    def retention_check_route() -> RetentionCheck:
        """Estate policy FIELD_LEDGER_RETENTION_DAYS vs every registered
        manifest's ledger.retention_days. Always 200; ``ok`` is true only for
        status ``ok``."""
        return retention_check(_store(), _registry())

    warn_open("sealed-ledger", operator_layer=True, extra=(
        ([REQUIRE_SIGNING_ENV] if not require_signing_from_env() else [])
        + ([REQUIRE_CALLER_SIGNATURE_ENV] if not require_caller_signature_from_env() else [])))
    return app
