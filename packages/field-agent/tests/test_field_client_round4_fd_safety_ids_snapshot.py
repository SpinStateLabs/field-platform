"""Fourth red-team fix round (C-W7-09).

b  The deadline must never close or detach a descriptor another thread (an abandoned call, or an ``ssl.SSLObject`` that
   keeps the descriptor NUMBER) still owns: a closed number is reused by the next connection, and the abandoned thread
   then reads and writes THAT connection. ``test_field_client_deadline_abort_does_not_touch_other_connections`` runs
   healthy TLS calls on one server while racers on others expire mid-handshake and mid-response; it must see 0 errors, and
   it runs on Linux (where the defect was measured) and on Windows. A blocked read must still end by itself where
   ``shutdown`` does not wake it (Windows): ``test_the_deadline_wakes_a_silent_peer_even_when_shutdown_does_nothing``.
e  ``deadline`` and ``timeout`` are read once per call: a property that answers differently on each read.
f  A hash or event id is 1 to 128 characters of ``A-Z a-z 0-9 . _ : -``; the record and the duplicate check agree.

The id vectors are also in ``contract/field-client-vectors.json`` (format version 5).
"""
from __future__ import annotations

import datetime as dt
import http.client
import json
import math
import os
import random
import socket
import ssl
import threading
import time
from datetime import datetime, timezone

import pytest

from field_agent import field_client as fc

START, END = datetime(2026, 11, 1, tzinfo=timezone.utc), datetime(2026, 11, 8, tzinfo=timezone.utc)
SLACK = 1.5      # seconds past the deadline within which every call thread must be gone (all platforms, no allowance)


# -- helpers -------------------------------------------------------------------------------------------------------------

#: Healthy calls per worker (4 workers). The defect was measured on Linux (about 1 failure in 30-40 calls beside 8 racers);
#: on Windows it is rare, and every call costs about 60 ms there (the stock context loads the system certificate store), so
#: the Windows leg is a smoke run of the same rig, not a reproduction.
PER_WORKER = 25 if os.name == "nt" else 150


def _live_calls():
    return [t for t in threading.enumerate() if t.name == "field-client-call" and t.is_alive()]


def _wait_no_calls(limit):
    end = time.monotonic() + limit
    while _live_calls() and time.monotonic() < end:
        time.sleep(0.05)
    return _live_calls()


class _Server:
    """A loopback listener; `handle(conn)` runs in its own thread per accepted connection."""

    def __init__(self, handle):
        self.srv = socket.socket()
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(128)
        self.port = self.srv.getsockname()[1]
        self.handle, self.stop, self.conns = handle, False, []
        threading.Thread(target=self._accept, name="test-accept", daemon=True).start()

    def _accept(self):
        while not self.stop:
            try:
                s, _ = self.srv.accept()
            except OSError:
                return
            self.conns.append(s)
            threading.Thread(target=self._one, args=(s,), name="test-conn", daemon=True).start()

    def _one(self, s):
        try:
            self.handle(s)
        except Exception:  # noqa: BLE001 - a peer that went away is the point of the test
            pass
        finally:
            try:
                s.close()
            except OSError:
                pass

    def close(self):
        self.stop = True
        self.srv.close()
        for s in list(self.conns):
            try:
                s.close()
            except OSError:
                pass


def _silent(conn):
    """Accept TCP and never answer: a TLS ClientHello gets no ServerHello (a handshake that stalls)."""
    conn.settimeout(10)
    try:
        while conn.recv(4096):
            pass
    except OSError:
        pass


def _make_tls_material(tmp_path):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    import ipaddress

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "estate.invalid")])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(days=1))
            .not_valid_after(now + dt.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .sign(key, hashes.SHA256()))
    cert_pem = tmp_path / "cert.pem"
    key_pem = tmp_path / "key.pem"
    cert_pem.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_pem.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                          serialization.NoEncryption()))
    return cert_pem, key_pem


def _read_request(tls):
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = tls.recv(4096)
        if not chunk:
            return None
        buf += chunk
    head, _, rest = buf.partition(b"\r\n\r\n")
    n = 0
    for line in head.split(b"\r\n")[1:]:
        k, _, v = line.partition(b":")
        if k.strip().lower() == b"content-length":
            n = int(v)
    while len(rest) < n:
        chunk = tls.recv(4096)
        if not chunk:
            break
        rest += chunk
    return head


