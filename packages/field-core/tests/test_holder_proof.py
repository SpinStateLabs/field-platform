"""Holder proofs: the header form, what is signed, the window, and the intermediary's countersignature."""

import base64
import json

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from field_core import holder_proof as hp

KEY = Ed25519PrivateKey.from_private_bytes(bytes(range(32)))
OTHER = Ed25519PrivateKey.from_private_bytes(bytes(range(32, 64)))
GATE = Ed25519PrivateKey.from_private_bytes(bytes(range(64, 96)))
HOLDER = hp.thumbprint(KEY.public_key().public_bytes_raw())
GATE_PRINT = hp.thumbprint(GATE.public_key().public_bytes_raw())
NOW = 1_800_000_000
NONCE = "nonce-0123456789ab"
CALL = {"agent_id": "agent-a", "token_id": "tok-1", "action": "mail.send", "irreversible": False}
TOOL = {"agent_id": "agent-a", "token_id": "tok-1", "action": "files.read", "parent_nonce": NONCE}


def proof(key=KEY, ts=NOW, nonce=NONCE, **over):
    return hp.build(key, **{**CALL, **over}, ts=ts, nonce=nonce)


def judged(value, now=NOW, holder=HOLDER, **over):
    return hp.judge(value, holder=holder, **{**CALL, **over}, now=now)[0]


def b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def fields(value: str) -> dict:
    return json.loads(base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)))


def packed(obj) -> str:
    return b64(json.dumps(obj, separators=(",", ":")).encode("ascii"))


# ---------------------------------------------------------------- outcomes

def test_the_holders_proof_is_valid_and_gives_its_nonce():
    outcome, seen = hp.judge(proof(), holder=HOLDER, **CALL, now=NOW)
    assert outcome == hp.VALID and seen.nonce == NONCE and seen.ts == NOW and seen.thumbprint == HOLDER


def test_a_proof_built_with_no_time_or_nonce_is_judged_by_the_clock():
    value = hp.build(KEY, **CALL)
    outcome, seen = hp.judge(value, holder=HOLDER, **CALL)
    assert outcome == hp.VALID and len(seen.nonce) >= 16
    assert hp.parse(hp.build(KEY, **CALL)).nonce != seen.nonce


@pytest.mark.parametrize("holder", [None, "none"])
def test_a_token_bound_to_nothing_is_unbound_whatever_is_shown(holder):
    for value in (None, "", proof(), "not a proof", proof(OTHER)):
        assert hp.judge(value, holder=holder, **CALL, now=NOW) == (hp.UNBOUND, None)


@pytest.mark.parametrize("value", [None, ""])
def test_nothing_shown_is_absent(value):
    assert hp.judge(value, holder=HOLDER, **CALL, now=NOW) == (hp.ABSENT, None)


def test_another_key_is_wrong_key_even_with_a_good_signature_or_a_bad_one_or_an_old_one():
    assert judged(proof(OTHER)) == hp.WRONG_KEY
    assert judged(proof(OTHER, action="other.action")) == hp.WRONG_KEY
    assert judged(proof(OTHER, ts=NOW - 10_000)) == hp.WRONG_KEY


def test_the_holders_public_key_with_another_keys_signature_is_a_bad_signature():
    forged = fields(proof(OTHER))
    forged["pub"] = fields(proof())["pub"]
    assert judged(packed(forged)) == hp.BAD_SIGNATURE


@pytest.mark.parametrize("change", [
    {"agent_id": "agent-b"}, {"token_id": "tok-2"}, {"action": "mail.delete"}, {"irreversible": True},
])
def test_each_value_of_the_call_is_covered(change):
    assert judged(proof(), **change) == hp.BAD_SIGNATURE


@pytest.mark.parametrize("name, value", [("ts", NOW + 1), ("nonce", "nonce-0123456789ac")])
def test_time_and_nonce_are_covered(name, value):
    changed = fields(proof())
    changed[name] = value
    assert judged(packed(changed)) == hp.BAD_SIGNATURE


@pytest.mark.parametrize("change", [{"action": "\ud800"}, {"agent_id": "\udfff"}, {"token_id": "\ud800"},
                                    {"irreversible": 0}, {"irreversible": None}])
def test_values_no_signature_could_cover_are_a_bad_signature_and_nothing_raises(change):
    assert judged(proof(), **change) == hp.BAD_SIGNATURE


@pytest.mark.parametrize("offset, outcome", [
    (0, "valid"), (300, "valid"), (301, "stale"), (-60, "valid"), (-61, "stale"), (86_400, "stale"),
])
def test_the_window(offset, outcome):
    assert judged(proof(ts=NOW), now=NOW + offset) == outcome


def test_only_a_good_signature_can_be_stale():
    assert judged(proof(ts=NOW - 10_000), action="mail.delete") == hp.BAD_SIGNATURE


# ---------------------------------------------------------------- what is signed

