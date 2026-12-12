"""C-W7-09 fix round (red-team F1, F2, F4a, F5, F6, F7, F8, F9; ADR-0180 P7a): the cases the vectors cannot express or
that measure something. The vectors (``contract/field-client-vectors.json``, version 2) carry the per-finding
fail-closed cases; this file adds the measured ones (peak memory, wall-clock deadline), the RFC 8288 table, the pin of
``MAX_COUNT`` to the spend-governor's own bound, and the not-computable representation. Fakes and loopback only."""
from __future__ import annotations

import email.message
import json
import threading
import time
import tracemalloc
from datetime import datetime, timezone

import pytest

from field_agent import field_client as fc

START, END = datetime(2026, 11, 1, tzinfo=timezone.utc), datetime(2026, 11, 8, tzinfo=timezone.utc)
SECRET = "fake-shared-secret-hardening"


def _event(i=0, **payload):
    p = {"event_id": f"evt-{i}", "model": "claude-sonnet-5-5", "input_tokens": 1, "output_tokens": 1, "cache_read_tokens": 0}
    p.update(payload)
    return {"event_type": "usage.recorded", "agent_id": "agent-1", "ts": "2026-11-06T10:00:00Z", "hash": f"hash-{i}", "payload": p}


class _Resp:
    def __init__(self, raw: bytes, headers, status=200, per_read_sleep=0.0):
        self.status, self._raw, self._sleep = status, raw, per_read_sleep
        self.headers = email.message.Message()
        for k, v in headers:
            self.headers[k] = v

    def read(self, n=-1):
        if self._sleep:
            time.sleep(self._sleep)
        return self._raw if n is None or n < 0 else self._raw[:n]

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _client(raw, headers=(), **kw):
    if not isinstance(raw, bytes):
        raw = json.dumps(raw).encode()
    return fc.FieldClient("http://127.0.0.1:9", "agent-1", "tok-1", shared_secret=SECRET,
                          opener=lambda req, timeout=None: _Resp(raw, headers), **kw)


# -- F1, F2 ---------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("headers", [
    [("Link", '<x>; rel="next"'), ("Link", '<x>; rel="prev"')],
    [("Link", '<x>; rel="prev"'), ("link", '<x>; rel="prev"')],
    [("X-Total-Count", "1"), ("x-total-count", "1")],
    [("X-Total-Count", "9"), ("X-Total-Count", "1")],
])
def test_f1_a_repeated_link_or_total_count_header_fails_the_read(headers):
    with pytest.raises(fc.FieldClientError, match="repeated"):
        _client([_event(1)], headers).estate_usage(START, END)


@pytest.mark.parametrize("value,expected", [
    ('<x>; rel="next"', True), ("<x>; rel=next", True), ('<x>; REL="NEXT"', True), ('<x>; rel="prev NEXT"', True),
    ("<x>; rel='next'", True), ('<x>; rel = "next"', True), ('<x>; title="p"; rel="next"; type="t"', True),
    ('<a>; rel="prev", <b>; rel="next"', True), ("<x>; rel*=UTF-8''next", True), ("<x>; rel=\"n\\ext\"", True),
    ('<x>; rel="prev', True), ("<x; rel=prev", True),                    # cannot be tokenised: treated as paginated
    ('<x>; rel="prev"', False), ('<x>; rel="nextish"', False), ('<x>; rel="prev first last"', False),
    ('<x>; title="rel=next"; rel=prev', False), ("<x?rel=next>; rel=prev", False), ("<a,b>; rel=prev", False), ("", False),
])
def test_f2_link_rel_is_parsed_per_rfc_8288(value, expected):
    assert fc._link_has_next(value) is expected


# -- F4a ------------------------------------------------------------------------------------------------------------

def test_f4a_a_repeated_hash_or_a_repeated_event_id_is_a_duplicate():
    a, b = _event(1), _event(2)
    for ev2 in (dict(b, hash="hash-1"), dict(b, payload={**b["payload"], "event_id": "evt-1"})):
        with pytest.raises(fc.FieldClientError, match="duplicate"):
            _client([a, ev2]).estate_usage(START, END)
    assert len(_client([a, b]).estate_usage(START, END)) == 2


# -- F5: memory is bounded before the parse --------------------------------------------------------------------------

