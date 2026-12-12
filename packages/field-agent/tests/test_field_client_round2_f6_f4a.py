"""Second red-team fix round (C-W7-09): F6a (a deadline above the platform's longest wait), F6b (a call that is
abandoned at its deadline must not leave its thread and socket behind), F4a-gap (the duplicate check's key types).

The vectors in ``contract/field-client-vectors.json`` (format version 3) hold the F6a construction and F4a cases;
this file holds what a vector cannot express (a header drip, thread counts, a deadline changed after construction).
"""
from __future__ import annotations

import http.client
import socket
import ssl
import threading
import time
from datetime import datetime, timezone

import pytest

from field_agent import field_client as fc

START, END = datetime(2026, 11, 1, tzinfo=timezone.utc), datetime(2026, 11, 8, tzinfo=timezone.utc)


# -- F6a ------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("kw", [{"deadline": 1e18}, {"timeout": 1e18}, {"timeout": 1e18, "deadline": 5},
                                {"deadline": threading.TIMEOUT_MAX * 2}])
def test_f6a_a_wait_above_the_platform_maximum_is_refused_at_construction(kw):
    with pytest.raises(ValueError, match="TIMEOUT_MAX"):
        fc.FieldClient("https://estate.invalid", "a", "t", **kw)


def test_f6a_the_platform_maximum_itself_is_accepted():
    fc.FieldClient("https://estate.invalid", "a", "t", timeout=threading.TIMEOUT_MAX, deadline=threading.TIMEOUT_MAX)


def _reply_quickly(req, timeout=None):  # an opener that would answer ALLOW / alive / 200 at once
    class R:
        status = 200
        headers = {}

        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self, n=-1): return b'{"decision":"ALLOW","killed":false}'
    return R()


def test_f6a_a_deadline_changed_after_construction_still_fails_closed_never_raises_overflow():
    """Defence in depth: the attribute is public, so `t.join(1e18)` must not escape as OverflowError from any call."""
    c = fc.FieldClient("http://127.0.0.1:1", "a", "t", opener=_reply_quickly)
    c.deadline = 1e18
    assert c.check("x").decision == "BLOCK"
    assert c.killed() is True
    with pytest.raises(fc.Unmetered):
        c.report_usage("claude-sonnet-5-5", 1, 1)
    with pytest.raises(fc.FieldClientError):
        c.estate_usage(START, END)
    with pytest.raises(fc.Halted):
        c.guard("x")
    c.deadline = float("nan")
    assert c.killed() is True


# -- F6b ------------------------------------------------------------------------------------------------------------

class _HeaderDrip:
    """A loopback server that sends the status line, then one header line per `interval` seconds, never the blank line."""

    def __init__(self, interval=0.3, lines=60):
        self.interval, self.lines = interval, lines
        self.srv = socket.socket()
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(16)
        self.base = f"http://127.0.0.1:{self.srv.getsockname()[1]}"
        self.conns, self.stop = [], False
        threading.Thread(target=self._accept, name="drip-accept", daemon=True).start()

    def _accept(self):
        while not self.stop:
            try:
                s, _ = self.srv.accept()
            except OSError:
                return
            self.conns.append(s)
            threading.Thread(target=self._serve, args=(s,), name="drip-serve", daemon=True).start()

    def _serve(self, s):
        try:
            buf = b""
            while b"\r\n\r\n" not in buf:
                chunk = s.recv(4096)
                if not chunk:
                    return
                buf += chunk
            s.sendall(b"HTTP/1.1 200 OK\r\n")
            for i in range(self.lines):
                time.sleep(self.interval)
                s.sendall(f"X-Drip-{i}: x\r\n".encode())
        except OSError:
            pass                      # the client shut its socket: that is the point
        finally:
            try:
                s.close()
            except OSError:
                pass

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


def test_f6b_five_calls_against_a_header_drip_leave_no_thread_behind():
    """Red-team F6b. Before the fix every call left its `field-client-call` thread (and socket) behind: 5 calls, 5 threads."""
    srv = _HeaderDrip()
    try:
        c = fc.FieldClient(srv.base, "a", "t", timeout=1)
        t0 = time.monotonic()
        for _ in range(5):
            assert c.killed() is True          # the deadline (1 s) passed with no complete header block: killed
        assert time.monotonic() - t0 < 5 * 1 + 2
        end = time.monotonic() + 2
        while _live_calls() and time.monotonic() < end:
            time.sleep(0.05)
        assert _live_calls() == []
    finally:
        srv.close()


