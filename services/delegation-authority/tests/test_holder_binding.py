"""A token can be bound at mint to the key that will hold it.

The binding lives in a side table (``token_holders``). No token answer changes;
only ``/introspect`` carries ``holder``, and only for a bound token. A mint that
names no holder takes the one written last for that agent; ``none`` ends it.
With no mint ever naming a holder, every answer and ledger event is as before.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone

import pytest

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from delegation_authority.api import HOLDER_CHANGED_DETAIL
from delegation_authority.store import HolderChangedError, MintHolder, TokenStore
from field_core import operator_auth as oa
from field_core.delegation import DelegationToken, IntrospectionResult, TokenStatus
from field_core.holder_proof import WEAK_THUMBPRINTS, thumbprint
# Sibling-module imports (not ``tests.``): CI also runs this directory from the repo root.
from test_d1e_token_ceiling import PRE_D1E_INSERT, PRE_D1E_TOKEN_KEYS, _pre_d1e_row
from test_doa_roster import AGENT_ID, GRANTOR, Spine, write_manifest

#: /introspect's keys for a known token before this change
INTROSPECT_KEYS = {"token_id", "active", "status", "agent_id", "scope", "expires_at", "reason",
                   "issued_at", "max_spend_usd"}
#: the delegation.mint event's own payload keys before this change
MINT_PAYLOAD_KEYS = {"token_id", "granted_by", "scope", "expires_at", "doa_checked", "doa_row"}


def _holder() -> str:
    return thumbprint(Ed25519PrivateKey.generate().public_key().public_bytes_raw())


@pytest.fixture(autouse=True)
def _quiet_env(monkeypatch):
    for name in ("FIELD_DOA_ROSTER", oa.ENV_REGISTRY, oa.ENV_REQUIRE, oa.ENV_OPERATOR, oa.ENV_OPERATOR_KEY):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture()
def spine(tmp_path):
    return Spine(tmp_path, write_manifest(tmp_path))


def _store(spine) -> TokenStore:
    return spine.delegation.app.state.store


def _introspect(spine, token_id):
    return spine.delegation.post("/introspect", json={"token_id": token_id}).json()


def _rows(spine):
    conn = sqlite3.connect(_store(spine).path)
    try:
        return conn.execute("SELECT token_id, holder FROM token_holders ORDER BY seq").fetchall()
    finally:
        conn.close()


def _mint(spine, **body):
    r = spine.mint(**body)
    assert r.status_code == 201, r.text
    return r.json()["token_id"]


def _payload(spine, token_id):
    (event,) = [e for e in spine.mint_events() if e["payload"]["token_id"] == token_id]
    return event["payload"]


def test_a_bound_token_answers_as_before_except_at_introspect(spine):
    holder = _holder()
    r = spine.mint(holder=holder)
    assert r.status_code == 201, r.text
    token_id = r.json()["token_id"]
    answers = [r.json(), spine.delegation.get(f"/tokens/{token_id}").json(),
               spine.delegation.get("/tokens").json()[0]]
    oauth = spine.delegation.post("/oauth/introspect", data={"token": token_id}).json()
    intro = _introspect(spine, token_id)
    revoked = spine.delegation.post(f"/tokens/{token_id}/revoke").json()
    for answer in answers + [revoked]:
        assert set(answer) == PRE_D1E_TOKEN_KEYS
        assert holder not in json.dumps(answer)
    assert set(oauth) == {"active", "scope", "scope_list", "exp", "iat", "sub", "client_id", "token_type"}
    assert holder not in json.dumps(oauth)
    assert set(intro) == INTROSPECT_KEYS | {"holder"} and intro["holder"] == holder
    after = _introspect(spine, token_id)
    assert after["active"] is False and after["holder"] == holder, "revoke changes no binding"
    assert _rows(spine) == [(token_id, holder)]
    assert _payload(spine, token_id)["holder"] == holder


def test_with_no_holder_ever_named_nothing_differs(spine):
    first, second = _mint(spine), _mint(spine)
    for token_id in (first, second):
        assert set(_introspect(spine, token_id)) == INTROSPECT_KEYS
        payload = _payload(spine, token_id)
        assert MINT_PAYLOAD_KEYS <= set(payload) and "holder" not in payload
    assert set(_introspect(spine, "no-such-token")) == INTROSPECT_KEYS
    assert _rows(spine) == []


def test_a_mint_that_names_no_holder_takes_the_agents_binding(spine):
    holder = _holder()
    first = _mint(spine, holder=holder)
    spine.delegation.post(f"/tokens/{first}/revoke")
    # the exact bodies a renewal sends: agent, grantor, scope and one expiry form
    by_ttl = _mint(spine)
    when = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
    r = spine.delegation.post("/tokens", json={"agent_id": AGENT_ID, "granted_by": GRANTOR,
                                               "scope": ["read timesheets"], "expires_at": when})
    assert r.status_code == 201, r.text
    for token_id in (by_ttl, r.json()["token_id"]):
        assert _introspect(spine, token_id)["holder"] == holder
        assert _payload(spine, token_id)["holder"] == holder
    assert [h for _, h in _rows(spine)] == [holder] * 3


def test_an_explicit_null_is_a_mint_that_names_no_holder(spine):
    holder = _holder()
    _mint(spine, holder=holder)
    assert _introspect(spine, _mint(spine, holder=None))["holder"] == holder


def test_none_ends_the_binding(spine):
    holder = _holder()
    bound = _mint(spine, holder=holder)
    ended = _mint(spine, holder="none")
    later = _mint(spine)
    assert "holder" not in _introspect(spine, ended) and "holder" not in _introspect(spine, later)
    assert _introspect(spine, bound)["holder"] == holder, "an issued token keeps its binding"
    assert _payload(spine, ended)["holder"] == "none"
    assert "holder" not in _payload(spine, later)
    assert _rows(spine) == [(bound, holder), (ended, "none")]


def test_a_new_holder_replaces_the_binding_for_later_mints_only(spine):
    first_key, second_key = _holder(), _holder()
    old = _mint(spine, holder=first_key)
    new = _mint(spine, holder=second_key)
    assert _introspect(spine, _mint(spine))["holder"] == second_key
    assert _introspect(spine, old)["holder"] == first_key
    assert _introspect(spine, new)["holder"] == second_key


def test_one_agents_binding_is_not_anothers(spine):
    r = spine.registry.post("/agents", json={"agent_id": "other-agent", "name": "Other", "owner": GRANTOR,
                                             "domain": "finance"})
    assert r.status_code == 201, r.text
    _mint(spine, holder=_holder())
    other = _mint(spine, agent_id="other-agent")
    assert "holder" not in _introspect(spine, other)
    assert "holder" not in _payload(spine, other)


@pytest.mark.parametrize("bad", [
    "", "None", "NONE", "none ", "A" * 42, "A" * 44, "A" * 42 + "=", "A" * 42 + "+", "A" * 42 + "B",
    "A" * 43 + "\n", "none\n", 7, ["none"], {"holder": "none"},
])
def test_a_holder_of_another_form_is_refused_and_nothing_is_written(spine, bad):
    r = spine.mint(holder=bad)
    assert r.status_code == 422, r.text
    assert spine.delegation.get("/tokens").json() == [] and spine.mint_events() == [] and _rows(spine) == []


@pytest.mark.parametrize("weak", sorted(WEAK_THUMBPRINTS))
def test_a_weak_keys_thumbprint_is_refused_and_nothing_is_written(spine, weak):
    r = spine.mint(holder=weak)
    assert r.status_code == 422, r.text
    assert weak not in r.text
    assert spine.delegation.get("/tokens").json() == [] and spine.mint_events() == [] and _rows(spine) == []


def test_every_thumbprint_is_an_accepted_holder(spine):
    for _ in range(64):
        holder = _holder()
        assert _introspect(spine, _mint(spine, holder=holder))["holder"] == holder


class _Between:
    """The real ledger client, running ``then`` once after the append: another mint landing between this mint's read of
    the binding and its write."""

    def __init__(self, real, then):
        self.real, self.then = real, then

    def append(self, *args, **kwargs):
        result = self.real.append(*args, **kwargs)
        then, self.then = self.then, None
        if then is not None:
            then()
        return result

    def __getattr__(self, name):
        return getattr(self.real, name)


@pytest.mark.parametrize("bound_before", [False, True])
def test_a_mint_overtaken_by_a_rebinding_stores_nothing(spine, bound_before):
    if bound_before:
        _mint(spine, holder=_holder())
    winner = _holder()
    app = spine.delegation.app
    real = app.state.ledger
    app.state.ledger = _Between(real, lambda: _mint(spine, holder=winner))
    before = len(spine.delegation.get("/tokens").json())
    r = spine.mint()
    app.state.ledger = real
    assert r.status_code == 409, r.text
    assert r.json()["detail"] == HOLDER_CHANGED_DETAIL
    assert len(spine.delegation.get("/tokens").json()) == before + 1, "only the other mint's token"
    assert _introspect(spine, _mint(spine))["holder"] == winner


def _token(**kw) -> DelegationToken:
    now = datetime.now(timezone.utc)
    base = dict(agent_id=AGENT_ID, granted_by=GRANTOR, scope=["read timesheets"],
                issued_at=now, expires_at=now + timedelta(hours=1))
    base.update(kw)
    return DelegationToken(**base)


def test_the_binding_written_last_wins_whatever_the_issue_times_say(tmp_path):
    store = TokenStore(tmp_path / "tokens.sqlite3")
    older, newer = _holder(), _holder()
    now = datetime.now(timezone.utc)
    try:
        store.save(_token(issued_at=now), MintHolder(older, older))
        store.save(_token(issued_at=now - timedelta(minutes=5)), MintHolder(newer, newer))
        assert store.next_holder(AGENT_ID) == newer
    finally:
        store.close()


def test_a_refused_save_leaves_no_row_of_any_kind(tmp_path):
    store = TokenStore(tmp_path / "tokens.sqlite3")
    holder = _holder()
    try:
        store.save(_token(), MintHolder(holder, holder))
        with pytest.raises(HolderChangedError):
            store.save(_token(max_spend_usd=1.0), MintHolder(None, None))
        assert store.count() == 1 and [t.max_spend_usd for t in store.list()] == [None]
    finally:
        store.close()


def test_a_later_save_never_adds_or_changes_a_binding(tmp_path):
    store = TokenStore(tmp_path / "tokens.sqlite3")
    holder, other = _holder(), _holder()
    try:
        unbound = store.save(_token())
        bound = store.save(_token(), MintHolder(holder, holder))
        for token in (unbound, bound):
            store.save(token)
            store.save_revoked(token.revoke())
        store.save(bound, MintHolder(other, other))
        assert store.holder_of(unbound.token_id) is None
        assert store.holder_of(bound.token_id) == holder
    finally:
        store.close()


def test_concurrent_mints_leave_no_unbound_token_after_a_binding(tmp_path):
    store = TokenStore(tmp_path / "tokens.sqlite3")
    keys = [_holder() for _ in range(3)]
    store.save(_token(), MintHolder(keys[0], keys[0]))
    failures: list[BaseException] = []

    def mint(requested):
        try:
            for _ in range(25):
                while True:
                    recorded = store.next_holder(AGENT_ID, requested)
                    try:
                        store.save(_token(), MintHolder(requested, recorded))
                        break
                    except HolderChangedError:
                        continue
        except BaseException as exc:  # noqa: BLE001 - reported on the main thread
            failures.append(exc)

    threads = [threading.Thread(target=mint, args=(r,)) for r in (None, None, None, keys[1], keys[2])]
    try:
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        assert not failures and not any(t.is_alive() for t in threads)
        assert store.count() == 126
        assert {store.holder_of(t.token_id) for t in store.list()} <= set(keys)
    finally:
        store.close()


def test_an_older_store_opens_and_inheritance_resumes_after_an_older_writer(tmp_path):
    path = tmp_path / "tokens.sqlite3"
    store = TokenStore(path)
    holder = _holder()
    bound = store.save(_token(), MintHolder(holder, holder))
    store.close()
    legacy = _token()
    conn = sqlite3.connect(path)
    with conn:  # an older image: it writes the token and knows no side table
        conn.execute(PRE_D1E_INSERT, _pre_d1e_row(legacy))
    conn.close()
    store = TokenStore(path)
    try:
        assert store.holder_of(legacy.token_id) is None
        assert store.holder_of(bound.token_id) == holder
        assert store.next_holder(AGENT_ID) == holder
    finally:
        store.close()


def test_the_introspection_model_carries_holder_only_when_set():
    plain = IntrospectionResult(token_id="t", active=True, status=TokenStatus.ACTIVE)
    assert "holder" not in plain.model_dump() and "holder" not in plain.model_dump_json()
    bound = plain.model_copy(update={"holder": "x"})
    assert bound.model_dump()["holder"] == "x"
    assert IntrospectionResult.model_validate(bound.model_dump(mode="json")).holder == "x"
    assert "holder" not in DelegationToken.model_fields


KEY_ADMIN = "fok_admin_holder_test"
KEY_KILL = "fok_kill_holder_test"
KEY_DSVC = "fok_dsvc_holder_test"


def test_binding_or_ending_needs_the_guarded_mint(tmp_path, monkeypatch):
    rows = [
        {"operator_id": "admin", "key_sha256": oa.key_sha256(KEY_ADMIN), "status": "active", "scopes": ["*"]},
        {"operator_id": "killer", "key_sha256": oa.key_sha256(KEY_KILL), "status": "active", "scopes": ["kill"]},
        {"operator_id": "dsvc", "key_sha256": oa.key_sha256(KEY_DSVC), "status": "active",
         "scopes": ["ledger_attribute"], "event_prefixes": ["delegation."]},
    ]
    registry = tmp_path / "operators.json"
    registry.write_text(json.dumps(rows), encoding="utf-8")
    # the stack is built, and the agent registered, before operator mode is armed: the mint is what is under test
    spine = Spine(tmp_path, write_manifest(tmp_path))
    monkeypatch.setenv(oa.ENV_REGISTRY, str(registry))
    monkeypatch.setenv(oa.ENV_REQUIRE, "1")
    spine.ledger.headers.update({oa.HEADER_OPERATOR: "dsvc", oa.HEADER_KEY: KEY_DSVC})

    def post(holder, headers):
        body = {"agent_id": AGENT_ID, "granted_by": "admin", "scope": ["x"], "ttl_seconds": 60, "holder": holder}
        return spine.delegation.post("/tokens", json=body, headers=headers)

    for holder in (_holder(), "none"):
        assert post(holder, {}).status_code == 401
        assert post(holder, {oa.HEADER_OPERATOR: "killer", oa.HEADER_KEY: KEY_KILL}).status_code == 403
    assert _rows(spine) == []
    good = _holder()
    r = post(good, {oa.HEADER_OPERATOR: "admin", oa.HEADER_KEY: KEY_ADMIN})
    assert r.status_code == 201, r.text
    assert [h for _, h in _rows(spine)] == [good]
