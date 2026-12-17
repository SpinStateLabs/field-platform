"""Builds ``ledger-vectors.json`` and ``signature-vectors.json`` (C-W7-13, ADR-0180 P3-P5, ADR-0179 S4/S5/S9).

    python packages/field-core/contract/make_vectors.py            # rewrite both files
    python packages/field-core/contract/make_vectors.py --check    # exit 1 when a file differs from what this builds

Every key is TEST-ONLY (ADR-0180 P4a): a private key is derived in memory from ``sha256(label)`` and is never written;
only the public half (PEM) and its fingerprint go into a file. Ed25519 is deterministic, so a rebuild is byte-equal.
No file holds an estate, app or host name, a path, a token id or a real key. A format change bumps ``VERSION`` here and
ships in three releases (ADR-0179 S9): old and new files are both published, consumers move, the old one is dropped.
"""

from __future__ import annotations

import base64
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from field_core.ledger import (
    GENESIS_HASH,
    LedgerEvent,
    _canonical_bytes,
    compute_event_hash,
    event_signing_bytes,
    flag_signing_failed,
    make_event,
    verify_chain,
)
from field_core.signing import (
    canonical_manifest_bytes,
    caller_signing_bytes,
    key_fingerprint,
    sign_caller,
    sign_event,
    sign_manifest,
    verify_caller_signature,
    verify_event_signature,
    verify_manifest,
)

VERSION = 1
HERE = Path(__file__).resolve().parent
LEDGER_FILE = HERE / "ledger-vectors.json"
SIGNATURE_FILE = HERE / "signature-vectors.json"

NOTE = (
    "TEST-ONLY. Every key here was derived for these vectors from sha256 of the label; it is not a production, estate "
    "or operator key and protects nothing. Only public keys are published. Rebuild with make_vectors.py; a format "
    "change bumps version (ADR-0180 P5, ADR-0179 S9)."
)

# ------------------------------------------------------------------------------------------------ test-only keys


def _private(label: str) -> Ed25519PrivateKey:
    return Ed25519PrivateKey.from_private_bytes(hashlib.sha256(label.encode("ascii")).digest())


def _private_pem(key: Ed25519PrivateKey) -> str:
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode("ascii")


def _public_pem(key: Any) -> str:
    return key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    ).decode("ascii")


LABELS = {
    "ledger": "field-core-vectors/v1/ledger-key/test-only",
    "caller": "field-core-vectors/v1/caller-key/test-only",
    "other": "field-core-vectors/v1/other-key/test-only",
    "auditor": "field-core-vectors/v1/auditor-key/test-only",
}
PRIV = {name: _private(label) for name, label in LABELS.items()}
PRIV_PEM = {name: _private_pem(key) for name, key in PRIV.items()}
PUB_PEM = {name: _public_pem(key) for name, key in PRIV.items()}

# Not Ed25519: both must be refused wherever an Ed25519 public key is required.
_ec = ec.derive_private_key(
    int.from_bytes(hashlib.sha256(b"field-core-vectors/v1/ec-key/test-only").digest(), "big") % (2**255) + 1,
    ec.SECP256R1(),
)
_x25519 = X25519PrivateKey.from_private_bytes(hashlib.sha256(b"field-core-vectors/v1/x25519-key/test-only").digest())
NOT_ED25519 = {"ec_p256": _public_pem(_ec), "x25519": _public_pem(_x25519)}


def _keys_block() -> dict[str, Any]:
    out: dict[str, Any] = {}
    for name in PRIV:
        out[name] = {
            "label": LABELS[name],
            "derivation": "Ed25519 private key = sha256(label as ASCII), used as the 32-byte seed; never published",
            "public_pem": PUB_PEM[name],
            "fingerprint": key_fingerprint(PUB_PEM[name]),
        }
    out["not_ed25519"] = NOT_ED25519
    return out


# ------------------------------------------------------------------------------------------------ events


def _dump(event: LedgerEvent) -> dict[str, Any]:
    """The event as it is written to a ledger line (optional keys that are None are omitted)."""
    return json.loads(event.model_dump_json())


def _sealed(record: dict[str, Any]) -> LedgerEvent:
    return LedgerEvent(**record, hash=compute_event_hash(record))


