"""store._operator_fields: a vendored copy without field_core.operator_auth works while operator auth is off and fails
closed when it is on; place_hold computes the fields BEFORE it writes the hold marker (C-W7-13 red-team follow-up)."""

from __future__ import annotations

import sys

import pytest

from field_core.signing import generate_keypair
from sealed_ledger import store as store_mod
from sealed_ledger.store import LedgerStore

OPERATOR_KEYS = ("operator_id_authenticated", "operator_claimed", "operator_key_fp")


@pytest.fixture(autouse=True)
def _flags_off(monkeypatch):
    monkeypatch.delenv("FIELD_OPERATOR_REQUIRE", raising=False)
    monkeypatch.delenv("FIELD_OPERATOR_REGISTRY", raising=False)


@pytest.fixture
def module_absent(monkeypatch):
    """None in sys.modules makes `from field_core.operator_auth import ...` raise ImportError, as an absent module does."""
    monkeypatch.setitem(sys.modules, "field_core.operator_auth", None)


def _ledger(tmp_path, n=2):
    s = LedgerStore(tmp_path / "events.jsonl")
    for i in range(n):
        s.append(f"test.event.{i}", {"i": i})
    return s


def test_module_present_and_auth_off_gives_empty_fields():
    assert store_mod._operator_fields() == {}


@pytest.mark.parametrize("value", ["", "0", "false", "no", "off", "OFF", "  "])
def test_module_absent_and_both_flags_off_gives_empty_fields(module_absent, monkeypatch, value):
    monkeypatch.setenv("FIELD_OPERATOR_REQUIRE", value)
    monkeypatch.setenv("FIELD_OPERATOR_REGISTRY", value)
    assert store_mod._operator_fields() == {}


@pytest.mark.parametrize("name,value", [
    ("FIELD_OPERATOR_REQUIRE", "1"), ("FIELD_OPERATOR_REQUIRE", "true"), ("FIELD_OPERATOR_REQUIRE", "enforce"),
    ("FIELD_OPERATOR_REGISTRY", "operators.yaml"),
])
def test_module_absent_and_a_flag_on_raises(module_absent, monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(ImportError, match="operator auth is enabled"):
        store_mod._operator_fields()


def test_place_hold_with_the_module_absent_and_auth_on_writes_nothing(tmp_path, module_absent, monkeypatch):
    s = _ledger(tmp_path)
    before = s.verify().length
    monkeypatch.setenv("FIELD_OPERATOR_REQUIRE", "1")
    with pytest.raises(ImportError):
        s.place_hold(by="a", reason="b")
    assert not s.hold_path.exists()
    assert s.hold_status() is None
    assert s.verify().length == before


def test_place_hold_with_the_module_absent_and_auth_off_works_and_the_event_has_no_operator_fields(tmp_path, module_absent):
    s = _ledger(tmp_path)
    s.place_hold(by="a", reason="b")
    ev = s.events()[-1]
    assert ev.event_type == "ledger.legal_hold.placed"
    assert not any(k in ev.payload for k in OPERATOR_KEYS) and not any(k.startswith("operator") for k in ev.payload)
    assert s.verify().ok


def test_release_hold_with_the_module_absent_and_auth_on_leaves_the_hold_and_adds_no_event(tmp_path, monkeypatch):
    s = _ledger(tmp_path)
    s.place_hold(by="a", reason="b")
    length = s.verify().length
    with monkeypatch.context() as m:
        m.setitem(sys.modules, "field_core.operator_auth", None)
        m.setenv("FIELD_OPERATOR_REQUIRE", "1")
        with pytest.raises(ImportError):
            s.release_hold(by="a")
    assert s.hold_path.exists()
    assert s.verify().length == length


def test_release_hold_with_the_module_absent_and_auth_off_works(tmp_path, monkeypatch):
    s = _ledger(tmp_path)
    s.place_hold(by="a", reason="b")
    with monkeypatch.context() as m:
        m.setitem(sys.modules, "field_core.operator_auth", None)
        s.release_hold(by="a")
    ev = s.events()[-1]
    assert ev.event_type == "ledger.legal_hold.released"
    assert not any(k.startswith("operator") for k in ev.payload)
    assert not s.hold_path.exists()


def test_rotate_with_the_module_absent_and_auth_on_renames_and_journals_nothing(tmp_path, module_absent, monkeypatch):
    s = _ledger(tmp_path, 3)
    priv, _ = generate_keypair()
    before = sorted(p.name for p in tmp_path.iterdir())
    monkeypatch.setenv("FIELD_OPERATOR_REQUIRE", "1")
    with pytest.raises(ImportError):
        s.rotate(private_key_pem=priv, operator="op", reason="r")
    assert sorted(p.name for p in tmp_path.iterdir()) == before
    assert s.verify().ok and s.verify().length == 3


def test_rotate_with_the_module_absent_and_auth_off_writes_a_rotation_event_with_no_operator_fields(tmp_path, module_absent):
    s = _ledger(tmp_path, 3)
    priv, _ = generate_keypair()
    res = s.rotate(private_key_pem=priv, operator="op", reason="r")
    assert not any(k.startswith("operator_") for k in res.rotation_event.payload)
    assert s.verify().ok