@pytest.fixture
def tls_estate(tmp_path, monkeypatch):
    """Three TLS-capable loopback servers and a client trust file: healthy (answers ALLOW), mid-response (a header and one
    byte of a body, then nothing), and a silent TCP listener (a handshake that never completes)."""
    cert_pem, key_pem = _make_tls_material(tmp_path)
    monkeypatch.setenv("SSL_CERT_FILE", str(cert_pem))     # the stock default context the client builds trusts exactly this
    sctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    sctx.load_cert_chain(str(cert_pem), str(key_pem))
    body = json.dumps({"decision": "ALLOW"}).encode()

    def healthy(conn):
        conn.settimeout(10)
        with sctx.wrap_socket(conn, server_side=True) as tls:
            if _read_request(tls) is None:
                return
            tls.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\nContent-Length: "
                        + str(len(body)).encode() + b"\r\n\r\n" + body)

    def mid_response(conn):
        conn.settimeout(10)
        with sctx.wrap_socket(conn, server_side=True) as tls:
            if _read_request(tls) is None:
                return
            tls.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 64\r\n\r\n{")
            try:
                while tls.recv(4096):
                    pass
            except OSError:
                pass

    servers = {"healthy": _Server(healthy), "mid": _Server(mid_response), "silent": _Server(_silent)}
    try:
        yield servers
    finally:
        for s in servers.values():
            s.close()


def _churn(servers, racers: int, per_worker: int, workers: int = 4):
    """`workers` threads make `per_worker` healthy TLS calls each against the healthy server while `racers` threads make
    calls with a 30-80 ms deadline against the mid-response and silent servers (so their deadlines expire mid-response and
    mid-handshake). Returns (healthy results that were not ALLOW, racer calls made, racer results that were not BLOCK)."""
    healthy = fc.FieldClient(f"https://127.0.0.1:{servers['healthy'].port}", "a", "t", timeout=10)
    bad, racer_calls, racer_bad = [], [], []
    done = threading.Event()
    lock = threading.Lock()

    def worker():
        for _ in range(per_worker):
            v = healthy.check("x")
            if v.decision != "ALLOW":
                with lock:
                    bad.append(v.reason)

    def racer(i):
        rng = random.Random(i)
        target = servers["mid" if i % 2 else "silent"].port
        while not done.is_set():
            c = fc.FieldClient(f"https://127.0.0.1:{target}", "a", "t", timeout=10, deadline=rng.uniform(0.03, 0.08))
            v = c.check("x")
            with lock:
                racer_calls.append(1)
                if v.decision != "BLOCK":
                    racer_bad.append(v.decision)

    rs = [threading.Thread(target=racer, args=(i,), daemon=True) for i in range(racers)]
    ws = [threading.Thread(target=worker, daemon=True) for _ in range(workers)]
    for t in rs + ws:
        t.start()
    for t in ws:
        t.join(240)
        assert not t.is_alive(), "a healthy worker did not finish"
    done.set()
    for t in rs:
        t.join(15)
        assert not t.is_alive(), "a racer did not finish"
    return bad, len(racer_calls), racer_bad


def test_the_rig_a_healthy_tls_call_is_allowed_and_a_racer_is_blocked(tls_estate):
    """Rig check: the stock context trusts the throwaway certificate, and both racer servers really stall."""
    ok = fc.FieldClient(f"https://127.0.0.1:{tls_estate['healthy'].port}", "a", "t", timeout=10)
    assert ok.check("x").decision == "ALLOW"
    for name in ("mid", "silent"):
        c = fc.FieldClient(f"https://127.0.0.1:{tls_estate[name].port}", "a", "t", timeout=10, deadline=0.3)
        t0 = time.monotonic()
        v = c.check("x")
        assert v.decision == "BLOCK" and 0.25 < time.monotonic() - t0 < 2.5, (name, v)
    assert _wait_no_calls(SLACK) == []


def test_field_client_deadline_abort_does_not_touch_other_connections_control_without_racers(tls_estate):
    bad, racer_calls, _ = _churn(tls_estate, racers=0, per_worker=PER_WORKER)
    assert racer_calls == 0 and bad == []


def test_field_client_deadline_abort_does_not_touch_other_connections(tls_estate):
    """Round-4 b. Unrelated healthy TLS calls in the same process while 8 racers' deadlines expire mid-handshake and
    mid-response: not one of them may fail (WRONG_VERSION_NUMBER, UNEXPECTED_MESSAGE or a reset is an abandoned thread
    using a descriptor number that now belongs to another connection). Measured on the round-3 code: about 50-80 failures
    in 2200 calls on Linux."""
    bad, racer_calls, racer_bad = _churn(tls_estate, racers=8, per_worker=PER_WORKER)
    assert racer_calls >= 20, f"the racers barely ran ({racer_calls}): the rig did not exercise deadline aborts"
    assert racer_bad == []
    assert bad == [], f"{len(bad)} healthy calls failed; first reasons: {sorted(set(bad))[:5]}"
    assert _wait_no_calls(SLACK) == []


# -- the abort shuts, it never closes or detaches ------------------------------------------------------------------------

def test_the_abort_shuts_a_socket_but_never_closes_or_detaches_its_descriptor():
    a, b = socket.socketpair()
    try:
        fd = a.fileno()
        fc._shut(a)
        assert a.fileno() == fd != -1, "the descriptor was closed or detached under its owner"
        b.settimeout(2)
        assert b.recv(1) == b""                                  # the shutdown reached the peer
    finally:
        a.close()
        b.close()


def test_an_abortable_socket_is_shut_not_closed_and_a_shut_after_its_owner_closed_is_a_no_op():
    a, b = socket.socketpair()
    try:
        sink = fc._SocketSink()
        p = fc._PollSocket(fileno=a.detach())
        p._arm(sink, 5)
        fd = p.fileno()
        fc._shut(p)
        assert p.fileno() == fd
        p.close()
        fc._shut(p)                                             # the owner closed: nothing is shut, nothing raises
        assert p.fileno() == -1
    finally:
        b.close()


@pytest.mark.parametrize("scheme", ["http", "https"])
def test_the_deadline_wakes_a_silent_peer_even_when_shutdown_does_nothing(scheme, monkeypatch):
    """Windows: `shutdown` does not wake a blocked wait on a silent peer, and closing the descriptor is no longer allowed.
    The call's sockets wait in short ticks and look at the abort flag, so the thread still ends within a tick of the
    deadline. Here `_shut` is replaced by a no-op on every platform, so only the poll can end the thread (the `timeout`
    is 5 s: a thread that waited it out would still be alive after SLACK)."""
    monkeypatch.setattr(fc, "_shut", lambda sock: None)
    srv = _Server(_silent)
    try:
        c = fc.FieldClient(f"{scheme}://127.0.0.1:{srv.port}", "a", "t", timeout=5, deadline=0.5)
        t0 = time.monotonic()
        assert c.check("x").decision == "BLOCK"
        assert time.monotonic() - t0 < 2.5
        assert _wait_no_calls(SLACK) == []
    finally:
        srv.close()


def test_polling_does_not_shorten_the_timeout_a_slow_reply_inside_it_is_read():
    body = json.dumps({"decision": "ALLOW"}).encode()

    def slow(conn):
        conn.settimeout(5)
        _read_request(conn)                                      # the whole request: closing with unread bytes can reset the reply away
        time.sleep(0.6)                                          # six ticks of the poll
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: " + str(len(body)).encode() + b"\r\nConnection: close\r\n\r\n" + body)
        conn.shutdown(socket.SHUT_WR)
        try:
            while conn.recv(4096):                               # the client closes first
                pass
        except OSError:
            pass

    srv = _Server(slow)
    try:
        c = fc.FieldClient(f"http://127.0.0.1:{srv.port}", "a", "t", timeout=3, deadline=3)
        assert c.check("x").decision == "ALLOW"
    finally:
        srv.close()


def test_the_timeout_is_still_the_longest_single_wait():
    srv = _Server(_silent)
    try:
        c = fc.FieldClient(f"http://127.0.0.1:{srv.port}", "a", "t", timeout=0.6, deadline=5)
        t0 = time.monotonic()
        assert c.check("x").decision == "BLOCK"
        took = time.monotonic() - t0
        assert 0.5 < took < 2.5, took                            # ended by the timeout, not at the first tick, not at the deadline
        assert _wait_no_calls(SLACK) == []
    finally:
        srv.close()


# -- e: deadline and timeout are read once -------------------------------------------------------------------------------

class _OnceThenBad:
    """A data descriptor that answers `good` on its first read of an instance and `bad` on every later one."""

    def __init__(self, good, bad):
        self.good, self.bad = good, bad

    def __set_name__(self, owner, name):
        self.key = "_flip_" + name

    def __set__(self, obj, value):
        obj.__dict__[self.key] = 0

    def __get__(self, obj, owner=None):
        if obj is None:
            return self
        n = obj.__dict__.get(self.key, 0)
        obj.__dict__[self.key] = n + 1
        return self.good if n == 0 else self.bad


class _Resp:
    status = 200
    headers = {}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self, n=-1):
        return b'{"decision": "ALLOW"}'