def test_the_signed_bytes_are_exactly_these():
    assert hp.proof_signed_bytes(**CALL, ts=NOW, nonce=NONCE) == (
        b'{"action":"mail.send","agent_id":"agent-a","aud":"sentinel.check","irreversible":false,'
        b'"nonce":"nonce-0123456789ab","token_ref":"ZdzxbqPfpJBpYoCJ60p1SDBw9VhLKiHuZJErX2IfEto",'
        b'"ts":1800000000,"v":1}')
    assert set(json.loads(hp.proof_signed_bytes(**CALL, ts=NOW, nonce=NONCE))) == set(hp.PROOF_SIGNED_KEYS)
    assert set(json.loads(hp.counter_signed_bytes(**TOOL, ts=NOW, nonce=NONCE))) == set(hp.COUNTER_SIGNED_KEYS)


def test_the_token_id_is_neither_in_the_header_nor_in_the_signed_bytes():
    token = "a-token-id-made-up-for-this-test"
    value = proof(token_id=token)
    signed = hp.proof_signed_bytes(**{**CALL, "token_id": token}, ts=NOW, nonce=NONCE)
    assert token.encode() not in signed
    assert token.encode() not in base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def test_the_header_holds_exactly_its_five_keys_in_the_allowed_characters():
    value = proof()
    assert set(fields(value)) == hp.HEADER_KEYS and len(value) <= hp.MAX_HEADER_CHARS
    assert set(value) <= set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-")


def test_a_long_action_does_not_lengthen_the_header():
    assert len(proof(action="a" * 5_000)) == len(proof())


# ---------------------------------------------------------------- the header form

def _bad_forms():
    good = fields(proof())
    base = proof()
    yield "padded", base + "="
    yield "a space", " " + base
    yield "a plus", base[:-1] + "+"
    yield "a slash", base[:-1] + "/"
    yield "over long", "A" * (hp.MAX_HEADER_CHARS + 1)
    yield "not base64 length", "A"
    yield "not json", b64(b"not json at all")
    yield "not an object", packed([1, 2, 3])
    yield "extra key", packed({**good, "x": 1})
    for name in sorted(good):
        yield "missing " + name, packed({k: v for k, v in good.items() if k != name})
    yield "spaced json", b64(json.dumps(good).encode())
    yield "a key twice", b64(('{"v":1,' + json.dumps(good, separators=(",", ":"))[1:]).encode())
    yield "version 2", packed({**good, "v": 2})
    yield "version true", packed({**good, "v": True})
    yield "version text", packed({**good, "v": "1"})
    yield "ts text", packed({**good, "ts": str(NOW)})
    yield "ts float", packed({**good, "ts": float(NOW)})
    yield "ts negative", packed({**good, "ts": -1})
    yield "ts huge", packed({**good, "ts": 2**53})
    yield "nonce short", packed({**good, "nonce": "short"})
    yield "nonce long", packed({**good, "nonce": "n" * 65})
    yield "nonce characters", packed({**good, "nonce": "nonce 0123456789ab"})
    yield "nonce not text", packed({**good, "nonce": 1234567890123456})
    yield "key short", packed({**good, "pub": b64(b"k" * 31)})
    yield "key long", packed({**good, "pub": b64(b"k" * 33)})
    yield "key padded", packed({**good, "pub": good["pub"] + "="})
    yield "signature short", packed({**good, "sig": b64(b"s" * 63)})
    yield "signature not text", packed({**good, "sig": None})
    yield "non ascii", b64('{"v":1,"é":2}'.encode("utf-8"))
    yield "deep", b64(b"[" * 300 + b"]" * 100)


@pytest.mark.parametrize("name, value", list(_bad_forms()), ids=[n for n, _ in _bad_forms()])
def test_a_value_outside_the_form_is_malformed(name, value):
    assert hp.parse(value) is None
    assert hp.judge(value, holder=HOLDER, **CALL, now=NOW) == (hp.MALFORMED, None)


def test_an_over_long_value_is_refused_before_anything_is_decoded(monkeypatch):
    decoded = []
    monkeypatch.setattr(hp, "_decode", lambda text: decoded.append(len(text)))
    assert hp.parse("A" * (hp.MAX_HEADER_CHARS + 4)) is None and decoded == []
    assert hp.parse("A" * hp.MAX_HEADER_CHARS) is None and decoded == [hp.MAX_HEADER_CHARS]


@pytest.mark.parametrize("value", [None, 5, b"bytes", ["x"], {}])
def test_parse_takes_text_only(value):
    assert hp.parse(value) is None


def test_a_second_spelling_of_the_same_bytes_is_refused():
    value = proof()
    last = value[-1]
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    twins = [value[:-1] + c for c in alphabet if c != last
             and base64.urlsafe_b64decode(value[:-1] + c + "=" * (-len(value) % 4))
             == base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))]
    for twin in twins:
        assert hp.parse(twin) is None
    short = b64(b"ab")                      # 'YWI': its last character has two unused bits
    assert hp._decode(short) == b"ab" and hp._decode("YWJ") is None


@pytest.mark.parametrize("over", [{"nonce": "short"}, {"ts": -1}])
def test_build_refuses_to_make_a_value_it_would_not_accept(over):
    with pytest.raises(ValueError):
        proof(**over)