def test_f6b_every_call_kind_ends_by_its_deadline_and_leaves_no_thread_behind():
    srv = _HeaderDrip()
    try:
        c = fc.FieldClient(srv.base, "a", "t", timeout=5, deadline=0.5)
        assert c.check("x").decision == "BLOCK"
        with pytest.raises(fc.Unmetered):
            c.report_usage("claude-sonnet-5-5", 1, 1)
        with pytest.raises(fc.FieldClientError):
            c.estate_usage(START, END)
        end = time.monotonic() + 2
        while _live_calls() and time.monotonic() < end:
            time.sleep(0.05)
        assert _live_calls() == []
    finally:
        srv.close()


def test_f6b_a_socket_that_arrives_after_the_deadline_is_shut_on_arrival():
    sink = fc._SocketSink()
    sink.abort()
    a, b = socket.socketpair()
    try:
        with pytest.raises(OSError):
            sink.add(a)
        assert a.fileno() == -1
    finally:
        b.close()


def test_f6b_capturing_connections_keep_stock_tls_verification():
    """The capture subclass adds no TLS behaviour: same default context, certificate and host name checks as stock."""
    sink = fc._SocketSink()
    mine = fc._capturing(http.client.HTTPSConnection, sink)("estate.invalid", 443, timeout=1, context=None)
    stock = http.client.HTTPSConnection("estate.invalid", 443, timeout=1, context=None)
    assert isinstance(mine, http.client.HTTPSConnection)
    assert mine._context.verify_mode == stock._context.verify_mode == ssl.CERT_REQUIRED
    assert mine._context.check_hostname is stock._context.check_hostname is True
    handler = fc._CapturingHTTPSHandler(sink)
    import urllib.request as ur
    stock_handler = ur.HTTPSHandler()
    assert isinstance(handler, ur.HTTPSHandler)
    # Python 3.11 leaves the handler's context None (the connection then builds the verifying default, asserted above);
    # 3.12+ builds it in the handler. Either way it must equal what the stock handler has.
    assert (handler._context is None) == (stock_handler._context is None)
    if handler._context is not None:
        assert handler._context.verify_mode == stock_handler._context.verify_mode == ssl.CERT_REQUIRED
        assert handler._context.check_hostname is stock_handler._context.check_hostname is True


def test_f6b_the_default_opener_is_still_the_documented_no_proxy_no_redirect_one():
    h = fc._capturing_opener(fc._SocketSink()).__self__.handlers
    assert any(isinstance(x, fc._NoRedirect) for x in h)
    # (the empty ProxyHandler adds no handler methods, so it is not in the list; test_field_client_p1a_estate_usage proves
    # over the real default path that an environment proxy never receives the secret)
    assert not any(hasattr(x, "http_open") and type(x).__name__ == "ProxyHandler" for x in h)


# -- F4a-gap ---------------------------------------------------------------------------------------------------------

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


@pytest.mark.parametrize("events", [
    [_ev("h1", 1), _ev("h2", 1)], [_ev(1, "e1"), _ev(1, "e2")], [_ev("h1", None)], [_ev(None, "e1")], [_ev("h1", "")],
    [_ev("", "e1")], [_ev("h1", "e1"), _ev("h1 ", "e2")], [_ev("h1", "e1"), _ev("h2", " e1")], [_ev("h1", "e1\n")],
    [_ev("h1", "e1"), _ev("h1", "e2")], [_ev("h1", "e1"), _ev("h2", "e1")]])
def test_f4a_gap_an_invalid_or_repeated_key_fails_the_whole_read(events):
    with pytest.raises(fc.FieldClientError):
        _read(events)


def test_f4a_gap_ids_and_hashes_are_compared_exactly_not_case_folded():
    recs = _read([_ev("h1", "e1"), _ev("H1", "E1")])
    assert [r.event_id for r in recs] == ["e1", "E1"]


def test_not_computable_labels_differ_for_cache_reads_and_cache_writes():
    r = fc.UsageRecord("a", "m", START, 1, 1, None)
    assert r.not_computable == ("ADR-0180 P7a: cache reads not recorded", "FF-P2: cache writes not recorded")
    assert r.not_computable[0].split(":")[0] != r.not_computable[1].split(":")[0]
