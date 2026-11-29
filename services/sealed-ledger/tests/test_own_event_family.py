"""POST /events accepts none of the ledger's own ``ledger.*`` event types; the ledger still writes them itself."""

from __future__ import annotations

import json
import time

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from field_core import operator_auth as oa
from sealed_ledger.api import ANCHOR_KEY_ENV, create_app
from sealed_ledger.store import RETENTION_EVENT_TYPE, ROTATION_EVENT_TYPE, LedgerStore

KEY = "fok_all-key-0123456789abcdef"
OWN = [ROTATION_EVENT_TYPE, RETENTION_EVENT_TYPE, "ledger.legal_hold.placed", "ledger.legal_hold.released",
       "ledger.anything.else", "ledger.x"]
MODES = ["off", "log-only", "enforce"]


@pytest.fixture(autouse=True)
def _clean_flags(monkeypatch):
    for n in (oa.ENV_REGISTRY, oa.ENV_REQUIRE, oa.ENV_OPERATOR, oa.ENV_OPERATOR_KEY):
        monkeypatch.delenv(n, raising=False)


def arm(mode, tmp_path, monkeypatch):
    """Sets the ledger's operator mode; returns the headers of the widest identity a caller can hold."""
    if mode == "off":
        return {}
    rows = [{"operator_id": "don", "key_sha256": oa.key_sha256(KEY), "status": "active",
             "scopes": ["*", "ledger_attribute", "bypass_operator_list"], "event_prefixes": ["ledger."]}]
    registry = tmp_path / "operators.json"
    registry.write_text(json.dumps(rows), encoding="utf-8")
    monkeypatch.setenv(oa.ENV_REGISTRY, str(registry))
    if mode == "enforce":
        monkeypatch.setenv(oa.ENV_REQUIRE, "1")
    assert oa.mode() == mode
    return {oa.HEADER_OPERATOR: "don", oa.HEADER_KEY: KEY}


@pytest.fixture()
def client(tmp_path):
    return TestClient(create_app(store=LedgerStore(tmp_path / "e.jsonl")))


def throwaway_anchor_key(tmp_path, monkeypatch):
    pem = Ed25519PrivateKey.generate().private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    path = tmp_path / "anchor.pem"
    path.write_bytes(pem)
    monkeypatch.setenv(ANCHOR_KEY_ENV, str(path))


def of_type(client, event_type):
    return client.get("/events", params={"event_type": event_type}).json()


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("event_type", OWN)
def test_a_caller_cannot_post_a_ledger_event(client, tmp_path, monkeypatch, mode, event_type):
    headers = arm(mode, tmp_path, monkeypatch)
    assert client.post("/events", json={"event_type": "x.before", "payload": {}}).status_code == 201
    for sent in (headers, {}):
        answer = client.post("/events", json={"event_type": event_type, "payload": {"segment": 1}}, headers=sent)
        assert answer.status_code == 403, answer.text
        assert answer.json() == {"detail": oa.FORBIDDEN_DETAIL}
    assert of_type(client, event_type) == []
    assert len(of_type(client, "x.before")) == 1
    assert client.get("/verify").json()["ok"] is True


def test_under_enforcement_the_refusal_is_ledgered(client, tmp_path, monkeypatch):
    headers = arm("enforce", tmp_path, monkeypatch)
    answer = client.post("/events", json={"event_type": RETENTION_EVENT_TYPE, "payload": {}}, headers=headers)
    assert answer.status_code == 403
    found = []
    for _ in range(200):                                       # the record is written on its own thread
        found = of_type(client, "operator.refused")
        if found:
            break
        time.sleep(0.05)
    assert len(found) == 1
    payload = found[0]["payload"]
    assert payload["action"] == "append_event" and payload["event_type_refused"] == RETENTION_EVENT_TYPE
    assert payload["status"] == 403 and payload["self_reported"] is True
    assert client.get("/verify").json()["ok"] is True


@pytest.mark.parametrize("mode", MODES)
def test_the_ledger_still_writes_its_own_events(client, tmp_path, monkeypatch, mode):
    headers = arm(mode, tmp_path, monkeypatch)
    throwaway_anchor_key(tmp_path, monkeypatch)
    assert client.post("/events", json={"event_type": "x.before", "payload": {}}).status_code == 201
    assert client.post("/hold", json={"by": "Don", "reason": "r"}, headers=headers).status_code == 201
    assert client.post("/hold/release", json={"by": "Don"}, headers=headers).status_code == 200
    answer = client.post("/rotate", json={"operator": "Don", "reason": "r"}, headers=headers)
    assert answer.status_code in (200, 201), answer.text
    for event_type in ("ledger.legal_hold.placed", "ledger.legal_hold.released", ROTATION_EVENT_TYPE):
        assert len(of_type(client, event_type)) == 1, event_type
    assert client.get("/verify").json()["ok"] is True


@pytest.mark.parametrize("event_type", ["ledger", "ledgers.opened", "x.ledger.rotated", "ledger_note.added"])
def test_only_the_family_is_refused(client, event_type):
    assert client.post("/events", json={"event_type": event_type, "payload": {}}).status_code == 201


@pytest.mark.parametrize("spelling", ["LEDGER.segment.rotated", " ledger.segment.rotated",
                                      "ledger\u2024segment.rotated", "\u200bledger.segment.rotated"])
def test_other_spellings_are_refused_by_the_policy(spelling):
    with pytest.raises(oa.OperatorRefused) as caught:
        oa.admit_ledger_event(spelling, {}, {})
    assert caught.value.status == 403
