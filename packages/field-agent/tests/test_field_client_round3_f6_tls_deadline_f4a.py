"""Third red-team fix round (C-W7-09): a TLS handshake that stalls must not leave its thread past the deadline, a
`deadline`/`timeout` reassigned after construction fails closed instead of waiting for ever, and a hash or event id
holding a zero-width, NUL or other non-printable character is refused (never counted as distinct and then dropped).

The id vectors are also in ``contract/field-client-vectors.json`` (format version 4).
"""
from __future__ import annotations

import socket
import threading
import time
from datetime import datetime, timezone

import pytest

from field_agent import field_client as fc

START, END = datetime(2026, 11, 1, tzinfo=timezone.utc), datetime(2026, 11, 8, tzinfo=timezone.utc)
SLACK = 1.5      # seconds past the deadline within which every call thread must be gone (all platforms, no allowance)


class _Silent:
    """A loopback server that accepts TCP and never reads or answers (so a TLS ClientHello gets no ServerHello)."""

    def __init__(self):
        self.srv = socket.socket()
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(16)
        self.port = self.srv.getsockname()[1]
        self.conns, self.stop = [], False
        threading.Thread(target=self._accept, name="silent-accept", daemon=True).start()

    def _accept(self):
        while not self.stop:
            try:
                s, _ = self.srv.accept()
            except OSError:
                return
            self.conns.append(s)

    def close(self):
        self.stop = True
        self.srv.close()
        for s in self.conns:
            try:
                s.close()
            except OSError:
                pass


def _live_calls():
    return [t for t in threading.enumerate() if t.name == "field-client-call" and t.is_alive()]


def _wait_no_calls(limit):
    end = time.monotonic() + limit
    while _live_calls() and time.monotonic() < end:
        time.sleep(0.05)
    return _live_calls()


@pytest.mark.parametrize("scheme", ["https", "http"])
def test_a_silent_peer_leaves_no_call_thread_past_the_deadline(scheme):
    """Red-team round 2, finding 1: `https` (handshake never answered) left one `field-client-call` thread per call; the
    plain-http silent peer is held to the same bound (no platform allowance)."""
    srv = _Silent()
    try:
        c = fc.FieldClient(f"{scheme}://127.0.0.1:{srv.port}", "a", "t", timeout=5, deadline=1)
        t0 = time.monotonic()
        for _ in range(3):
            assert c.check("x").decision == "BLOCK"
        assert time.monotonic() - t0 < 3 * 1 + 2           # each call ends at its 1 s deadline, not the 5 s timeout
        assert _wait_no_calls(SLACK) == []
    finally:
        srv.close()


def test_every_call_kind_over_a_stalled_handshake_ends_by_its_deadline_without_a_thread():
    srv = _Silent()
    try:
        c = fc.FieldClient(f"https://127.0.0.1:{srv.port}", "a", "t", timeout=5, deadline=0.5)
        assert c.killed() is True
        with pytest.raises(fc.Unmetered):
            c.report_usage("claude-sonnet-5-5", 1, 1)
        with pytest.raises(fc.FieldClientError):
            c.estate_usage(START, END)
        assert _wait_no_calls(SLACK) == []
    finally:
        srv.close()


def test_the_tls_socket_is_registered_with_the_sink_before_the_handshake_and_a_late_one_is_shut():
    sink = fc._SocketSink()
    sink.abort()                                    # the deadline has passed: a socket that arrives now is shut on arrival
    a, b = socket.socketpair()
    try:
        import ssl
        ctx = fc._SinkContext(ssl.create_default_context(), sink)
        assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname is True     # verification is the real context's
        with pytest.raises(OSError):
            ctx.wrap_socket(a, server_hostname="estate.invalid")
    finally:
        b.close()


# -- deadline / timeout reassigned after construction ------------------------------------------------------------------

def _bounded(fn, limit=3.0):
    out = {}

    def run():
        try:
            out["v"] = fn()
        except BaseException as e:  # noqa: BLE001
            out["e"] = e
    t = threading.Thread(target=run, daemon=True)
    t0 = time.monotonic()
    t.start()
    t.join(limit)
    assert not t.is_alive(), "the call did not end within its bound (waits for ever)"
    return out, time.monotonic() - t0


@pytest.mark.parametrize("attr", ["deadline", "timeout"])
@pytest.mark.parametrize("bad", [None, 0, -1, float("nan"), float("inf"), "5", True, 1e18])
def test_a_deadline_or_timeout_made_invalid_after_construction_fails_closed_in_bounded_time(attr, bad):
    srv = _Silent()
    try:
        c = fc.FieldClient(f"http://127.0.0.1:{srv.port}", "a", "t", timeout=1, deadline=1)
        setattr(c, attr, bad)
        out, took = _bounded(lambda: (c.check("x").decision, c.killed()))
        assert out["v"] == ("BLOCK", True) and took < 2
        with pytest.raises(fc.Unmetered):
            c.report_usage("claude-sonnet-5-5", 1, 1)
        out, _ = _bounded(lambda: c.estate_usage(START, END))
        assert isinstance(out["e"], fc.FieldClientError)
        assert _wait_no_calls(SLACK) == []
    finally:
        srv.close()


# -- F4a id charset ---------------------------------------------------------------------------------------------------

def _ev(h, e):
    return {"event_type": "usage.recorded", "agent_id": "agent-1", "ts": "2026-11-06T10:00:00Z", "hash": h,
            "payload": {"event_id": e, "model": "claude-sonnet-5-5", "input_tokens": 1, "output_tokens": 1}}


def _read(events):
    import json

    class R:
        status = 200
        headers = {}

        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self, n=-1): return json.dumps(events).encode()
    return fc.FieldClient("http://127.0.0.1:1", "agent-1", "t", opener=lambda req, timeout=None: R()).estate_usage(START, END)


BAD = ["\u200b", "\x00", "e\u200b1", "e\x001", "\u200b\u200b", "\x00\x00", "\u00a0", "e 1", "e\t1", "\u2028", "\ufeff",
       "\u202e1e", "\x7f", "e\ud800"[:1] + "\ue000", "\u0378"]


@pytest.mark.parametrize("bad", BAD)
def test_an_event_id_with_a_non_printable_or_whitespace_character_fails_the_read(bad):
    with pytest.raises(fc.FieldClientError, match="payload.event_id"):
        _read([_ev("h1", bad)])


@pytest.mark.parametrize("bad", BAD)
def test_a_hash_with_a_non_printable_or_whitespace_character_fails_the_read(bad):
    with pytest.raises(fc.FieldClientError, match="hash"):
        _read([_ev(bad, "e1")])


def test_two_ids_that_differ_only_by_a_zero_width_space_are_refused_not_counted_distinct():
    with pytest.raises(fc.FieldClientError):
        _read([_ev("h1", "e1"), _ev("h2", "e\u200b1")])


def test_a_valid_event_id_is_always_carried_into_its_record_never_none():
    recs = _read([_ev("h1", "e1"), _ev("H1", "E1"), _ev("h3", "0b6c3f1e-4a52-4c8e-9d11-7e2f5a1b9c00")])
    assert [r.event_id for r in recs] == ["e1", "E1", "0b6c3f1e-4a52-4c8e-9d11-7e2f5a1b9c00"]
