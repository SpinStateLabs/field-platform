"""Proof that the caller of a check holds the key a delegation token was bound to: build and judge.

A proof is an Ed25519 signature the key holder makes over one check. It travels as one header value
(``HEADER``): base64url without padding of compact JSON with exactly the keys ``v, pub, ts, nonce, sig``. The signed
bytes are the canonical JSON (``field_core.signing``) of exactly ``PROOF_SIGNED_KEYS``. The token id is in neither the
proof nor the signed bytes, only ``token_ref``, its SHA-256. ``ts`` is whole seconds since the epoch.

An intermediary that forwards a call on the holder's behalf adds its own countersignature in the same header form,
over exactly ``COUNTER_SIGNED_KEYS``: it names the intermediary's action and the nonce of the holder's proof.

This module keeps no state and decides nothing: it names what it was shown. Whether a nonce was seen before is the
caller's to know. Judging never raises. It has no caller yet.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import secrets
import time
from collections.abc import Collection
from dataclasses import dataclass
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from field_core.signing import canonical_manifest_bytes

VERSION = 1
HEADER = "x-field-proof"
#: a longer value is not looked at
MAX_HEADER_CHARS = 600
#: how old a proof may be, and how far ahead of the judge's clock, in seconds (both included)
PAST_S = 300
AHEAD_S = 60

CHECK_AUDIENCE = "sentinel.check"
COUNTER_AUDIENCE = "sentinel.check.intermediary"
PROOF_SIGNED_KEYS = ("v", "aud", "agent_id", "token_ref", "action", "irreversible", "ts", "nonce")
COUNTER_SIGNED_KEYS = ("aud", "agent_id", "token_ref", "action", "parent_nonce", "ts", "nonce")
HEADER_KEYS = frozenset({"v", "pub", "ts", "nonce", "sig"})
#: the holder value that binds nothing
NO_HOLDER = "none"

UNBOUND = "unbound"
ABSENT = "absent"
MALFORMED = "malformed"
WRONG_KEY = "wrong_key"
BAD_SIGNATURE = "bad_signature"
STALE = "stale"
VALID = "valid"

_B64URL = re.compile(r"[A-Za-z0-9_-]+")
_NONCE = re.compile(r"[A-Za-z0-9_-]{16,64}")
_KEY_BYTES = 32
_SIGNATURE_BYTES = 64

#: Public keys that must never hold anything: the encodings of the curve's eight small-order points, with the spellings
#: that are not reduced. A signature under such a key proves no possession of a secret. Each y value, with either sign bit.
_P = 2**255 - 19
_WEAK_Y = (
    0, 1, _P - 1, _P, _P + 1,
    int.from_bytes(bytes.fromhex("26e8958fc2b227b045c3f489f2ef98f0d5dfac05d3c63339b13802886d53fc05"), "little"),
    int.from_bytes(bytes.fromhex("c7176a703d4dd84fba3c0b760d10670f2a2053fa2c39ccc64ec7fd7792ac037a"), "little"),
)
WEAK_KEYS = frozenset((y | (sign << 255)).to_bytes(_KEY_BYTES, "little") for y in _WEAK_Y for sign in (0, 1))


@dataclass(frozen=True)
class Proof:
    """A header value that has the right form. Its signature is not yet judged."""

    public_key: bytes
    ts: int
    nonce: str
    signature: bytes

    @property
    def thumbprint(self) -> str:
        return thumbprint(self.public_key)


def _encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode(text: Any) -> bytes | None:
    """The bytes of an unpadded base64url string, or None. One byte string has one spelling."""
    if not isinstance(text, str) or not _B64URL.fullmatch(text):
        return None
    try:
        raw = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except ValueError:
        return None
    return raw if _encode(raw) == text else None


def thumbprint(public_key: bytes) -> str:
    """What a token is bound to: the SHA-256 of the raw 32-byte Ed25519 public key, base64url (43 characters)."""
    if len(public_key) != _KEY_BYTES:
        raise ValueError("an Ed25519 public key is 32 bytes")
    return _encode(hashlib.sha256(public_key).digest())


#: the same keys as holder values: a token must not be bound to one
WEAK_THUMBPRINTS = frozenset(thumbprint(key) for key in WEAK_KEYS)


def token_ref(token_id: str) -> str:
    """The name of a token inside signed bytes: the SHA-256 of its id, base64url."""
    return _encode(hashlib.sha256(token_id.encode("utf-8")).digest())


def new_nonce() -> str:
    return secrets.token_urlsafe(16)


def proof_signed_bytes(*, agent_id: str, token_id: str, action: str, irreversible: bool, ts: int, nonce: str) -> bytes:
    if not isinstance(irreversible, bool):
        raise ValueError("irreversible is true or false")
    return canonical_manifest_bytes({
        "v": VERSION, "aud": CHECK_AUDIENCE, "agent_id": agent_id, "token_ref": token_ref(token_id),
        "action": action, "irreversible": irreversible, "ts": ts, "nonce": nonce,
    })


def counter_signed_bytes(*, agent_id: str, token_id: str, action: str, parent_nonce: str, ts: int, nonce: str) -> bytes:
    return canonical_manifest_bytes({
        "aud": COUNTER_AUDIENCE, "agent_id": agent_id, "token_ref": token_ref(token_id), "action": action,
        "parent_nonce": parent_nonce, "ts": ts, "nonce": nonce,
    })


def _header(private_key: Ed25519PrivateKey, signed: bytes, ts: int, nonce: str) -> str:
    fields = {"v": VERSION, "pub": _encode(private_key.public_key().public_bytes_raw()), "ts": ts, "nonce": nonce,
              "sig": _encode(private_key.sign(signed))}
    value = _encode(json.dumps(fields, separators=(",", ":")).encode("ascii"))
    if parse(value) is None:
        raise ValueError("these values do not make a proof of the accepted form")
    return value


def build(private_key: Ed25519PrivateKey, *, agent_id: str, token_id: str, action: str, irreversible: bool = False,
          ts: int | None = None, nonce: str | None = None) -> str:
    """The header value for one check, signed with the holder's key."""
    ts = int(time.time()) if ts is None else ts
    nonce = new_nonce() if nonce is None else nonce
    signed = proof_signed_bytes(agent_id=agent_id, token_id=token_id, action=action, irreversible=irreversible,
                                ts=ts, nonce=nonce)
    return _header(private_key, signed, ts, nonce)