def _chain() -> list[LedgerEvent]:
    e0 = make_event(
        "vector.start",
        {"n": 1, "list": [1, 2, {"z": None, "a": True}], "text": "naïve ✓", "float": 1.5},
        prev_hash=GENESIS_HASH, agent_id="agent-one", ts="2026-01-01T00:00:00+00:00", event_id="vec-0",
    )
    e1 = make_event("vector.empty", {}, prev_hash=e0.hash, agent_id=None, ts="2026-01-01T00:00:01+00:00", event_id="vec-1")
    e2 = make_event(
        "vector.last", {"k": "v", "b": 2, "a": 1}, prev_hash=e1.hash, agent_id="agent-two",
        ts="2026-01-01T00:00:02+00:00", event_id="vec-2",
    )
    return [e0, e1, e2]


def _canonical_text(record: dict[str, Any]) -> str:
    """The string whose UTF-8 bytes the hash covers: the record minus hash and signature and minus null optionals."""
    rec = dict(record)
    rec.pop("hash", None)
    rec.pop("signature", None)
    for key in ("signing_failed", "caller_id", "caller_ts", "caller_signature", "caller_unsigned"):
        if rec.get(key) is None:
            rec.pop(key, None)
    return _canonical_bytes(rec).decode("utf-8")


def _expect_chain(events: list[dict[str, Any]], genesis: str = GENESIS_HASH) -> dict[str, Any]:
    result = verify_chain([LedgerEvent(**e) for e in events], genesis=genesis)
    out: dict[str, Any] = {"ok": result.ok, "length": result.length, "first_break_index": result.first_break_index}
    if result.reason is not None:
        out["reason_starts_with"] = result.reason.split(":", 1)[0].split(" at index")[0] + " at index"
    return out


