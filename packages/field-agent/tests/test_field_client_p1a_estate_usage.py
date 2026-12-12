"""C-W7-09, ADR-0180 P1a: every transport check of the client holds on the ``estate_usage`` path, which goes through
the new header-returning ``_request``. One test (or one parametrised test) per check:

(a) the proxy-off ``NO_REDIRECT`` opener, which fails closed on a 3xx;
(b) the http/https scheme check, in the constructor and on each request;
(c) the same-host check (F-R656-1);
(d) timeout validation;
(e) ``MAX_RESPONSE_BYTES`` for the three existing calls, and a bounded, refusing cap for ``estate_usage``.

A loopback listener plays the estate and, for (a), the proxy. No other network."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import urllib.parse
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from field_agent import field_client as fc

SECRET = "fake-shared-secret-p1a"
START, END = datetime(2026, 11, 1, tzinfo=timezone.utc), datetime(2026, 11, 8, tzinfo=timezone.utc)


def _event(i=0, **kw):
    ev = {"event_type": "usage.recorded", "agent_id": "agent-1", "ts": "2026-11-06T10:00:00Z", "hash": f"h{i}",
          "payload": {"event_id": f"e{i}", "model": "claude-sonnet-5-5", "input_tokens": 1, "output_tokens": 1, "cache_read_tokens": 0}}
    ev.update(kw)
    return ev


class _Server:
    def __init__(self, status=200, reply=b"[]", headers=None):
        self.requests: list[dict] = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def _do(self):
                n = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(n)
                outer.requests.append({"path": self.path, "headers": dict(self.headers)})
                self.send_response(status)
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(reply)))
                self.end_headers()
                self.wfile.write(reply)

            do_POST = do_GET = _do

            def log_message(self, *a):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.server.daemon_threads = True
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class _Recorder:
    def __init__(self):
        self.calls: list = []

    def __call__(self, req, timeout=None):
        self.calls.append((req.full_url, timeout))
        raise OSError("no network in this test")


# -- (a) proxy-off, no-redirect opener -------------------------------------------------------------------------

def test_a_estate_usage_never_sends_the_secret_to_an_environment_proxy():
    estate, proxy = _Server(reply=json.dumps([_event()]).encode()), _Server()
    try:
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join(p for p in sys.path if p)
        for k in ("http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
            env[k] = proxy.base
        env.pop("no_proxy", None)
        env.pop("NO_PROXY", None)
        code = "; ".join([
            "from datetime import datetime, timezone",
            "from field_agent.field_client import FieldClient",
            f"c = FieldClient({estate.base!r}, 'agent-1', 'tok-1', shared_secret={SECRET!r})",
            "r = c.estate_usage(datetime(2026,11,1,tzinfo=timezone.utc), datetime(2026,11,8,tzinfo=timezone.utc))",
            "print(len(r))",
        ])
        out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60)
        assert out.returncode == 0, out.stderr[-500:]
        assert out.stdout.strip() == "1"
        assert len(estate.requests) == 1 and estate.requests[0]["path"] == "/ledger/events?event_type=usage.recorded"
        got = {k.lower(): v for k, v in estate.requests[0]["headers"].items()}
        assert got.get("x-field-auth") == SECRET and "tok-1" not in json.dumps(estate.requests)
        assert proxy.requests == []                          # the secret never reached the proxy
    finally:
        estate.close()
        proxy.close()


def test_a_estate_usage_fails_closed_on_a_redirect_and_never_follows_it():
    target = _Server(reply=json.dumps([_event()]).encode())
    estate = _Server(status=302, headers={"Location": f"{target.base}/ledger/events"})
    try:
        c = fc.FieldClient(estate.base, "agent-1", "tok-1", shared_secret=SECRET)
        with pytest.raises(fc.FieldClientError, match="HTTP 302"):
            c.estate_usage(START, END)
        assert target.requests == []                          # the redirect target is never hit
    finally:
        estate.close()
        target.close()


# -- (b) scheme -------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("bad", ["file:///etc/hostname", "ftp://h", "data:,x", "gopher://h"])
def test_b_estate_usage_refuses_a_non_http_request_url_before_the_opener(bad):
    rec = _Recorder()
    c = fc.FieldClient("http://127.0.0.1:8080", "agent-1", "tok-1", opener=rec)
    c.base_url = bad                                          # whatever got in after construction
    with pytest.raises(fc.FieldClientError, match="unreachable"):
        c.estate_usage(START, END)
    assert rec.calls == []


@pytest.mark.parametrize("bad", ["file:///srv/estate", "ftp://h", "estate.example", "http://", "http:///path"])
def test_b_the_constructor_still_refuses_a_bad_scheme(bad):
    with pytest.raises(ValueError):
        fc.FieldClient(bad, "agent-1", "tok-1")


# -- (c) same host ----------------------------------------------------------------------------------------------

@pytest.mark.parametrize("prefix", ["@evil.example", ".evil.example", ":9@evil.example", "#@evil.example",
                                    chr(92) + "@evil.example", "/ok@evil.example:80/x", "@evil.example:8443", ":444"])
def test_c_no_ledger_prefix_can_move_the_host_or_port_off_the_base_url(prefix):
    rec = _Recorder()
    c = fc.FieldClient("https://estate.example:8443", "agent-1", "tok-1", shared_secret=SECRET, opener=rec,
                       prefixes={"ledger": prefix})
    with pytest.raises(fc.FieldClientError):
        c.estate_usage(START, END)
    # a prefix that moves the host is refused before the opener; one that stays on the base host and port may be sent,
    # and then goes only there (the same pin as the check() test in test_field_client_scheme.py)
    assert all((urllib.parse.urlsplit(u).hostname, urllib.parse.urlsplit(u).port) == ("estate.example", 8443)
               for u, _ in rec.calls), rec.calls


def test_c_an_ordinary_ledger_prefix_goes_to_the_base_host_and_port():
    rec = _Recorder()
    c = fc.FieldClient("HTTPS://Estate.Example:8443/base", "agent-1", "tok-1", opener=rec, prefixes={"ledger": "/sealed"})
    with pytest.raises(fc.FieldClientError):
        c.estate_usage(START, END)                            # the opener raises: unreachable, but it was called
    assert rec.calls == [("HTTPS://Estate.Example:8443/base/sealed/events?event_type=usage.recorded", 10.0)]


# -- (d) timeout ------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("bad", [None, 0, -1, float("nan"), float("inf"), True, "10"])
def test_d_a_bad_timeout_is_refused_at_construction(bad):
    with pytest.raises(ValueError):
        fc.FieldClient("http://127.0.0.1:8080", "agent-1", "tok-1", timeout=bad)


def test_d_estate_usage_passes_the_clients_timeout_to_the_opener():
    rec = _Recorder()
    c = fc.FieldClient("http://127.0.0.1:8080", "agent-1", "tok-1", timeout=2.5, opener=rec)
    with pytest.raises(fc.FieldClientError):
        c.estate_usage(START, END)
    assert [t for _, t in rec.calls] == [2.5]


# -- (e) read cap -----------------------------------------------------------------------------------------------

class _Resp:
    status = 200

    def __init__(self, raw):
        self._raw, self.asked = raw, []

    def read(self, amt=None):
        self.asked.append(amt)
        return self._raw if amt is None else self._raw[:amt]

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_e_the_three_existing_calls_keep_the_64_kib_cap_and_estate_usage_has_its_own_bounded_cap():
    assert fc.MAX_RESPONSE_BYTES == 64 * 1024
    assert fc.MAX_RESPONSE_BYTES < fc.MAX_LEDGER_BYTES == 64 << 20
    seen = []

    def opener(req, timeout=None):
        r = _Resp(b'{"decision": "ALLOW", "killed": false}' if "/ledger/" not in req.full_url else b"[]")
        seen.append((req.full_url.rsplit("/", 1)[-1].split("?")[0], r))
        return r

    c = fc.FieldClient("http://127.0.0.1:9", "agent-1", "tok-1", opener=opener)
    c.check("x")
    c.killed()
    try:
        c.report_usage("m", 1, 1)
    except fc.Unmetered:
        pass
    c.estate_usage(START, END)
    asked = {name: r.asked for name, r in seen}
    assert asked["check"] == [fc.MAX_RESPONSE_BYTES + 1]
    assert asked["agent-1"] == [fc.MAX_RESPONSE_BYTES + 1]       # the heartbeat
    assert asked["usage"] == [fc.MAX_RESPONSE_BYTES + 1]
    assert asked["events"] == [fc.MAX_LEDGER_BYTES + 1]


def test_e_a_ledger_reply_over_its_cap_is_refused_not_truncated(monkeypatch):
    monkeypatch.setattr(fc, "MAX_LEDGER_BYTES", 4096)
    one = json.dumps([_event()]).encode()
    over = one + b" " * (4096 + 1 - len(one))                    # a complete, valid list, one byte over the cap
    at = one + b" " * (4096 - len(one))
    estate = _Server(reply=at)
    try:
        c = fc.FieldClient(estate.base, "agent-1", "tok-1")
        assert len(c.estate_usage(START, END)) == 1               # exactly the cap is read
    finally:
        estate.close()
    estate = _Server(reply=over)
    try:
        c = fc.FieldClient(estate.base, "agent-1", "tok-1")
        with pytest.raises(fc.FieldClientError, match="not a JSON list"):
            c.estate_usage(START, END)                            # the valid list that fit is discarded: no partial data
    finally:
        estate.close()
