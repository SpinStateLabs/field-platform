"""Purge of archived segments (shared sandbox only) and the signed close-out record that keeps anchors verifiable."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from field_core.signing import generate_keypair
from ledger_c2_support import KEY_PRIV, KEY_PUB, three_segments
from sealed_ledger import witness
from sealed_ledger.anchors import verify_anchors, write_anchor
from sealed_ledger.api import create_app
from sealed_ledger.cli import app as cli_app
from sealed_ledger.retention import SANDBOX_APP, purge_refusal
from sealed_ledger.store import (
    ArchiveRefused,
    LedgerStore,
    LegalHoldActive,
    NoAnchorKey,
    closeout_path_for,
)

FUTURE = datetime.now(timezone.utc) + timedelta(days=3650)   # every closed segment is "old"
OTHER_PRIV, OTHER_PUB = generate_keypair()


def _ledger(tmp_path):
    """Three segments (0..3, 4..7, open 8..10); anchors taken in the middle of segment 1 are kept off to the side."""
    data = tmp_path / "data"
    store, path, hashes = three_segments(data / "ledger")
    return data, store, path, hashes


def _apply(store, data, **kw):
    return store.archive_closed_segments(
        older_than_days=kw.pop("days", 1), archive_dir=data / "ledger-archive", operator="ops",
        data_dir=data, now=kw.pop("now", FUTURE))


def _purge(store, **kw):
    return store.purge_archived_segments(
        older_than_days=kw.pop("days", 1), operator="ops", private_key_pem=kw.pop("key", KEY_PRIV),
        old_public_keys=kw.pop("old_keys", ()), now=kw.pop("now", FUTURE))


def _anchors(tmp_path, hashes, *positions):
    """An anchors file naming (position, hash) pairs, unsigned lines signed by the anchor key."""
    out = tmp_path / "anchors.jsonl"
    from field_core.signing import sign_manifest
    from sealed_ledger.anchors import AnchorRecord, append_anchor_line, signed_view

    for position in positions:
        record = AnchorRecord(anchored_at="2026-01-01T00:00:00+00:00", chain_length=position,
                              head_hash=hashes[position - 1])
        record.signature = sign_manifest(signed_view(record), KEY_PRIV)
        append_anchor_line(out, record)
    return out


def _files(data):
    return sorted(p.name for p in (data / "ledger-archive").glob("events-*.jsonl"))


def test_without_a_closeout_record_an_archived_anchor_still_fails(tmp_path):
    data, store, _, hashes = _ledger(tmp_path)
    anchors = _anchors(tmp_path, hashes, 2)
    _apply(store, data)
    result = verify_anchors(store, anchors, public_key_pem=KEY_PUB)
    assert not result.ok and "there is no close-out record" in result.first_failure


def test_anchors_verify_after_archive_and_after_purge(tmp_path):
    data, store, path, hashes = _ledger(tmp_path)
    anchors = _anchors(tmp_path, hashes, 2, 4, 6, 8, 9)
    _apply(store, data)
    assert store.write_closeouts(KEY_PRIV) == [1, 2]
    assert store.write_closeouts(KEY_PRIV) == []                      # never rewritten
    assert verify_anchors(LedgerStore(path), anchors, public_key_pem=KEY_PUB).ok
    result = _purge(store)
    assert result["purged_segments"] == [1, 2] and _files(data) == []
    fresh = LedgerStore(path)
    assert fresh.verify().ok
    checked = verify_anchors(fresh, anchors, public_key_pem=KEY_PUB, min_anchors=5)
    assert checked.ok and checked.signatures_checked == 5
    types = [e.event_type for e in fresh.events()]
    assert types.index("ledger.retention.purge") < types.index("ledger.retention.purged")
    assert _purge(store) == {"purged_segments": [], "unproven_segments": [], "intent_event_hash": None,
                             "purged_event_hash": None}


def test_a_closeout_is_accepted_only_with_the_right_key_and_the_right_hash(tmp_path):
    data, store, path, hashes = _ledger(tmp_path)
    _apply(store, data)
    store.write_closeouts(KEY_PRIV)
    good = _anchors(tmp_path, hashes, 2)
    assert not verify_anchors(store, good).ok                                             # no public key
    assert not verify_anchors(store, good, public_key_pem=KEY_PUB,
                              closeout_public_key_pem=OTHER_PUB).ok                       # another key
    wrong = list(hashes)
    wrong[1] = wrong[2]
    (tmp_path / "w").mkdir()
    result = verify_anchors(store, _anchors(tmp_path / "w", wrong, 2), public_key_pem=KEY_PUB)
    assert not result.ok and "REWRITTEN" in result.first_failure


@pytest.mark.parametrize("change", ["hash", "head", "sha", "number", "short", "signature", "unreadable"])
def test_an_edited_closeout_is_refused(tmp_path, change):
    data, store, path, hashes = _ledger(tmp_path)
    anchors = _anchors(tmp_path, hashes, 2)
    _apply(store, data)
    store.write_closeouts(KEY_PRIV)
    target = closeout_path_for(path, 1)
    record = json.loads(target.read_text(encoding="utf-8"))
    if change == "hash":
        record["hashes"][1] = record["hashes"][2]
    elif change == "head":
        record["head_hash"] = "0" * 64
    elif change == "sha":
        record["sha256"] = "0" * 64
    elif change == "number":
        record["n"] = 2
    elif change == "short":
        record["hashes"] = record["hashes"][:2]
    elif change == "signature":
        record["signature"] = "AAAA"
    target.write_text("{" if change == "unreadable" else json.dumps(record), encoding="utf-8")
    assert not verify_anchors(store, anchors, public_key_pem=KEY_PUB).ok
    with pytest.raises(ArchiveRefused):
        _purge(store)
    assert len(_files(data)) == 2


def test_a_correctly_signed_record_for_the_wrong_segment_is_refused(tmp_path):
    from field_core.signing import sign_manifest

    data, store, path, hashes = _ledger(tmp_path)
    _apply(store, data)
    store.write_closeouts(KEY_PRIV)
    record = json.loads(closeout_path_for(path, 1).read_text(encoding="utf-8"))
    record.pop("signature")
    record["start_index"] = 1
    record["signature"] = sign_manifest(record, KEY_PRIV)
    closeout_path_for(path, 1).write_text(json.dumps(record), encoding="utf-8")
    result = verify_anchors(store, _anchors(tmp_path, hashes, 2), public_key_pem=KEY_PUB)
    assert not result.ok and "does not match the journal" in result.first_failure


def test_witness_anchors_verify_after_purge_only_with_the_closeout_key(tmp_path):
    data, store, path, hashes = _ledger(tmp_path)
    _apply(store, data)
    _purge(store)
    event = {"event_type": "anchor.remote", "hash": "e" * 64, "ts": "t",
             "payload": {"estate": "fly", "length": 3, "head_hash": hashes[2]}}
    snap = LedgerStore(path).snapshot()
    assert not witness.verify_witness(snap, [event], "fly").ok
    assert witness.verify_witness(snap, [event], "fly", closeout_public_key_pem=KEY_PUB).ok
    bad = {**event, "payload": {**event["payload"], "head_hash": hashes[3]}}
    assert not witness.verify_witness(snap, [bad], "fly", closeout_public_key_pem=KEY_PUB).ok


def test_only_old_segments_are_purged(tmp_path):
    data, store, _, _ = _ledger(tmp_path)
    _apply(store, data)
    assert _purge(store, days=16, now=datetime.now(timezone.utc))["purged_segments"] == []
    assert len(_files(data)) == 2


def test_days_zero_clears_every_archived_segment(tmp_path):
    data, store, path, _ = _ledger(tmp_path)
    _apply(store, data, days=0, now=datetime.now(timezone.utc) + timedelta(seconds=2))
    assert _purge(store, days=0, now=datetime.now(timezone.utc) + timedelta(seconds=2))["purged_segments"] == [1, 2]
    assert _files(data) == [] and LedgerStore(path).verify().ok


def test_a_legal_hold_refuses_and_deletes_nothing(tmp_path):
    data, store, _, _ = _ledger(tmp_path)
    _apply(store, data)
    store.place_hold(by="counsel", reason="hold")
    with pytest.raises(LegalHoldActive):
        _purge(store)
    assert len(_files(data)) == 2


@pytest.mark.parametrize("key", [None, ""])
def test_no_anchor_key_deletes_nothing(tmp_path, key):
    data, store, _, _ = _ledger(tmp_path)
    _apply(store, data)
    with pytest.raises(NoAnchorKey):
        _purge(store, key=key)
    assert len(_files(data)) == 2


def test_an_altered_archive_file_deletes_nothing(tmp_path):
    data, store, _, _ = _ledger(tmp_path)
    _apply(store, data)
    store.write_closeouts(KEY_PRIV)
    target = data / "ledger-archive" / _files(data)[1]
    target.write_bytes(target.read_bytes() + b"\n")
    with pytest.raises(ArchiveRefused):
        _purge(store)
    assert len(_files(data)) == 2


def test_purge_still_verifies_after_the_evidence_segment_is_itself_purged(tmp_path):
    data, store, path, _ = _ledger(tmp_path)
    _apply(store, data)
    _purge(store)
    for _ in range(2):
        store.append("x.event", {"k": 1})
        store.rotate(private_key_pem=KEY_PRIV, operator="ops", reason="again")
        _apply(store, data)
        _purge(store)
        assert LedgerStore(path).verify().ok
    assert _files(data) == []


# ------------------------------------------------------------------ the served guard


@pytest.mark.parametrize("config,app,mode,allowed", [
    (SANDBOX_APP, SANDBOX_APP, "enforce", True),
    (None, SANDBOX_APP, "enforce", False),
    (SANDBOX_APP, None, "enforce", False),                    # GB10: no platform app name
    (SANDBOX_APP, "ff-est-0123abcd", "enforce", False),       # a customer estate that copied the config
    ("ff-est-0123abcd", "ff-est-0123abcd", "enforce", False),
    (SANDBOX_APP, SANDBOX_APP, "log-only", False),
    (SANDBOX_APP, SANDBOX_APP, "off", False),
    (SANDBOX_APP + " ", SANDBOX_APP, "enforce", False),
])
def test_purge_is_for_the_sandbox_only(config, app, mode, allowed):
    environ = {k: v for k, v in (("FIELD_LEDGER_PURGE_ESTATE", config), ("FLY_APP_NAME", app)) if v is not None}
    assert (purge_refusal(environ, mode) is None) is allowed


def test_the_served_route_refuses_off_the_sandbox_and_deletes_nothing(tmp_path, monkeypatch):
    data, store, _, _ = _ledger(tmp_path)
    _apply(store, data)
    for name in ("FIELD_LEDGER_PURGE_ESTATE", "FLY_APP_NAME", "FIELD_SHARED_SECRET", "FIELD_OPERATOR_MODE"):
        monkeypatch.delenv(name, raising=False)
    response = TestClient(create_app(store=store)).post("/retention/purge", json={"days": 0, "operator": "o"})
    assert response.status_code == 403 and "not configured" in response.json()["detail"]
    assert len(_files(data)) == 2


@pytest.mark.parametrize("break_it,status", [("hold", 423), ("file", 422), ("key", 503), (None, 200)])
def test_the_served_route_on_the_sandbox_replies_with_fixed_texts(tmp_path, monkeypatch, break_it, status):
    import sealed_ledger.api as api

    data, store, _, _ = _ledger(tmp_path)
    _apply(store, data)
    for name in ("FIELD_SHARED_SECRET", "FIELD_OPERATOR_MODE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(api, "purge_refusal", lambda environ, mode: None)
    key = tmp_path / "anchor.pem"
    key.write_text(KEY_PRIV, encoding="ascii")
    monkeypatch.setenv("FIELD_LEDGER_ANCHOR_KEY", str(key))
    if break_it == "hold":
        store.place_hold(by="counsel", reason="HOLD-REASON")
    elif break_it == "file":
        target = data / "ledger-archive" / _files(data)[0]
        target.write_bytes(target.read_bytes() + b"\n")
    elif break_it == "key":
        monkeypatch.setenv("FIELD_LEDGER_ANCHOR_KEY", str(tmp_path / "absent.pem"))
    response = TestClient(create_app(store=store)).post("/retention/purge", json={"days": 0, "operator": "o"})
    assert response.status_code == status, response.text
    for hidden in ("HOLD-REASON", str(tmp_path), "events-1"):
        assert hidden not in response.text
    assert len(_files(data)) == (0 if status == 200 else 2)


def test_the_cli_verify_takes_the_closeout_key(tmp_path, monkeypatch):
    data, store, path, hashes = _ledger(tmp_path)
    anchors = _anchors(tmp_path, hashes, 2)
    _apply(store, data)
    _purge(store)
    pub = tmp_path / "anchor.pub.pem"
    pub.write_text(KEY_PUB, encoding="ascii")
    result = CliRunner().invoke(cli_app, ["verify", "--path", str(path), "--anchors", str(anchors),
                                          "--pubkey", str(pub)])
    assert result.exit_code == 0, result.output


# ------------------------------------------------------------------ the record against the file, holds, key change


def _sign_again(path, n, change):
    from field_core.signing import sign_manifest

    target = closeout_path_for(path, n)
    record = json.loads(target.read_text(encoding="utf-8"))
    record.pop("signature")
    change(record)
    record["signature"] = sign_manifest(record, KEY_PRIV)
    target.write_text(json.dumps(record, sort_keys=True) + "\n", encoding="utf-8")


@pytest.mark.parametrize("purged", [False, True])
def test_a_record_with_another_hash_does_not_verify(tmp_path, purged):
    data, store, path, hashes = _ledger(tmp_path)
    _apply(store, data)
    store.write_closeouts(KEY_PRIV)
    if purged:
        _purge(store)
    other_hashes = list(hashes)
    other_hashes[1] = "ab" * 32
    anchors = _anchors(tmp_path, other_hashes, 2)
    assert not verify_anchors(LedgerStore(path), anchors, public_key_pem=KEY_PUB).ok
    _sign_again(path, 1, lambda r: r["hashes"].__setitem__(1, "ab" * 32))
    result = verify_anchors(LedgerStore(path), anchors, public_key_pem=KEY_PUB)
    assert not result.ok, result
    LedgerStore(path).write_closeouts(KEY_PRIV)             # never names a record it cannot check against the file
    assert not verify_anchors(LedgerStore(path), anchors, public_key_pem=KEY_PUB).ok
    event = {"event_type": "anchor.remote", "hash": "e" * 64, "ts": "t",
             "payload": {"estate": "fly", "length": 2, "head_hash": "ab" * 32}}
    assert not witness.verify_witness(LedgerStore(path).snapshot(), [event], "fly", closeout_public_key_pem=KEY_PUB).ok


def test_a_second_digest_for_one_record_is_refused(tmp_path):
    # written through the store: POST /events refuses ledger.* (test below)
    import hashlib

    data, store, path, hashes = _ledger(tmp_path)
    _apply(store, data)
    _purge(store)
    other_hashes = list(hashes)
    other_hashes[1] = "ab" * 32
    anchors = _anchors(tmp_path, other_hashes, 2)
    _sign_again(path, 1, lambda r: r["hashes"].__setitem__(1, "ab" * 32))
    digest = hashlib.sha256(closeout_path_for(path, 1).read_bytes()).hexdigest()
    store.append("ledger.segment.closed_out", {"closeout_evidence": [{"n": 1, "sha256": digest}]})
    result = verify_anchors(LedgerStore(path), anchors, public_key_pem=KEY_PUB)
    assert not result.ok and "does not name exactly this" in result.first_failure


def test_a_record_that_disagrees_with_the_file_deletes_nothing(tmp_path):
    data, store, path, _ = _ledger(tmp_path)
    _apply(store, data)
    store.write_closeouts(KEY_PRIV)
    _sign_again(path, 1, lambda r: r["hashes"].__setitem__(1, "ab" * 32))
    with pytest.raises(ArchiveRefused, match="disagrees"):
        _purge(store)
    assert len(_files(data)) == 2


def test_the_record_names_survive_archiving_and_purging_the_segments_that_hold_them(tmp_path):
    data, store, path, hashes = _ledger(tmp_path)
    anchors = _anchors(tmp_path, hashes, 2, 6)
    _apply(store, data)
    _purge(store)
    for _ in range(3):
        store.append("x.event", {"k": 1})
        store.rotate(private_key_pem=KEY_PRIV, operator="ops", reason="again")
        _apply(store, data)
        _purge(store)
        assert verify_anchors(LedgerStore(path), anchors, public_key_pem=KEY_PUB).ok
    assert _files(data) == []


def test_a_changed_anchor_key_does_not_stop_deletion_and_both_keys_verify(tmp_path):
    data, store, path, hashes = _ledger(tmp_path)
    anchors = _anchors(tmp_path, hashes, 2)
    _apply(store, data)
    store.write_closeouts(KEY_PRIV)
    with pytest.raises(ArchiveRefused, match="no known anchor key"):
        _purge(store, key=OTHER_PRIV)                                   # the old public key is not listed
    assert len(_files(data)) == 2
    assert _purge(store, key=OTHER_PRIV, old_keys=(KEY_PUB,))["purged_segments"] == [1, 2]
    fresh = LedgerStore(path)
    assert not verify_anchors(fresh, anchors, public_key_pem=KEY_PUB, closeout_public_key_pem=OTHER_PUB).ok
    assert verify_anchors(fresh, anchors, public_key_pem=KEY_PUB, closeout_public_key_pem=[OTHER_PUB, KEY_PUB]).ok


def test_a_hold_placed_by_a_second_store_during_a_purge_keeps_the_remaining_files(tmp_path, monkeypatch):
    import threading
    import time

    import sealed_ledger.store as store_module

    data, store, path, _ = _ledger(tmp_path)
    _apply(store, data)
    real, started = store_module.os.unlink, []

    def unlink(target, *a, **kw):
        if "ledger-archive" in str(target) and not started:
            thread = threading.Thread(target=lambda: LedgerStore(path).place_hold(by="counsel", reason="r"))
            started.append(thread)
            thread.start()
            time.sleep(0.3)             # the hold is now waiting for the writer lock this purge holds
        return real(target, *a, **kw)

    monkeypatch.setattr(store_module.os, "unlink", unlink)
    with pytest.raises(LegalHoldActive):
        _purge(store)
    started[0].join()
    assert len(_files(data)) == 1


# ------------------------------------------------------------------ the ledger's own event types, interrupted runs


@pytest.mark.parametrize("event_type", ["ledger.segment.closed_out", "ledger.retention.applied", "ledger.retention.carried",
                                        "ledger.retention.purged", "ledger.segment.rotated", "ledger.legal_hold.released",
                                        "ledger.anything"])
def test_post_events_refuses_ledger_event_types(tmp_path, monkeypatch, event_type):
    data, store, _, _ = _ledger(tmp_path)
    for name in ("FIELD_SHARED_SECRET", "FIELD_OPERATOR_MODE"):
        monkeypatch.delenv(name, raising=False)
    before = len(list(store.events()))
    response = TestClient(create_app(store=store)).post(
        "/events", json={"event_type": event_type, "payload": {"closeout_evidence": [{"n": 1, "sha256": "0" * 64}]}})
    assert response.status_code == 403, response.text
    assert len(list(store.events())) == before


@pytest.mark.parametrize("stop_at", ["archive.committed", "archive.moved"])
def test_a_run_stopped_while_archiving_the_evidence_segment_leaves_a_verifiable_ledger(tmp_path, monkeypatch, stop_at):
    import sealed_ledger.store as store_module

    data, store, path, hashes = _ledger(tmp_path)
    anchors = _anchors(tmp_path, hashes, 2, 6)
    _apply(store, data)
    _purge(store)                                   # the evidence now sits in the open segment
    store.rotate(private_key_pem=KEY_PRIV, operator="ops", reason="close the evidence segment")

    class Stopped(BaseException):
        pass

    def crash(name):
        if name == stop_at:
            raise Stopped()

    monkeypatch.setattr(store_module, "_crash_point", crash)
    with pytest.raises(Stopped):
        _apply(store, data)
    monkeypatch.undo()
    fresh = LedgerStore(path)
    assert fresh.verify().ok, fresh.verify().reason
    assert verify_anchors(fresh, anchors, public_key_pem=KEY_PUB).ok
    _apply(fresh, data)
    result = _purge(fresh)
    # the segment whose run was stopped is not named by any event: kept and reported, never deleted on a guess
    assert len(result["unproven_segments"]) == 1 and len(_files(data)) == 1, result
    # ledgered with the outcome, and again on a later run that finds nothing else due
    later = _purge(fresh)
    assert later["purged_segments"] == [] and later["intent_event_hash"] is None, later
    said = {e.hash: e.payload for e in fresh.events() if e.event_type == "ledger.retention.purged"}
    for answer in (result, later):
        assert said[answer["purged_event_hash"]]["unproven_segments"] == result["unproven_segments"], said
    assert len(_files(data)) == 1
    again = LedgerStore(path)
    assert again.verify().ok and verify_anchors(again, anchors, public_key_pem=KEY_PUB).ok


def test_a_record_signature_that_verifies_under_no_known_key_deletes_nothing(tmp_path):
    data, store, path, _ = _ledger(tmp_path)
    _apply(store, data)
    store.write_closeouts(KEY_PRIV)
    target = closeout_path_for(path, 1)
    record = json.loads(target.read_text(encoding="utf-8"))
    record.update(signature="AAAA", key_fingerprint="0" * 64)
    # written before it is ever named
    other = tmp_path / "second"
    d2, s2, p2, _ = _ledger(other)
    _apply(s2, d2)
    closeout_path_for(p2, 1).write_text(json.dumps(record, sort_keys=True) + "\n", encoding="utf-8")
    with pytest.raises(ArchiveRefused):
        _purge(s2, old_keys=(OTHER_PUB,))
    assert len(_files(d2)) == 2


def test_an_unreadable_old_key_file_deletes_nothing(tmp_path, monkeypatch):
    from sealed_ledger.api import old_anchor_public_keys

    monkeypatch.setenv("FIELD_LEDGER_ANCHOR_OLD_PUBLIC_KEYS", str(tmp_path / "absent.pem"))
    with pytest.raises(NoAnchorKey):
        old_anchor_public_keys()
    pem = tmp_path / "old.pem"
    pem.write_text(OTHER_PUB, encoding="ascii")
    monkeypatch.setenv("FIELD_LEDGER_ANCHOR_OLD_PUBLIC_KEYS", f"{pem}, ,")
    assert old_anchor_public_keys() == (OTHER_PUB,)


def test_a_run_stopped_before_the_commit_names_no_segment_that_is_still_live(tmp_path, monkeypatch):
    import sealed_ledger.store as store_module

    data, store, path, _ = _ledger(tmp_path)
    _apply(store, data)
    _purge(store)
    store.rotate(private_key_pem=KEY_PRIV, operator="ops", reason="one more closed segment")

    class Stopped(BaseException):
        pass

    def crash(name):
        if name == "archive.sidecar_written":
            raise Stopped()

    monkeypatch.setattr(store_module, "_crash_point", crash)
    with pytest.raises(Stopped):
        _apply(store, data)
    monkeypatch.undo()
    fresh = LedgerStore(path)
    live = {e["n"] for e in fresh.snapshot().layout.journal.closed if not e.get("archived_to")}
    assert live
    carried = [e for e in fresh.events() if e.event_type == "ledger.retention.carried"]
    assert carried and not live & {item["n"] for e in carried for item in e.payload["archive_evidence"]}
    assert fresh.verify().ok