def build_ledger_vectors() -> dict[str, Any]:
    e0, e1, e2 = _chain()
    d0, d1, d2 = _dump(e0), _dump(e1), _dump(e2)
    zero = GENESIS_HASH

    chains: list[dict[str, Any]] = []

    def chain(cid: str, why: str, events: list[dict[str, Any]], genesis: str | None = None) -> None:
        gen = genesis or zero
        chains.append({
            "id": cid, "description": why, "genesis": gen, "events": events, "expect": _expect_chain(events, gen),
        })

    chain("chain-ok-three", "three events from the 64-zero genesis; one has agent_id null, one an empty payload", [d0, d1, d2])
    chain("chain-ok-empty", "no events is a valid chain of length 0", [])
    chain("chain-ok-one", "one event from genesis", [d0])
    chain("chain-first-not-genesis", "the first event given does not link to genesis", [d1, d2])
    chain("chain-continuation-ok", "a segment that continues a known head verifies when that head is the genesis", [d1, d2], genesis=e0.hash)
    chain("chain-continuation-wrong-head", "the same segment fails against a different head", [d1, d2], genesis=e2.hash)
    t1 = dict(d1, payload={"edited": True})
    chain("chain-tampered-payload", "payload changed, stored hash kept: hash mismatch at that index", [d0, t1, d2])
    forged1 = _dump(_sealed({**{k: v for k, v in d1.items() if k != "hash"}, "payload": {"edited": True}}))
    chain("chain-rehashed-tamper", "payload changed and its hash recomputed: the NEXT link breaks (why anchors exist)", [d0, forged1, d2])
    bad_link = _dump(_sealed({**{k: v for k, v in d2.items() if k != "hash"}, "prev_hash": "f" * 64}))
    chain("chain-broken-link", "last event is sealed correctly but links to something else: link break", [d0, d1, bad_link])
    chain("chain-event-deleted", "the middle event removed", [d0, d2])
    chain("chain-events-reordered", "second and third swapped", [d0, d2, d1])
    chain("chain-hash-altered", "the stored hash text changed", [d0, dict(d1, hash="a" * 64), d2])

    surrogate = {**{k: v for k, v in d0.items() if k != "hash"}, "payload": {"s": "\ud800"}}
    chain("chain-unencodable-text", "payload text that UTF-8 cannot encode (a lone surrogate): a break, reported without the value",
          [dict(surrogate, hash="b" * 64)])

    sf = flag_signing_failed(make_event("vector.stop", {"why": "no key"}, prev_hash=GENESIS_HASH, agent_id="agent-one",
                                        ts="2026-01-02T00:00:00+00:00", event_id="vec-sf"))
    dsf = _dump(sf)
    chain("chain-signing-failed-inside-hash", "signing_failed true is inside the hash and the chain is ok", [dsf])
    chain("chain-signing-failed-stripped", "signing_failed removed, hash kept: hash mismatch",
          [{k: v for k, v in dsf.items() if k != "signing_failed"}])

    rec_caller = {
        "event_id": "vec-caller", "ts": "2026-01-03T00:00:00+00:00", "event_type": "vector.caller", "agent_id": "agent-one",
        "payload": {"v": 1}, "prev_hash": zero, "caller_id": "caller-one", "caller_ts": "2026-01-03T00:00:00+00:00",
        "caller_signature": "AAAA",
    }
    ec_ev = _dump(_sealed(rec_caller))
    chain("chain-caller-fields-inside-hash", "caller_id, caller_ts and caller_signature are inside the hash; ok", [ec_ev])
    chain("chain-caller-ts-edited", "caller_ts changed, hash kept: hash mismatch", [dict(ec_ev, caller_ts="2026-01-03T00:00:01+00:00")])
    chain("chain-caller-fields-stripped", "caller fields removed, hash kept: hash mismatch",
          [{k: v for k, v in ec_ev.items() if not k.startswith("caller_")}])

    # events the ledger writes for a rotation and a legal hold: operator fields (when operator auth is on) are payload
    # keys, so they are inside the hash; with operator auth off the payload has none
    hold_rec = {"placed_at": "2026-01-04T00:00:00+00:00", "placed_by": "agent-one", "reason": "vector hold"}
    op_fields = {"operator_id_authenticated": "operator-one", "operator_claimed": "operator-one",
                 "operator_key_fp": "f" * 64}
    hold_plain = _dump(make_event("ledger.legal_hold.placed", dict(hold_rec), prev_hash=GENESIS_HASH, agent_id=None,
                                  ts="2026-01-04T00:00:00+00:00", event_id="vec-hold"))
    hold_op = _dump(make_event("ledger.legal_hold.placed", {**hold_rec, **op_fields}, prev_hash=GENESIS_HASH, agent_id=None,
                               ts="2026-01-04T00:00:00+00:00", event_id="vec-hold-op"))
    rot_body = {"segment_closed": 1, "file": "events-1.jsonl", "start_index": 0, "end_index": 2, "head_hash": e2.hash,
                "genesis_prev_hash": GENESIS_HASH, "operator": "operator-one", "reason": "vector rotation"}
    rot_plain = _dump(make_event("ledger.segment.rotated", dict(rot_body), prev_hash=e2.hash, agent_id=None,
                                 ts="2026-01-04T00:00:01+00:00", event_id="vec-rot"))
    rot_op = _dump(make_event("ledger.segment.rotated", {**rot_body, **op_fields}, prev_hash=e2.hash, agent_id=None,
                              ts="2026-01-04T00:00:01+00:00", event_id="vec-rot-op"))
    chain("chain-hold-event-without-operator-fields", "a legal-hold event written with operator auth off: no operator keys; ok", [hold_plain])
    chain("chain-hold-event-with-operator-fields", "a legal-hold event carrying the operator keys inside its payload; ok", [hold_op])
    chain("chain-hold-operator-fields-stripped", "the operator keys removed from the payload, hash kept: hash mismatch (they are inside the hash)",
          [dict(hold_op, payload=hold_rec)])
    chain("chain-rotation-event-without-operator-fields", "a rotation event written with operator auth off; ok", [d0, d1, d2, rot_plain])
    chain("chain-rotation-event-with-operator-fields", "a rotation event carrying the operator keys; ok", [d0, d1, d2, rot_op])
    chain("chain-rotation-operator-fields-added", "operator keys added to a sealed rotation event, hash kept: hash mismatch",
          [d0, d1, d2, dict(rot_plain, payload={**rot_body, **op_fields})])

    explicit_null = dict(d0, signature=None, signing_failed=None, caller_id=None, caller_ts=None, caller_signature=None,
                         caller_unsigned=None)
    chain("chain-optional-null-equals-omitted", "an optional key spelled null hashes like the omission: ok", [explicit_null, d1, d2])

    signed = _dump(sign_event(e0, PRIV_PEM["ledger"]))
    chain("chain-signature-outside-hash", "a per-event signature is outside the hash: the chain is ok with it", [signed, d1, d2])
    chain("chain-signature-not-checked", "verify_chain never checks a signature: a garbage one leaves the chain ok",
          [dict(d0, signature="not-a-signature"), d1, d2])

    parse_rejects = [
        {"id": "parse-unknown-key", "event": dict(d0, surprise=1), "why": "the model forbids an unknown key"},
        {"id": "parse-missing-prev-hash", "event": {k: v for k, v in d0.items() if k != "prev_hash"}, "why": "prev_hash is required"},
        {"id": "parse-missing-hash", "event": {k: v for k, v in d0.items() if k != "hash"}, "why": "hash is required"},
        {"id": "parse-payload-not-object", "event": dict(d0, payload=[1, 2]), "why": "payload must be an object"},
        {"id": "parse-hash-not-text", "event": dict(d0, hash=7), "why": "hash must be text"},
    ]

    hash_cases = []
    for cid, why, rec in [
        ("hash-event-0", "keys sorted, compact, non-ASCII kept as UTF-8", d0),
        ("hash-event-empty-payload", "agent_id null stays in the record as null", d1),
        ("hash-signing-failed", "signing_failed true is part of the hashed record", dsf),
        ("hash-caller-fields", "caller fields are part of the hashed record", ec_ev),
        ("hash-signature-excluded", "the signature is never in the hash", signed),
        ("hash-optional-null", "an optional key given as null is dropped before hashing", explicit_null),
    ]:
        text = _canonical_text(rec)
        assert hashlib.sha256(text.encode("utf-8")).hexdigest() == compute_event_hash(rec)
        hash_cases.append({"id": cid, "description": why, "event": rec, "canonical_text": text, "sha256": compute_event_hash(rec)})

    signing_bytes = []
    for cid, why, ev in [("signing-bytes-unsigned", "hash included, signature excluded", d0),
                         ("signing-bytes-signed", "a signature on the input is dropped", signed),
                         ("signing-bytes-signing-failed", "signing_failed is kept", dsf)]:
        signing_bytes.append({"id": cid, "description": why, "event": ev,
                              "text": event_signing_bytes(ev).decode("utf-8")})

    return {
        "version": VERSION,
        "kind": "field-core/ledger-vectors",
        "test_only": True,
        "note": NOTE,
        "genesis_hash": GENESIS_HASH,
        "rules": [
            "hash = sha256 over the UTF-8 bytes of canonical_text: the record minus hash and signature, minus any of signing_failed, caller_id, caller_ts, caller_signature, caller_unsigned that is null; keys sorted, separators ',' and ':', non-ASCII kept as UTF-8",
            "an event's prev_hash must equal the previous event's hash; the first must equal the genesis given (64 zeros by default)",
            "link is checked before hash at each index; the first failure ends the walk and its index is within the events given",
            "a signature is outside the hash and verify_chain does not check it",
        ],
        "hash_cases": hash_cases,
        "signing_bytes": signing_bytes,
        "chains": chains,
        "parse_rejects": parse_rejects,
        "anchors": _anchors_block(e0, e1, e2),
    }