def test_a_thumbprint_is_of_a_32_byte_key():
    assert len(HOLDER) == 43
    with pytest.raises(ValueError):
        hp.thumbprint(b"k" * 31)


# ---------------------------------------------------------------- the countersignature

def counter(key=GATE, ts=NOW, nonce="gate-0123456789abcd", **over):
    return hp.countersign(key, **{**TOOL, **over}, ts=ts, nonce=nonce)


def accepted(value, now=NOW, intermediaries=(GATE_PRINT,), **over):
    return hp.judge_countersignature(value, intermediaries=intermediaries, **{**TOOL, **over}, now=now)


def test_a_listed_intermediarys_countersignature_is_accepted():
    seen = accepted(counter())
    assert seen is not None and seen.nonce == "gate-0123456789abcd" and seen.thumbprint == GATE_PRINT


@pytest.mark.parametrize("change", [
    {"agent_id": "agent-b"}, {"token_id": "tok-2"}, {"action": "files.write"}, {"parent_nonce": "nonce-0123456789ac"},
])
def test_each_countersigned_value_is_covered(change):
    assert accepted(counter(), **change) is None


@pytest.mark.parametrize("listed", [(), (HOLDER,), GATE_PRINT, GATE_PRINT + HOLDER])
def test_a_key_that_is_not_listed_is_refused_and_one_string_is_not_a_list(listed):
    assert accepted(counter(), intermediaries=listed) is None


@pytest.mark.parametrize("offset, ok", [(300, True), (301, False), (-60, True), (-61, False)])
def test_the_countersignature_has_the_same_window(offset, ok):
    assert (accepted(counter(), now=NOW + offset) is not None) is ok


def test_nothing_or_nonsense_is_no_countersignature():
    for value in (None, "", "nonsense", "A" * 700):
        assert accepted(value) is None


def test_a_holders_proof_is_not_a_countersignature_and_the_other_way_round():
    own = proof(GATE)
    assert accepted(own, action="mail.send") is None
    assert judged(counter(KEY, action="mail.send")) == hp.BAD_SIGNATURE


def test_the_two_audiences_differ():
    assert hp.CHECK_AUDIENCE != hp.COUNTER_AUDIENCE


@pytest.mark.parametrize("listed", [None, 7, [["a"]], [{}], object()])
def test_a_list_of_intermediaries_that_is_not_one_is_none_and_never_raises(listed):
    assert accepted(counter(), intermediaries=listed) is None


_Q = 2**255 - 19
_D = -121665 * pow(121666, -1, _Q) % _Q


def _point(encoded: bytes):
    """The curve point an encoding names (y reduced), computed here so the list is checked and not just repeated."""
    n = int.from_bytes(encoded, "little")
    sign, y = n >> 255, (n & ((1 << 255) - 1)) % _Q
    xx = (y * y - 1) * pow(_D * y * y + 1, -1, _Q) % _Q
    x = pow(xx, (_Q + 3) // 8, _Q)
    if (x * x - xx) % _Q:
        x = x * pow(2, (_Q - 1) // 4, _Q) % _Q
    assert (x * x - xx) % _Q == 0, "not a curve point"
    if x & 1 != sign:
        x = (-x) % _Q
    return x, y


def _add(a, b):
    (x1, y1), (x2, y2) = a, b
    k = _D * x1 * x2 * y1 * y2 % _Q
    return ((x1 * y2 + x2 * y1) * pow(1 + k, -1, _Q) % _Q, (y1 * y2 + x1 * x2) * pow(1 - k, -1, _Q) % _Q)


def _times_eight(a):
    for _ in range(3):
        a = _add(a, a)
    return a


def test_the_weak_keys_are_the_small_order_points_and_all_eight():
    points = {_point(key) for key in hp.WEAK_KEYS}
    assert all(_times_eight(point) == (0, 1) for point in points)
    assert len(points) == 8, "the curve has eight points whose order divides eight"
    assert len(hp.WEAK_KEYS) == 14 and len(hp.WEAK_THUMBPRINTS) == 14
    own = Ed25519PrivateKey.generate().public_key().public_bytes_raw()
    assert own not in hp.WEAK_KEYS and _times_eight(_point(own)) != (0, 1)
    assert hp.WEAK_THUMBPRINTS == {hp.thumbprint(key) for key in hp.WEAK_KEYS}


@pytest.mark.parametrize("key", sorted(hp.WEAK_KEYS), ids=lambda k: k.hex()[:12])
def test_a_weak_key_is_never_a_signer_whatever_the_library_would_accept(key, monkeypatch):
    class Accepting:
        @staticmethod
        def from_public_bytes(_):
            return Accepting()

        def verify(self, *args):
            return None

    monkeypatch.setattr(hp, "Ed25519PublicKey", Accepting)
    assert hp._signed_by(hp.Proof(public_key=key, ts=0, nonce="n" * 16, signature=bytes(64)), b"anything") is False
    strong = Ed25519PrivateKey.generate().public_key().public_bytes_raw()
    assert hp._signed_by(hp.Proof(public_key=strong, ts=0, nonce="n" * 16, signature=bytes(64)), b"anything") is True
