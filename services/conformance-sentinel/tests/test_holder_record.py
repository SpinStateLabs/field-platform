"""Proof recording: each check's ledger row names whether the caller showed the key its token was bound to. It never
changes a verdict, is not returned to the caller, and is off unless ``FIELD_SENTINEL_PROOF=log``."""

from __future__ import annotations

import json
import threading
import time

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from conformance_sentinel import holder_record as rec
from conformance_sentinel.api import create_app
from conformance_sentinel.mode import SentinelMode
from field_core import holder_proof as hp
from tests.conftest import AGENT_ID, SCOPE

GRANTOR = "Controller, Spin State Labs"
PARENT = "read timesheets"
TOOL = "draft invoices"


def _thumb(key: Ed25519PrivateKey) -> str:
    return hp.thumbprint(key.public_key().public_bytes_raw())


class Clock:
    def __init__(self) -> None:
        self.now = float(int(time.time()))

    def __call__(self) -> float:
        return self.now


def _recorder(*intermediaries, capacity=rec.NONCE_CAPACITY, mature=True):
    clock = Clock()
    if mature:
        clock.now -= 10_000
    recorder = rec.ProofRecorder(frozenset(_thumb(k) for k in intermediaries), clock=clock, capacity=capacity)
    if mature:
        clock.now += 10_000
    return recorder, clock


class Bound:
    """The stack with recording on, a holder key, a listed intermediary and a token bound to the holder."""

    def __init__(self, stack, mature=True):
        self.stack = stack
        self.key, self.gateway = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
        self.recorder, self.clock = _recorder(self.gateway, mature=mature)
        self.engine = stack.sentinel.app.state.engine
        self.engine.proof = self.recorder
        stack.set_cap()
        self.token = self.mint(_thumb(self.key))

    def mint(self, holder=None, scope=None):
        body = {"agent_id": AGENT_ID, "granted_by": GRANTOR, "scope": scope or list(SCOPE), "ttl_seconds": 3600}
        if holder is not None:
            body["holder"] = holder
        r = self.stack.delegation.post("/tokens", json=body)
        assert r.status_code == 201, r.text
        return r.json()["token_id"]

    def proof(self, action=PARENT, *, key=None, token=None, agent=AGENT_ID, irreversible=False, ts=None, nonce=None):
        return hp.build(key or self.key, agent_id=agent, token_id=token or self.token, action=action,
                        irreversible=irreversible, ts=int(self.clock.now) if ts is None else ts, nonce=nonce)

    def counter(self, proof, action=TOOL, *, key=None, token=None):
        return hp.countersign(key or self.gateway, agent_id=AGENT_ID, token_id=token or self.token, action=action,
                              parent_nonce=hp.parse(proof).nonce, ts=int(self.clock.now))

    def send(self, action=PARENT, context=None, *, token="own", irreversible=False):
        body = {"agent_id": AGENT_ID, "action": action, "irreversible": irreversible,
                "token_id": self.token if token == "own" else token}
        if context is not None:
            body["context"] = context
        r = self.stack.sentinel.post("/check", json=body)
        assert r.status_code == 200, r.text
        return r.json()

    def outcome(self, action=PARENT, context=None, **kw):
        """Send one check and return the outcome on the row it wrote."""
        before = len(self.rows())
        self.send(action, context, **kw)
        added = self.rows()[before:]
        (row,) = [e for e in added if e["event_type"].startswith("conformance.")]
        return row["payload"]["field_proof"]

    def rows(self):
        return self.stack.ledger.get("/events", params={"limit": 1000}).json()

    def direct(self, proof, action=PARENT, **kw):
        return self.outcome(action, {"field_proof": proof}, **kw)

    def derived(self, proof, counter, action=TOOL, parent=PARENT, **kw):
        context = {"field_proof": proof, "field_proof_parent_action": parent, "field_proof_countersignature": counter}
        return self.outcome(action, {k: v for k, v in context.items() if v is not None}, **kw)


@pytest.fixture()
def bound(stack):
    return Bound(stack)


def test_each_direct_outcome(bound):
    assert bound.outcome() == "absent"
    assert bound.direct("") == "absent"
    assert bound.direct(bound.proof()) == "valid"
    assert bound.direct(bound.proof(key=Ed25519PrivateKey.generate())) == "wrong_key"
    assert bound.direct(bound.proof(action=TOOL)) == "bad_signature"
    assert bound.direct(bound.proof(agent="other-agent")) == "bad_signature"
    assert bound.direct(bound.proof(token=bound.mint(_thumb(bound.key)))) == "bad_signature"
    assert bound.direct(bound.proof(irreversible=True)) == "bad_signature"
    assert bound.direct(bound.proof(ts=int(bound.clock.now) - 301)) == "stale"
    for junk in ("not a proof", "x" * 601, 7, ["a"], {"v": 1}, None):
        assert bound.direct(junk) == ("absent" if junk is None else "malformed"), junk