def test_f5_a_cap_sized_body_of_empty_objects_is_refused_without_being_built():
    body = b"[" + b",".join([b"{}"] * ((fc.MAX_LEDGER_BYTES - 2) // 3)) + b"]"
    assert len(body) <= fc.MAX_LEDGER_BYTES and body.count(b",") > fc.MAX_STRUCTURE
    c = _client(body)
    tracemalloc.start()
    try:
        with pytest.raises(fc.FieldClientError, match="too many values"):
            c.estate_usage(START, END)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    # Nothing is built: the peak is far below one more copy of the body. Without the structure check the same body
    # (measured at 16 MiB: 404 MiB peak, so about 1.6 GiB at 64 MiB) is turned into millions of dicts first.
    assert peak < len(body) // 8, f"peak {peak} bytes for a {len(body)} byte body"


def test_f5_the_structure_bound_leaves_room_for_a_real_event():
    ev = json.dumps(_event(1, cache_write_5m_tokens=1, cache_write_1h_tokens=1, note="a, b, c")).encode()
    assert ev.count(b",") + 1 <= fc.MAX_STRUCTURE // fc.MAX_EVENTS


# -- F6: a whole-call deadline ---------------------------------------------------------------------------------------

def test_f6_deadline_defaults_to_the_timeout_and_is_validated():
    assert fc.FieldClient("https://e.invalid", "a", "t", timeout=7).deadline == 7
    assert fc.FieldClient("https://e.invalid", "a", "t", timeout=7, deadline=3).deadline == 3
    for bad in (0, -1, True, "5", float("inf"), float("nan")):
        with pytest.raises(ValueError):
            fc.FieldClient("https://e.invalid", "a", "t", deadline=bad)


def test_f6_every_call_stops_at_the_deadline_though_no_single_wait_times_out():
    slow = lambda req, timeout=None: _Resp(b'{"decision":"ALLOW","killed":false}', [], per_read_sleep=2.0)  # noqa: E731
    c = fc.FieldClient("http://127.0.0.1:9", "agent-1", "tok-1", opener=slow, timeout=30, deadline=0.3)
    t0 = time.monotonic()
    v = c.check("x")
    k = c.killed()
    with pytest.raises(fc.Unmetered):
        c.report_usage("m", 1, 1)
    with pytest.raises(fc.FieldClientError, match="unreachable"):
        c.estate_usage(START, END)
    elapsed = time.monotonic() - t0
    assert (v.decision, v.reason, k) == ("BLOCK", "sentinel unreachable", True)
    assert elapsed < 2.0, elapsed                 # four calls, each cut at 0.3 s, not 2 s each


def test_f6_a_slow_drip_over_a_real_socket_hits_the_deadline_with_the_default_opener():
    import socket

    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    stop = threading.Event()

    def serve():
        conn, _ = srv.accept()
        conn.settimeout(5)
        try:
            conn.recv(4096)
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 400\r\n\r\n")
            for _ in range(400):                   # a byte every 50 ms: never idle for the 5 s socket timeout
                if stop.wait(0.05):
                    break
                conn.sendall(b" ")
        except OSError:
            pass
        finally:
            conn.close()

    th = threading.Thread(target=serve, daemon=True)
    th.start()
    try:
        c = fc.FieldClient(f"http://127.0.0.1:{srv.getsockname()[1]}", "agent-1", "tok-1", timeout=5, deadline=0.4)
        t0 = time.monotonic()
        assert c.killed() is True
        assert time.monotonic() - t0 < 3.0
    finally:
        stop.set()
        th.join(5)
        srv.close()
    assert not th.is_alive()                       # the abandoned reader's socket was shut: nothing left running


# -- F7 ---------------------------------------------------------------------------------------------------------------

def test_f7_a_repeated_key_is_refused_on_every_call():
    c = _client(b'{"decision":"BLOCK","decision":"ALLOW"}')
    assert c.check("x").decision == "BLOCK"
    assert _client(b'{"killed":true,"killed":false}').killed() is True
    with pytest.raises(fc.FieldClientError):
        _client(b'[{"agent_id":"a","agent_id":"b"}]').estate_usage(START, END)


# -- F8 ---------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("total", ["\u0661", "\u00b2", "\uff11", "1_0", "-1", "+1", "1" * 16, "0" * 5000 + "1"])
def test_f8_a_total_count_that_is_not_ascii_digits_is_a_field_client_error(total):
    with pytest.raises(fc.FieldClientError, match="X-Total-Count"):
        _client([_event(1)], [("X-Total-Count", total)]).estate_usage(START, END)


@pytest.mark.parametrize("ts", ["0001-01-01T00:00:00+05:00", "9999-12-31T23:59:59-05:00", "0001-01-01T00:00:00+23:59"])
def test_f8_a_timestamp_that_overflows_utc_is_a_field_client_error(ts):
    ev = _event(1)
    ev["ts"] = ts
    with pytest.raises(fc.FieldClientError, match="no timestamp"):
        _client([ev]).estate_usage(START, END)


# -- F9 ---------------------------------------------------------------------------------------------------------------

def test_f9_max_count_is_the_spend_governors_own_bound():
    from spend_governor.core import MAX_AMOUNT

    assert fc.MAX_COUNT == MAX_AMOUNT == 10**12


@pytest.mark.parametrize("field", ["input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens"])
def test_f9_a_count_over_the_ceiling_fails_and_at_the_ceiling_is_read(field):
    with pytest.raises(fc.FieldClientError, match="estate usage not read"):
        _client([_event(1, **{field: fc.MAX_COUNT + 1})]).estate_usage(START, END)
    assert len(_client([_event(1, **{field: fc.MAX_COUNT})]).estate_usage(START, END)) == 1


# -- ADR-0180 P7a -----------------------------------------------------------------------------------------------------

def test_p7a_an_absent_cache_read_count_is_none_and_flagged_not_a_zero():
    ev = _event(1)
    del ev["payload"]["cache_read_tokens"]
    r, = _client([ev]).estate_usage(START, END)
    assert r.cache_read_tokens is None and r.cache_read_not_computable
    assert r.not_computable == ("ADR-0180 P7a: cache reads not recorded", "FF-P2: cache writes not recorded")
    r0, = _client([_event(1)]).estate_usage(START, END)
    assert r0.cache_read_tokens == 0 and not r0.cache_read_not_computable        # a present zero is a zero
    assert r0.not_computable == ("FF-P2: cache writes not recorded",)


@pytest.mark.parametrize("bad", [None, "5", True, -1, 1.5, [] ])
def test_p7a_a_present_but_invalid_cache_read_count_still_fails_the_whole_read(bad):
    ev = _event(1)
    ev["payload"]["cache_read_tokens"] = bad
    with pytest.raises(fc.FieldClientError, match="cache_read_tokens"):
        _client([_event(2), ev]).estate_usage(START, END)
