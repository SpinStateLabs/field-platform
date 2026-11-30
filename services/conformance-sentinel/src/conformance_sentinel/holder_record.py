"""Record, for each check, whether the caller showed the key its delegation token is bound to.

This records and never decides: the outcome goes on the verdict's ledger row only, never into the verdict the caller
gets, and no decision, clause or reason reads it. It makes no call: it works from the check request and the
introspection answer the sentinel already has. There is no setting that enforces anything.

Request context read here (all optional):

* ``field_proof``: the holder's proof (``field_core.holder_proof``) for this check;
* a further check made out of an earlier signed call (a tool the model chose) sends the holder's proof of that call
  as ``field_proof`` with ``field_proof_parent_action`` (the earlier call's action) and
  ``field_proof_countersignature`` (an intermediary's signature naming this check's action and the proof's nonce).

Nonces are remembered in this process only, so a replay is named ``replayed`` only while the memory can know: when it
is younger than the longest time a proof stays acceptable, or had to drop a nonce for lack of room, an unseen nonce
reads ``replay_unknown``.
"""

from __future__ import annotations

import hashlib
import heapq
import os
import re
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from field_core import holder_proof as hp

ENV_MODE = "FIELD_SENTINEL_PROOF"
ENV_INTERMEDIARIES = "FIELD_PROOF_INTERMEDIARIES"

REPLAYED = "replayed"
REPLAY_UNKNOWN = "replay_unknown"
DERIVED_VALID = "derived_valid"
DERIVED_UNPROVEN = "derived_unproven"
NOT_EVALUATED = "not_evaluated"
ERROR = "error"
OUTCOMES = (hp.UNBOUND, hp.VALID, hp.ABSENT, hp.WRONG_KEY, hp.BAD_SIGNATURE, hp.STALE, hp.MALFORMED, REPLAYED,
            REPLAY_UNKNOWN, DERIVED_VALID, DERIVED_UNPROVEN, NOT_EVALUATED, ERROR)

#: the key of the outcome on a verdict's ledger row
ROW_KEY = "field_proof"
PROOF_KEY = "field_proof"
PARENT_ACTION_KEY = "field_proof_parent_action"
COUNTERSIGNATURE_KEY = "field_proof_countersignature"

#: the longest a proof stays acceptable after it is first seen
RETAIN_S = hp.PAST_S + hp.AHEAD_S
#: nonces held at once; only a proof whose signature verified takes a place
NONCE_CAPACITY = 50_000

_THUMBPRINT = re.compile(r"[A-Za-z0-9_-]{42}[AEIMQUYcgkosw048]")


class InvalidProofSetting(ValueError):
    """``FIELD_SENTINEL_PROOF`` or ``FIELD_PROOF_INTERMEDIARIES`` holds a value that is not accepted."""


@dataclass(frozen=True)
class _Seen:
    """What a nonce was shown with."""

    agent_id: str
    token_ref: str
    action_digest: str
    irreversible: bool


def _digest(action: str) -> str:
    return hashlib.sha256(action.encode("utf-8")).hexdigest()


class NonceMemory:
    """Bounded memory of the nonces of verified proofs, each kept while its proof could still be accepted."""

    def __init__(self, capacity: int, started: float) -> None:
        self._capacity = capacity
        self._started = started
        self._incomplete_until = float("-inf")
        self._entries: dict[tuple[str, str, str], _Seen | None] = {}
        self._expiry: list[tuple[float, tuple[str, str, str]]] = []
        self._lock = threading.Lock()

    def _complete(self, now: float) -> bool:
        """True when a nonce that is not here cannot have been accepted before and still be acceptable."""
        return now - self._started >= RETAIN_S and now > self._incomplete_until

    def get(self, key: tuple[str, str, str], now: float) -> tuple[_Seen | None, bool]:
        """(what the nonce was shown with, or None; whether a None can be trusted)."""
        with self._lock:
            return self._entries.get(key), self._complete(now)

    def add(self, key: tuple[str, str, str], seen: _Seen | None, expires: float, now: float) -> tuple[bool, bool]:
        """Look and remember in one step: (was it here already; whether "not here" can be trusted)."""
        with self._lock:
            while self._expiry and self._expiry[0][0] < now:
                del self._entries[heapq.heappop(self._expiry)[1]]
            if key in self._entries:
                return True, True
            complete = self._complete(now)
            if len(self._entries) >= self._capacity:
                # not remembered: until this proof lapses, a nonce that is not here may be this one coming back
                self._incomplete_until = max(self._incomplete_until, expires)
                return False, False
            self._entries[key] = seen
            heapq.heappush(self._expiry, (expires, key))
            return False, complete