def test_a_replay_is_named_once_the_first_use_was_seen(bound):
    proof = bound.proof()
    assert [bound.direct(proof), bound.direct(proof), bound.direct(proof)] == ["valid", "replayed", "replayed"]
    bound.clock.now += hp.PAST_S       # the last second at which the proof is still acceptable
    assert bound.direct(proof) == "replayed"
    bound.clock.now += 1
    assert bound.direct(proof) == "stale"


def test_a_young_memory_cannot_tell_a_first_use(stack):
    young = Bound(stack, mature=False)
    proof = young.proof()
    assert [young.direct(proof), young.direct(proof)] == ["replay_unknown", "replayed"]
    young.clock.now += rec.RETAIN_S - 1
    assert young.direct(young.proof()) == "replay_unknown"
    young.clock.now += 1
    assert young.direct(young.proof()) == "valid"


def test_an_unbound_token_is_unbound_whatever_is_sent(bound):
    for token in (bound.mint("none"), bound.mint()):      # ended, then a mint that inherits the ending
        assert bound.outcome(token=token) == "unbound"
        assert bound.direct(bound.proof(token=token), token=token) == "unbound"
        assert bound.derived(bound.proof(token=token), None, token=token) == "unbound"


def test_a_check_stopped_before_the_token_is_accepted_is_not_evaluated(bound):
    assert bound.outcome(token=None) == "not_evaluated"
    assert bound.outcome(token="no-such-token") == "not_evaluated"
    bound.stack.delegation.post(f"/tokens/{bound.token}/revoke")
    assert bound.direct(bound.proof()) == "not_evaluated"


def test_a_check_made_out_of_a_signed_call(bound):
    proof = bound.proof()
    assert bound.direct(proof) == "valid"
    counter = bound.counter(proof)
    assert bound.derived(proof, counter) == "derived_valid"
    assert bound.derived(proof, counter) == "derived_unproven", "a countersignature is used once"
    assert bound.derived(proof, bound.counter(proof)) == "derived_valid", "a second tool of the same call"


def test_a_marked_irreversible_parent_call_still_proves_its_tools(bound):
    proof = bound.proof(irreversible=True)
    assert bound.direct(proof, irreversible=True) == "valid"
    assert bound.derived(proof, bound.counter(proof)) == "derived_valid"


def test_what_does_not_prove_a_derived_check(bound):
    proof = bound.proof()
    assert bound.direct(proof) == "valid"
    stranger = Ed25519PrivateKey.generate()
    other = bound.proof()           # never presented on its own
    foreign = bound.proof(key=stranger)
    wrong_agent = bound.proof(agent="other-agent", nonce=hp.parse(proof).nonce)
    unproven = [
        bound.derived(proof, None),
        bound.derived(proof, bound.counter(proof), parent=None),
        bound.derived(proof, "junk"),
        bound.derived(proof, bound.counter(proof, key=stranger)),
        bound.derived(proof, bound.counter(proof, key=bound.key)),
        bound.derived(proof, bound.counter(proof, action="send invoice email")),
        bound.derived(proof, bound.counter(other)),
        bound.derived(proof, bound.counter(proof), parent=TOOL),
        bound.derived(proof, bound.counter(proof), parent=7),
        bound.derived(other, bound.counter(other)),
        bound.derived(foreign, bound.counter(foreign)),
        bound.derived(wrong_agent, bound.counter(wrong_agent)),
        bound.derived(None, bound.counter(proof)),
    ]
    assert unproven == ["derived_unproven"] * len(unproven)
    # the captured proof sent as the tool's own, with no derived fields
    assert bound.direct(proof, action=TOOL) == "bad_signature"
    # and none of those used the memory up: the honest check still passes
    assert bound.derived(proof, bound.counter(proof)) == "derived_valid"


def test_a_nonce_reused_for_another_token_proves_nothing_there(bound):
    first = bound.proof(nonce="n" * 22)
    assert bound.direct(first) == "valid"
    second_token = bound.mint(_thumb(bound.key))
    again = bound.proof(token=second_token, nonce="n" * 22)
    assert bound.derived(again, bound.counter(again, token=second_token), token=second_token) == "derived_unproven"


def test_a_derived_check_never_seeds_a_further_one(bound):
    proof = bound.proof(action=PARENT)
    assert bound.derived(proof, bound.counter(proof)) == "derived_unproven"
    assert bound.derived(proof, bound.counter(proof)) == "derived_unproven"
    assert bound.direct(proof) == "valid"