def _anchors_block(e0: LedgerEvent, e1: LedgerEvent, e2: LedgerEvent) -> dict[str, Any]:
    events = [_dump(e0), _dump(e1), _dump(e2)]
    pem = PRIV_PEM["auditor"]

    def rec(length: int, head: str, at: str = "2026-01-05T00:00:00+00:00", sign: bool = True, **extra: Any) -> dict[str, Any]:
        body = {"anchored_at": at, "chain_length": length, "head_hash": head}
        if sign:
            body["signature"] = sign_manifest(body, pem)
        return {**body, **extra} if extra else body

    h1, h3 = e0.hash, e2.hash
    cases: list[dict[str, Any]] = []

    def case(cid: str, why: str, lines: list[Any], key: str | None, expect: dict[str, Any], min_anchors: int | None = None) -> None:
        cases.append({"id": cid, "description": why, "lines": lines, "public_key": key, "min_anchors": min_anchors, "expect": expect})

    case("anchor-ok-signed", "two signed anchors that the chain still holds", [rec(1, h1), rec(3, h3)], "auditor",
         {"ok": True, "anchors_checked": 2, "signatures_checked": 2, "distinct_positions": 2})
    case("anchor-ok-unsigned-no-key", "an unsigned anchor and no key given", [rec(3, h3, sign=False)], None,
         {"ok": True, "anchors_checked": 1, "signatures_checked": 0, "distinct_positions": 1})
    case("anchor-ok-idle-repeat", "the same (position, hash) twice counts once", [rec(3, h3), rec(3, h3, at="2026-01-06T00:00:00+00:00")],
         "auditor", {"ok": True, "anchors_checked": 2, "signatures_checked": 2, "distinct_positions": 1})
    case("anchor-ok-position-zero", "a position-0 anchor carrying the genesis hash", [rec(0, GENESIS_HASH)], "auditor",
         {"ok": True, "anchors_checked": 1, "signatures_checked": 1, "distinct_positions": 1})
    case("anchor-history-rewritten", "the anchored hash is not the chain's hash at that position", [rec(3, "c" * 64)], "auditor",
         {"ok": False, "anchors_checked": 0, "signatures_checked": 1, "first_failure_contains": "history was REWRITTEN"})
    case("anchor-chain-shrank", "the anchor is past the end of the chain", [rec(5, h3)], "auditor",
         {"ok": False, "anchors_checked": 0, "signatures_checked": 1, "first_failure_contains": "chain shrank"})
    tampered = rec(3, h3)
    tampered["anchored_at"] = "2026-01-09T00:00:00+00:00"
    case("anchor-signature-invalid", "the record was edited after it was signed", [tampered], "auditor",
         {"ok": False, "anchors_checked": 0, "signatures_checked": 0, "first_failure_contains": "signature invalid"})
    case("anchor-wrong-key", "signed by one key, checked with another", [rec(3, h3)], "other",
         {"ok": False, "anchors_checked": 0, "signatures_checked": 0, "first_failure_contains": "signature invalid"})
    case("anchor-unsigned-but-key", "an unsigned record when a public key was given", [rec(3, h3, sign=False)], "auditor",
         {"ok": False, "anchors_checked": 0, "signatures_checked": 0, "first_failure_contains": "unsigned but a public key was supplied"})
    case("anchor-out-of-order", "a later record names an earlier position", [rec(3, h3), rec(1, h1)], None,
         {"ok": False, "anchors_checked": 1, "signatures_checked": 0, "first_failure_contains": "out of order"})
    case("anchor-conflict", "two records at one position name different hashes", [rec(3, h3, sign=False), rec(3, "d" * 64, sign=False)], None,
         {"ok": False, "anchors_checked": 1, "signatures_checked": 0, "first_failure_contains": "name different hashes"})
    case("anchor-position-zero-wrong-hash", "a position-0 anchor without the genesis hash", [rec(0, "e" * 64, sign=False)], None,
         {"ok": False, "anchors_checked": 0, "signatures_checked": 0, "first_failure_contains": "genesis hash"})
    case("anchor-no-records", "an empty file is a failure, not zero anchors holding", [], None,
         {"ok": False, "anchors_checked": 0, "signatures_checked": 0, "first_failure_contains": "holds no anchor records"})
    case("anchor-garbage-line", "a line that is not an anchor record", ["this is not json"], None,
         {"ok": False, "anchors_checked": 0, "signatures_checked": 0, "first_failure_contains": "not a readable anchor file"})
    case("anchor-string-length", "chain_length must be an integer, not text", [{"anchored_at": "x", "chain_length": "3", "head_hash": h3}], None,
         {"ok": False, "anchors_checked": 0, "signatures_checked": 0, "first_failure_contains": "not a readable anchor file"})
    case("anchor-floor-not-met", "min_anchors counts signature-verified positions", [rec(3, h3)], "auditor",
         {"ok": False, "anchors_checked": 1, "signatures_checked": 1, "first_failure_contains": "only 1 signature-verified anchor position"},
         min_anchors=2)
    case("anchor-floor-needs-key", "the floor is refused without a public key", [rec(3, h3, sign=False)], None,
         {"ok": False, "anchors_checked": 0, "signatures_checked": 0, "first_failure_contains": "needs the public key"}, min_anchors=1)
    case("anchor-floor-met", "the floor is met by two signature-verified positions", [rec(1, h1), rec(3, h3)], "auditor",
         {"ok": True, "anchors_checked": 2, "signatures_checked": 2, "distinct_positions": 2}, min_anchors=2)

    return {
        "description": "verify_anchors(store, anchors_file, public_key, min_anchors) over a ledger holding exactly these events. "
                       "Each line is one JSON object (or raw text) of the anchors file; public_key names a key of the keys block.",
        "keys": {"auditor": {"public_pem": PUB_PEM["auditor"], "fingerprint": key_fingerprint(PUB_PEM["auditor"])},
                 "other": {"public_pem": PUB_PEM["other"], "fingerprint": key_fingerprint(PUB_PEM["other"])}},
        "signed_bytes": "canonical JSON of {anchored_at, chain_length, head_hash} (segment is left out when null), signed with Ed25519, base64",
        "events": events,
        "cases": cases,
    }