def countersign(private_key: Ed25519PrivateKey, *, agent_id: str, token_id: str, action: str, parent_nonce: str,
                ts: int | None = None, nonce: str | None = None) -> str:
    """An intermediary's header value for one further check made out of the holder's call ``parent_nonce``."""
    ts = int(time.time()) if ts is None else ts
    nonce = new_nonce() if nonce is None else nonce
    signed = counter_signed_bytes(agent_id=agent_id, token_id=token_id, action=action, parent_nonce=parent_nonce,
                                  ts=ts, nonce=nonce)
    return _header(private_key, signed, ts, nonce)


def _no_repeats(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    found = dict(pairs)
    if len(found) != len(pairs):
        raise ValueError("a key twice")
    return found


def parse(value: Any) -> Proof | None:
    """The proof in a header value, or None when the value is not of the accepted form. Length and characters are
    checked before anything is decoded."""
    if not isinstance(value, str) or len(value) > MAX_HEADER_CHARS:
        return None
    raw = _decode(value)
    if raw is None:
        return None
    try:
        text = raw.decode("ascii")
        fields = json.loads(text, object_pairs_hook=_no_repeats)
        if not isinstance(fields, dict) or set(fields) != HEADER_KEYS:
            return None
        if json.dumps(fields, separators=(",", ":")) != text:      # compact, and one spelling of every value
            return None
    except (ValueError, RecursionError):
        return None
    version, ts, nonce = fields["v"], fields["ts"], fields["nonce"]
    if type(version) is not int or version != VERSION or type(ts) is not int or not 0 <= ts < 2**53:
        return None
    if not isinstance(nonce, str) or not _NONCE.fullmatch(nonce):
        return None
    public_key, signature = _decode(fields["pub"]), _decode(fields["sig"])
    if public_key is None or len(public_key) != _KEY_BYTES or signature is None or len(signature) != _SIGNATURE_BYTES:
        return None
    return Proof(public_key=public_key, ts=ts, nonce=nonce, signature=signature)


def _in_window(ts: int, now: float) -> bool:
    return -AHEAD_S <= now - ts <= PAST_S


def _signed_by(proof: Proof, signed: bytes) -> bool:
    if proof.public_key in WEAK_KEYS:
        return False
    try:
        Ed25519PublicKey.from_public_bytes(proof.public_key).verify(proof.signature, signed)
        return True
    except Exception:  # noqa: BLE001 - InvalidSignature, and whatever else a key or signature can raise
        return False


def judge(value: str | None, *, holder: str | None, agent_id: str, token_id: str, action: str, irreversible: bool,
          now: float | None = None) -> tuple[str, Proof | None]:
    """What a check presented, for a token bound to ``holder``: one of ``UNBOUND``, ``ABSENT``, ``MALFORMED``,
    ``WRONG_KEY``, ``BAD_SIGNATURE``, ``STALE`` or ``VALID``, and the proof when the value had the form of one.

    The order is fixed: another key is ``WRONG_KEY`` whatever its signature; the holder's key with a signature that
    does not cover exactly these values is ``BAD_SIGNATURE``; only a good signature can be ``STALE``."""
    if holder is None or holder == NO_HOLDER:
        return UNBOUND, None
    if value is None or value == "":
        return ABSENT, None
    proof = parse(value)
    if proof is None:
        return MALFORMED, None
    if proof.thumbprint != holder:
        return WRONG_KEY, proof
    try:
        signed = proof_signed_bytes(agent_id=agent_id, token_id=token_id, action=action, irreversible=irreversible,
                                    ts=proof.ts, nonce=proof.nonce)
    except Exception:  # noqa: BLE001 - values no signature could cover (text that is not UTF-8, a wrong type)
        return BAD_SIGNATURE, proof
    if not _signed_by(proof, signed):
        return BAD_SIGNATURE, proof
    if not _in_window(proof.ts, time.time() if now is None else now):
        return STALE, proof
    return VALID, proof


def judge_countersignature(value: str | None, *, intermediaries: Collection[str], agent_id: str, token_id: str,
                           action: str, parent_nonce: str, now: float | None = None) -> Proof | None:
    """The countersignature, when it is of the form, made by a key whose thumbprint is in ``intermediaries``, covers
    exactly these values and is inside the window; otherwise None. It says nothing about the holder's own proof."""
    if isinstance(intermediaries, str):                       # one thumbprint is not a list of them
        return None
    try:
        listed = set(intermediaries)
    except TypeError:                                         # None, a number, an entry that cannot be in a set
        return None
    proof = parse(value)
    if proof is None or proof.thumbprint not in listed:
        return None
    try:
        signed = counter_signed_bytes(agent_id=agent_id, token_id=token_id, action=action, parent_nonce=parent_nonce,
                                      ts=proof.ts, nonce=proof.nonce)
    except Exception:  # noqa: BLE001
        return None
    if not _signed_by(proof, signed) or not _in_window(proof.ts, time.time() if now is None else now):
        return None
    return proof