def test_a_parent_older_than_the_window_proves_nothing(bound):
    proof = bound.proof()
    assert bound.direct(proof) == "valid"
    bound.clock.now += hp.PAST_S + 1
    assert bound.derived(proof, bound.counter(proof)) == "derived_unproven"


def test_a_young_memory_does_not_alarm_on_a_derived_check(stack):
    young = Bound(stack, mature=False)
    unseen = young.proof()
    assert young.derived(unseen, young.counter(unseen)) == "replay_unknown"
    assert young.derived(unseen, young.counter(unseen, key=young.key)) == "derived_unproven"
    seen = young.proof()
    assert young.direct(seen) == "replay_unknown"
    assert young.derived(seen, young.counter(seen)) == "replay_unknown"


def _direct_outcome(recorder, clock, key, proof):
    return recorder.evaluate(holder=_thumb(key), agent_id=AGENT_ID, token_id="t-1", action=PARENT,
                             irreversible=False, context={"field_proof": proof})


def _built(clock, key, ts_offset=0):
    return hp.build(key, agent_id=AGENT_ID, token_id="t-1", action=PARENT, ts=int(clock.now) + ts_offset)


def test_a_full_memory_says_it_cannot_tell_until_the_dropped_proof_lapses():
    recorder, clock = _recorder(capacity=1)
    key = Ed25519PrivateKey.generate()
    kept = _built(clock, key, -200)
    dropped = _built(clock, key)
    assert _direct_outcome(recorder, clock, key, kept) == "valid"
    assert _direct_outcome(recorder, clock, key, dropped) == "replay_unknown"
    clock.now += 101                       # the kept one has lapsed: there is room again
    assert _direct_outcome(recorder, clock, key, dropped) == "replay_unknown", "it may be coming back"
    assert _direct_outcome(recorder, clock, key, dropped) == "replayed"
    clock.now += 200                       # past the dropped proof's last second
    assert _direct_outcome(recorder, clock, key, _built(clock, key)) == "valid"