class ProofRecorder:
    def __init__(self, intermediaries: frozenset[str] = frozenset(), *, clock: Callable[[], float] = time.time,
                 capacity: int = NONCE_CAPACITY) -> None:
        self.intermediaries = frozenset(intermediaries)
        self._clock = clock
        self._memory = NonceMemory(capacity, clock())

    def evaluate(self, *, holder: Any, agent_id: str, token_id: str, action: str, irreversible: bool,
                 context: Mapping[str, Any]) -> str:
        """One of ``OUTCOMES``. Never raises; says nothing about what it was shown beyond that word."""
        try:
            if holder is None or holder == hp.NO_HOLDER:
                return hp.UNBOUND
            if not isinstance(holder, str):
                return ERROR
            judge = (self._derived if PARENT_ACTION_KEY in context or COUNTERSIGNATURE_KEY in context
                     else self._direct)
            return judge(holder, agent_id, token_id, action, irreversible, context, self._clock())
        except Exception:  # noqa: BLE001 - recording must never reach the decision
            return ERROR

    def _direct(self, holder: str, agent_id: str, token_id: str, action: str, irreversible: bool,
                context: Mapping[str, Any], now: float) -> str:
        outcome, proof = hp.judge(context.get(PROOF_KEY), holder=holder, agent_id=agent_id, token_id=token_id,
                                  action=action, irreversible=irreversible, now=now)
        if outcome != hp.VALID:
            return outcome
        seen = _Seen(agent_id, hp.token_ref(token_id), _digest(action), irreversible)
        replayed, complete = self._memory.add(("holder", holder, proof.nonce), seen, proof.ts + hp.PAST_S, now)
        if replayed:
            return REPLAYED
        return hp.VALID if complete else REPLAY_UNKNOWN

    def _derived(self, holder: str, agent_id: str, token_id: str, action: str, irreversible: bool,
                 context: Mapping[str, Any], now: float) -> str:
        """``derived_valid`` only if the holder's proof verifies for the parent action, that nonce came with a direct
        check of this agent and token, a listed intermediary signed this action over it, and that signature is new.
        ``irreversible`` here is this check's, which the countersignature does not cover."""
        value = context.get(PROOF_KEY)
        parent_action = context.get(PARENT_ACTION_KEY)
        proof = hp.parse(value)
        if proof is None or proof.thumbprint != holder or not isinstance(parent_action, str):
            return DERIVED_UNPROVEN
        counter = hp.judge_countersignature(
            context.get(COUNTERSIGNATURE_KEY), intermediaries=self.intermediaries, agent_id=agent_id,
            token_id=token_id, action=action, parent_nonce=proof.nonce, now=now)
        if counter is None:
            return DERIVED_UNPROVEN
        seen, complete = self._memory.get(("holder", holder, proof.nonce), now)
        # the parent's irreversible mark is in its signature: the remembered one, or either when nothing is remembered
        marks = (False, True) if seen is None else (seen.irreversible,)
        if not any(hp.judge(value, holder=holder, agent_id=agent_id, token_id=token_id, action=parent_action,
                            irreversible=mark, now=now)[0] == hp.VALID for mark in marks):
            return DERIVED_UNPROVEN
        if seen is None:
            return DERIVED_UNPROVEN if complete else REPLAY_UNKNOWN
        if seen != _Seen(agent_id, hp.token_ref(token_id), _digest(parent_action), seen.irreversible):
            return DERIVED_UNPROVEN
        used, complete = self._memory.add(("intermediary", counter.thumbprint, counter.nonce), None,
                                          counter.ts + hp.PAST_S, now)
        if used:
            return DERIVED_UNPROVEN
        return DERIVED_VALID if complete else REPLAY_UNKNOWN


def resolve_proof_recorder() -> ProofRecorder | None:
    """None when ``FIELD_SENTINEL_PROOF`` is unset, blank or ``off``; a recorder when it is ``log``. Any other value,
    and in log mode any entry of ``FIELD_PROOF_INTERMEDIARIES`` that is not a thumbprint, refuses to start. A value is
    never echoed."""
    mode = os.environ.get(ENV_MODE, "").strip().lower()
    if mode in ("", "off"):
        return None
    if mode != "log":
        raise InvalidProofSetting(
            f"{ENV_MODE} is set to an unrecognised value ({len(mode)} characters); use off or log (or leave it unset)")
    entries = os.environ.get(ENV_INTERMEDIARIES, "").replace(",", " ").split()
    if not all(_THUMBPRINT.fullmatch(entry) for entry in entries):
        raise InvalidProofSetting(
            f"{ENV_INTERMEDIARIES} holds an entry that is not a key thumbprint (43 base64url characters)")
    return ProofRecorder(frozenset(entries))