@pytest.mark.parametrize("bad", [None, 0, -1, math.nan, math.inf, "9", True, 1e18])
@pytest.mark.parametrize("attr", ["deadline", "timeout"])
def test_deadline_and_timeout_are_read_once_per_call_and_the_value_checked_is_the_value_used(attr, bad):
    """Round-4 e: the validation read and the use read must be one read. A property that is valid on its first read and
    something else afterwards is ignored after the first: the opener gets the number that was checked, and the call joins
    on the number that was checked."""
    seen = {}

    def opener(req, timeout=None):
        seen["timeout"] = timeout
        time.sleep(0.2)                       # long enough that a deadline of 0, -1 or NaN read afterwards would abandon it
        return _Resp()

    flip = {"deadline": _OnceThenBad(2.0, bad), "timeout": _OnceThenBad(3.0, bad)}[attr]
    Client = type("Flip", (fc.FieldClient,), {attr: flip})
    c = Client("http://127.0.0.1:1", "a", "t", opener=opener, timeout=3.0, deadline=2.0)
    # the constructor wrote both attributes (resetting the counters); the first read in `_request` is the checked one
    assert c.check("x").decision == "ALLOW"
    assert seen["timeout"] == 3.0


# -- f: id allow-list and length -----------------------------------------------------------------------------------------