def test_one_proof_sent_at_once_is_valid_once():
    recorder, clock = _recorder()
    key = Ed25519PrivateKey.generate()
    proof = _built(clock, key)
    outcomes: list[str] = []
    gate = threading.Barrier(8)

    def go():
        gate.wait(30)
        outcomes.append(_direct_outcome(recorder, clock, key, proof))

    threads = [threading.Thread(target=go) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert sorted(outcomes) == ["replayed"] * 7 + ["valid"]


def _comparable(verdict):
    return {k: v for k, v in verdict.items() if k != "checked_at"}


@pytest.mark.parametrize("mode", [SentinelMode.ENFORCE, SentinelMode.LOG_ONLY])
def test_no_outcome_changes_a_verdict(bound, mode):
    bound.engine.mode = mode
    revoked = bound.mint(_thumb(bound.key))
    bound.stack.delegation.post(f"/tokens/{revoked}/revoke")
    cases = [(PARENT, "own", False), ("transfer funds", "own", False), ("send invoice email", "own", False),
             (PARENT, "own", True), (PARENT, None, False), (PARENT, revoked, False), (PARENT, "unknown", False)]
    for action, token, irreversible in cases:
        parent = bound.proof(action, irreversible=irreversible)
        contexts = [
            {}, {"field_proof": parent}, {"field_proof": parent},
            {"field_proof": bound.proof(action, key=Ed25519PrivateKey.generate())},
            {"field_proof": bound.proof("something else")},
            {"field_proof": bound.proof(action, ts=int(bound.clock.now) - 999)},
            {"field_proof": "junk"},
            {"field_proof": parent, "field_proof_parent_action": action,
             "field_proof_countersignature": bound.counter(parent, action)},
            {"field_proof_countersignature": "junk"},
        ]
        bound.engine.proof = None
        without = _comparable(bound.send(action, token=token, irreversible=irreversible))
        bound.engine.proof = bound.recorder
        for context in contexts:
            got = bound.send(action, context, token=token, irreversible=irreversible)
            assert _comparable(got) == without, (action, token, context)
            assert "field_proof" not in json.dumps(got)
    seen = {k for k, n in bound.engine.proof_counts().items() if n}
    assert {"absent", "valid", "replayed", "wrong_key", "bad_signature", "stale", "malformed", "derived_unproven",
            "not_evaluated"} <= seen


def test_a_fault_while_judging_is_recorded_and_changes_nothing(bound, monkeypatch):
    good = bound.send(context={"field_proof": bound.proof()})

    def broken(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(hp, "judge", broken)
    assert bound.direct(bound.proof()) == "error"
    assert _comparable(bound.send(context={"field_proof": "x"})) == _comparable(good)


def test_an_unusable_holder_in_the_answer_is_an_error():
    recorder, _ = _recorder()
    assert recorder.evaluate(holder=7, agent_id=AGENT_ID, token_id="t", action=PARENT, irreversible=False,
                             context={}) == "error"


@pytest.mark.parametrize("mode", [SentinelMode.ENFORCE, SentinelMode.LOG_ONLY])
def test_every_kind_of_verdict_row_carries_the_outcome(bound, mode):
    bound.engine.mode = mode
    for action in (PARENT, "transfer funds", "send invoice email"):
        assert bound.direct(bound.proof(action), action=action) == "valid"
    kinds = {e["event_type"] for e in bound.rows() if e["event_type"].startswith("conformance.")}
    prefix = "conformance." if mode is SentinelMode.ENFORCE else "conformance.shadow_"
    assert {prefix + "block", prefix + "escalate", "conformance.allow"} <= kinds


def test_nothing_shown_is_repeated_in_a_row_a_verdict_or_health(bound):
    proof = bound.proof()
    counter = bound.counter(proof)
    verdicts = [bound.send(context={"field_proof": proof}),
                bound.send(TOOL, {"field_proof": proof, "field_proof_parent_action": PARENT,
                                  "field_proof_countersignature": counter})]
    parsed = hp.parse(proof)
    shown = [bound.token, proof, counter, parsed.nonce, _thumb(bound.key), _thumb(bound.gateway),
             hp.token_ref(bound.token)]
    rows = [e for e in bound.rows() if e["event_type"].startswith(("conformance.", "sentinel."))]
    assert [e["payload"]["field_proof"] for e in rows] == ["valid", "derived_valid"]
    text = json.dumps([rows, verdicts, bound.stack.sentinel.get("/health").json()])
    for value in shown:
        assert value not in text


def test_health_counts_each_outcome(bound):
    bound.direct(bound.proof())
    bound.outcome()
    bound.outcome(token=None)
    health = bound.stack.sentinel.get("/health").json()["proof"]
    assert health["mode"] == "log" and set(health["outcomes"]) == set(rec.OUTCOMES)
    assert {k: v for k, v in health["outcomes"].items() if v} == {"valid": 1, "absent": 1, "not_evaluated": 1}


def test_off_leaves_rows_and_health_as_they_were(stack):
    stack.set_cap()
    token = stack.mint_token()
    assert stack.sentinel.app.state.engine.proof is None
    stack.check(PARENT, token)
    stack.check("transfer funds", token)
    rows = stack.ledger.get("/events", params={"limit": 1000}).json()
    assert all("field_proof" not in e["payload"] for e in rows)
    assert "proof" not in stack.sentinel.get("/health").json()


@pytest.mark.parametrize("value", [None, "", "  ", "off", "OFF"])
def test_the_switch_is_off_unless_set_to_log(monkeypatch, value):
    monkeypatch.delenv(rec.ENV_MODE, raising=False)
    if value is not None:
        monkeypatch.setenv(rec.ENV_MODE, value)
    monkeypatch.setenv(rec.ENV_INTERMEDIARIES, "not a thumbprint")
    assert rec.resolve_proof_recorder() is None
    assert create_app().state.engine.proof is None


def test_log_reads_the_listed_intermediaries(monkeypatch):
    first, second = _thumb(Ed25519PrivateKey.generate()), _thumb(Ed25519PrivateKey.generate())
    monkeypatch.setenv(rec.ENV_MODE, " Log ")
    monkeypatch.setenv(rec.ENV_INTERMEDIARIES, f" {first}, {second}\n")
    app = create_app()
    assert app.state.engine.proof.intermediaries == {first, second}
    assert TestClient(app).get("/health").json()["proof"]["mode"] == "log"
    monkeypatch.delenv(rec.ENV_INTERMEDIARIES)
    assert rec.resolve_proof_recorder().intermediaries == frozenset()


@pytest.mark.parametrize("mode,listed", [("enforce", ""), ("1", ""), ("on", ""), ("log", "secret-looking-value"),
                                         ("log", "A" * 42 + "B")])
def test_any_other_setting_refuses_to_start_without_repeating_it(monkeypatch, mode, listed):
    monkeypatch.setenv(rec.ENV_MODE, mode)
    monkeypatch.setenv(rec.ENV_INTERMEDIARIES, listed)
    with pytest.raises(rec.InvalidProofSetting) as caught:
        create_app()
    text = str(caught.value)
    assert (listed == "" or listed not in text) and f"'{mode}'" not in text