# ------------------------------------------------------------------------------------------------ signatures


def _flip(sig: str) -> str:
    raw = bytearray(base64.b64decode(sig))
    raw[0] ^= 0x01
    return base64.b64encode(bytes(raw)).decode("ascii")


def build_signature_vectors() -> dict[str, Any]:
    ledger, caller, other = PUB_PEM["ledger"], PUB_PEM["caller"], PUB_PEM["other"]

    # manifest signatures (federation crossings and anchors share this primitive)
    data = {"name": "vector-manifest", "n": 1, "tags": ["x", "y"], "café": "ü"}
    msig = sign_manifest(data, PRIV_PEM["ledger"])
    reordered = {"café": "ü", "tags": ["x", "y"], "n": 1, "name": "vector-manifest"}
    manifest_cases: list[dict[str, Any]] = []

    def mcase(cid: str, why: str, d: dict[str, Any], sig: str, key: str, expect: bool) -> None:
        manifest_cases.append({"id": cid, "description": why, "data": d, "signature": sig, "public_key": key, "expect": expect})
        assert verify_manifest(d, sig, key) is expect, cid

    mcase("manifest-ok", "valid", data, msig, ledger, True)
    mcase("manifest-key-order-free", "key order does not matter: the bytes are canonical", reordered, msig, ledger, True)
    mcase("manifest-data-changed", "one value changed", dict(data, n=2), msig, ledger, False)
    mcase("manifest-key-added", "a key added", dict(data, extra=1), msig, ledger, False)
    mcase("manifest-wrong-key", "another Ed25519 key", data, msig, other, False)
    mcase("manifest-signature-bit-flipped", "one bit of the signature flipped", data, _flip(msig), ledger, False)
    mcase("manifest-signature-truncated", "signature cut short", data, msig[:-8], ledger, False)
    mcase("manifest-signature-empty", "empty signature", data, "", ledger, False)
    mcase("manifest-signature-newline-inside", "a character outside the base64 alphabet is an error, not skipped",
          data, msig[:10] + "\n" + msig[10:], ledger, False)
    mcase("manifest-signature-padding-removed", "base64 padding removed", data, msig.rstrip("="), ledger, False)
    mcase("manifest-key-not-pem", "the public key is not a PEM", data, msig, "not a key", False)
    mcase("manifest-key-ec", "an EC public key is refused", data, msig, NOT_ED25519["ec_p256"], False)
    mcase("manifest-key-x25519", "an X25519 public key (also 32 raw bytes) is refused", data, msig, NOT_ED25519["x25519"], False)
    canonical_cases = [{"id": "manifest-canonical-bytes", "data": data, "text": canonical_manifest_bytes(data).decode("utf-8")}]

    fingerprints = [{"id": "fingerprint-" + n, "public_key": PUB_PEM[n], "expect": key_fingerprint(PUB_PEM[n])} for n in PRIV]
    fingerprint_rejects = [
        {"id": "fingerprint-ec", "public_key": NOT_ED25519["ec_p256"]},
        {"id": "fingerprint-x25519", "public_key": NOT_ED25519["x25519"]},
        {"id": "fingerprint-garbage", "public_key": "not a key"},
    ]

    # per-event (ledger) signatures
    base = make_event("vector.event", {"a": 1, "b": [1, 2]}, prev_hash=GENESIS_HASH, agent_id="agent-one",
                      ts="2026-01-04T00:00:00+00:00", event_id="vec-sig-0")
    other_ev = make_event("vector.event", {"a": 2}, prev_hash=GENESIS_HASH, agent_id="agent-one",
                          ts="2026-01-04T00:00:01+00:00", event_id="vec-sig-1")
    signed = sign_event(base, PRIV_PEM["ledger"])
    sd = _dump(signed)
    other_signed = _dump(sign_event(other_ev, PRIV_PEM["ledger"]))
    event_cases: list[dict[str, Any]] = []

    def ecase(cid: str, why: str, ev: dict[str, Any], key: str, expect: bool) -> None:
        event_cases.append({"id": cid, "description": why, "event": ev, "public_key": key, "expect": expect})
        assert verify_event_signature(ev, key) is expect, cid

    ecase("event-sig-ok", "valid", sd, ledger, True)
    ecase("event-sig-wrong-key", "another key", sd, other, False)
    ecase("event-sig-payload-edited", "payload edited, hash and signature kept", dict(sd, payload={"a": 9}), ledger, False)
    rehashed = _dump(_sealed({**{k: v for k, v in sd.items() if k not in ("hash", "signature")}, "payload": {"a": 9}}))
    ecase("event-sig-rehashed-tamper", "payload edited and hash recomputed, old signature kept",
          dict(rehashed, signature=sd["signature"]), ledger, False)
    ecase("event-sig-hash-edited", "stored hash edited", dict(sd, hash="a" * 64), ledger, False)
    ecase("event-sig-unsigned", "no signature is not a signed event", {k: v for k, v in sd.items() if k != "signature"}, ledger, False)
    ecase("event-sig-null", "signature null", dict(sd, signature=None), ledger, False)
    ecase("event-sig-empty", "signature empty", dict(sd, signature=""), ledger, False)
    ecase("event-sig-newline-inside", "a character outside the base64 alphabet",
          dict(sd, signature=sd["signature"][:10] + "\n" + sd["signature"][10:]), ledger, False)
    ecase("event-sig-truncated", "signature cut short", dict(sd, signature=sd["signature"][:-8]), ledger, False)
    ecase("event-sig-moved", "another event's valid signature on this event", dict(sd, signature=other_signed["signature"]), ledger, False)
    ecase("event-sig-key-not-pem", "the key is not a PEM", sd, "not a key", False)
    ecase("event-sig-key-ec", "an EC key", sd, NOT_ED25519["ec_p256"], False)
    ecase("event-sig-agent-edited", "agent_id edited", dict(sd, agent_id="agent-two"), ledger, False)
    sf = sign_event(base, PRIV_PEM["ledger"])
    ecase("event-sig-signing-failed-added", "signing_failed added after signing", dict(_dump(sf), signing_failed=True), ledger, False)

    # caller signatures
    claim = {"event_type": "vector.caller", "agent_id": "agent-one", "payload": {"v": 1, "t": ["a", "b"]},
             "caller_id": "caller-one", "caller_ts": "2026-01-03T00:00:00+00:00"}
    csig = sign_caller(PRIV_PEM["caller"], **claim)
    cbody = {**claim, "caller_signature": csig}
    caller_cases: list[dict[str, Any]] = []

    def ccase(cid: str, why: str, rec: dict[str, Any], key: str, expect: bool) -> None:
        caller_cases.append({"id": cid, "description": why, "event": rec, "public_key": key, "expect": expect})
        assert verify_caller_signature(rec, key) is expect, cid

    ccase("caller-sig-ok", "valid", cbody, caller, True)
    ccase("caller-sig-ledger-fields-ignored", "the ledger's event_id, ts, prev_hash, hash and signature are not covered",
          dict(cbody, event_id="x", ts="y", prev_hash="z", hash="w", signature="v"), caller, True)
    ccase("caller-sig-wrong-key", "another key", cbody, PUB_PEM["ledger"], False)
    ccase("caller-sig-payload-edited", "payload edited", dict(cbody, payload={"v": 2}), caller, False)
    ccase("caller-sig-event-type-edited", "event_type edited", dict(cbody, event_type="vector.other"), caller, False)
    ccase("caller-sig-agent-edited", "agent_id edited", dict(cbody, agent_id="agent-two"), caller, False)
    ccase("caller-sig-agent-null", "agent_id changed to null", dict(cbody, agent_id=None), caller, False)
    ccase("caller-sig-ts-edited", "caller_ts edited", dict(cbody, caller_ts="2026-01-03T00:00:01+00:00"), caller, False)
    ccase("caller-sig-id-edited", "caller_id edited", dict(cbody, caller_id="caller-two"), caller, False)
    ccase("caller-sig-missing", "no caller_signature", {k: v for k, v in cbody.items() if k != "caller_signature"}, caller, False)
    ccase("caller-sig-empty", "empty caller_signature", dict(cbody, caller_signature=""), caller, False)
    ccase("caller-sig-no-caller-id", "caller_id absent", {k: v for k, v in cbody.items() if k != "caller_id"}, caller, False)
    ccase("caller-sig-no-caller-ts", "caller_ts absent", {k: v for k, v in cbody.items() if k != "caller_ts"}, caller, False)
    ccase("caller-sig-newline-inside", "a character outside the base64 alphabet",
          dict(cbody, caller_signature=csig[:10] + "\n" + csig[10:]), caller, False)
    ccase("caller-sig-key-not-pem", "the key is not a PEM", cbody, "not a key", False)

    # a sealed event carrying a caller claim: caller signature (inside the hash) under the ledger signature
    sealed_rec = {"event_id": "vec-both", "ts": "2026-01-03T00:00:00+00:00", "event_type": claim["event_type"],
                  "agent_id": claim["agent_id"], "payload": claim["payload"], "prev_hash": GENESIS_HASH,
                  "caller_id": claim["caller_id"], "caller_ts": claim["caller_ts"], "caller_signature": csig}
    both = sign_event(_sealed(sealed_rec), PRIV_PEM["ledger"])
    bd = _dump(both)
    assert verify_event_signature(bd, ledger) and verify_caller_signature(bd, caller)
    assert verify_chain([both]).ok
    sealed_event = {
        "description": "one ledger event carrying a caller claim: the caller signature is inside the hash, the ledger signature covers the hash",
        "event": bd, "ledger_public_key": ledger, "caller_public_key": caller,
        "expect": {"chain_ok": True, "ledger_signature": True, "caller_signature": True},
    }

    anchor_body = {"anchored_at": "2026-01-05T00:00:00+00:00", "chain_length": 3, "head_hash": "1" * 64}
    asig = sign_manifest(anchor_body, PRIV_PEM["auditor"])
    anchor_cases = [
        {"id": "anchor-sig-ok", "record": anchor_body, "signature": asig, "public_key": PUB_PEM["auditor"], "expect": True},
        {"id": "anchor-sig-length-edited", "record": dict(anchor_body, chain_length=4), "signature": asig,
         "public_key": PUB_PEM["auditor"], "expect": False},
        {"id": "anchor-sig-wrong-key", "record": anchor_body, "signature": asig, "public_key": other, "expect": False},
    ]
    for c in anchor_cases:
        assert verify_manifest(c["record"], c["signature"], c["public_key"]) is c["expect"], c["id"]

    return {
        "version": VERSION,
        "kind": "field-core/signature-vectors",
        "test_only": True,
        "note": NOTE,
        "encoding": "every signature is base64 (standard alphabet, padded, no other characters) of the raw 64-byte Ed25519 signature",
        "keys": _keys_block(),
        "manifest": {"description": "sign_manifest / verify_manifest: the canonical bytes are the compact, key-sorted UTF-8 JSON",
                     "canonical": canonical_cases, "cases": manifest_cases},
        "fingerprints": {"description": "sha256 hex over the RAW 32-byte public key, not its PEM", "cases": fingerprints,
                         "rejects": fingerprint_rejects},
        "event_signature": {
            "description": "verify_event_signature: Ed25519 over event_signing_bytes (the record including hash, excluding signature)",
            "sign": {"event": _dump(base), "key": "ledger", "signing_text": event_signing_bytes(base).decode("utf-8"),
                     "signature": sd["signature"]},
            "cases": event_cases,
        },
        "caller_signature": {
            "description": "verify_caller_signature: Ed25519 over the canonical bytes of exactly event_type, agent_id, payload, caller_id, caller_ts",
            "sign": {"claim": claim, "key": "caller",
                     "signing_text": caller_signing_bytes(claim["event_type"], claim["agent_id"], claim["payload"],
                                                          claim["caller_id"], claim["caller_ts"]).decode("utf-8"),
                     "signature": csig},
            "cases": caller_cases,
            "sealed_event": sealed_event,
        },
        "anchor_signature": {"description": "an anchor record's signature is sign_manifest over {anchored_at, chain_length, head_hash}",
                             "cases": anchor_cases},
    }


# ------------------------------------------------------------------------------------------------ files


def render(doc: dict[str, Any]) -> str:
    # ASCII only on purpose: one spelling per file, and a lone surrogate is representable as an escape.
    return json.dumps(doc, indent=1, sort_keys=False, ensure_ascii=True) + "\n"


def main(argv: list[str]) -> int:
    outputs = {LEDGER_FILE: render(build_ledger_vectors()), SIGNATURE_FILE: render(build_signature_vectors())}
    if "--check" in argv:
        bad = [p.name for p, text in outputs.items() if not p.exists() or p.read_bytes() != text.encode("ascii")]
        for name in bad:
            print(f"{name} differs from what make_vectors.py builds")
        return 1 if bad else 0
    for path, text in outputs.items():
        path.write_bytes(text.encode("ascii"))
        print(f"wrote {path.name} ({len(text)} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