def _ev(h, e):
    return {"event_type": "usage.recorded", "agent_id": "agent-1", "ts": "2026-11-06T10:00:00Z", "hash": h,
            "payload": {"event_id": e, "model": "claude-sonnet-5-5", "input_tokens": 1, "output_tokens": 1}}


def _read(events):
    class R:
        status = 200
        headers = {}

        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self, n=-1): return json.dumps(events).encode()
    return fc.FieldClient("http://127.0.0.1:1", "agent-1", "t", opener=lambda req, timeout=None: R()).estate_usage(START, END)


#: (label, id). Every one is a PRINTABLE string (round 3's `isprintable` rule accepted it) except where noted.
INVISIBLE_OR_ODD = [
    ("129-chars", "a" * 129),
    ("1000-chars", "a" * 1000),
    ("hangul-filler-3164", "eㅤ"),
    ("hangul-choseong-filler-115f", "eᅟ"),
    ("hangul-jungseong-filler-1160", "eᅠ"),
    ("halfwidth-hangul-filler-ffa0", "eﾠ"),
    ("braille-blank-2800", "e⠀"),
    ("only-hangul-filler", "ㅤ"),
    ("combining-acute-Mn", "é"),
    ("devanagari-sign-Mc", "eः"),
    ("combining-circle-Me", "e⃝"),
    ("cyrillic-e-lookalike", "е"),
    ("slash", "e/1"),
    ("pipe", "e|1"),
    ("comma", "e,1"),
    ("quote", 'e"1'),
    ("soft-hyphen-Cf", "e­1"),            # already refused in round 3
    ("zero-width-space-Cf", "e​1"),       # already refused in round 3
    ("nbsp-Zs", "e 1"),                   # already refused in round 3
    ("private-use-Co", "e1"),            # already refused in round 3
    ("unassigned-Cn", "e͸1"),             # already refused in round 3
    ("trailing-newline", "e1\n"),              # already refused in round 3
]


@pytest.mark.parametrize("label,bad", INVISIBLE_OR_ODD, ids=[x[0] for x in INVISIBLE_OR_ODD])
def test_an_event_id_outside_the_allow_list_or_over_128_characters_fails_the_read(label, bad):
    with pytest.raises(fc.FieldClientError, match="payload.event_id"):
        _read([_ev("h1", bad)])


@pytest.mark.parametrize("label,bad", INVISIBLE_OR_ODD, ids=[x[0] for x in INVISIBLE_OR_ODD])
def test_a_hash_outside_the_allow_list_or_over_128_characters_fails_the_read(label, bad):
    with pytest.raises(fc.FieldClientError, match="hash"):
        _read([_ev(bad, "e1")])


def test_the_record_and_the_duplicate_check_agree_on_the_whole_id():
    """Round 3 kept `eid[:128]` in the record while the check compared the whole string: two ids that differ only after
    character 128 were distinct to the check and equal in the record. Now such an id is refused outright."""
    with pytest.raises(fc.FieldClientError, match="payload.event_id"):
        _read([_ev("h1", "a" * 128 + "x"), _ev("h2", "a" * 128 + "y")])


@pytest.mark.parametrize("good", ["e1", "E1", "a" * 128, "0b6c3f1e-4a52-4c8e-9d11-7e2f5a1b9c00", "a.b_c:d-e",
                                  "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"])
def test_the_real_id_shapes_and_the_128_boundary_are_read_whole(good):
    recs = _read([_ev("h1", good)])
    assert [r.event_id for r in recs] == [good]


def test_ids_the_real_services_make_match_the_allow_list():
    """The governor writes `str(uuid.uuid4())` and the ledger a sha256 hex digest (services/spend-governor core.py and
    api.py, services/sealed-ledger store.py): both are inside the allow-list at their real lengths."""
    import hashlib
    import uuid
    for _ in range(50):
        assert fc._clean_id(str(uuid.uuid4()))
    assert fc._clean_id(hashlib.sha256(b"x").hexdigest())
    assert fc._clean_id("a" * 128) and not fc._clean_id("a" * 129) and not fc._clean_id("")
    assert not fc._clean_id(None) and not fc._clean_id(1) and not fc._clean_id(b"e1")
