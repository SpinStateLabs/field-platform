"""Runner for ``packages/field-agent/contract/field-client-vectors.json`` (C-W7-09, ADR-0180 P2, ADR-0179 S4/S5/S9).

Each vector is an estate (scripted answers per route) and a list of steps (a call on the client and what it must
yield: BLOCK, killed, Unmetered, Halted, Escalated, no re-check, or a hard failure), plus the exact requests the
client may make. A consumer that holds a copy of the client replays the same file through its own opener.

Two ways of playing the estate, so a vector is proven against the default transport and not only against a fake:
  opener  a scripted urllib-style opener in process (it raises HTTPError for any 3xx, as ``NO_REDIRECT`` does);
  socket  a loopback ``http.server`` reached through the client's DEFAULT opener (``NO_REDIRECT``, proxy off).

``test_the_real_apps_answer_as_the_vectors_say`` ties five scripted answers to what this repository's real sentinel,
spend-governor and kill-switch apps answer, so a vector cannot drift from the services it stands in for.
"""

from __future__ import annotations

import email.message
import io
import json
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
from collections import Counter
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from field_agent import field_client as fc

VECTORS_PATH = Path(__file__).resolve().parents[1] / "contract" / "field-client-vectors.json"
DOC = json.loads(VECTORS_PATH.read_text(encoding="utf-8"))
VECTORS = DOC["vectors"]
CLIENT0 = DOC["client"]
NO_ROUTE = {"status": 404, "body": {"detail": "no route"}}


# -- the file itself ----------------------------------------------------------------------------------------------

def test_the_file_is_versioned_named_test_only_and_covers_every_rule():
    assert isinstance(DOC["version"], int) and DOC["version"] >= 1
    assert "not a production, estate or operator value" in DOC["test_only"]
    ids = [v["id"] for v in VECTORS]
    assert len(ids) == len(set(ids))
    assert set(DOC["rules"]) == {v["rule"] for v in VECTORS} == {"R1", "R2", "R3", "R4", "R5", "U", "T"}
    assert DOC["version"] == 5 and {"2", "3", "4", "5"} <= set(DOC["changes"])            # ADR-0180 P5: a format change bumps the version
    assert DOC["limits"] == {"max_response_bytes": fc.MAX_RESPONSE_BYTES, "max_ledger_bytes": fc.MAX_LEDGER_BYTES,
                             "max_events": fc.MAX_EVENTS, "max_structure": fc.MAX_STRUCTURE, "max_count": fc.MAX_COUNT}


def test_the_file_carries_no_estate_app_host_or_path_names():
    """ADR-0180 P4a (public repository): no estate or app name, host path or token id."""
    text = VECTORS_PATH.read_text(encoding="utf-8")
    forbidden = re.compile(r"fly\.dev|\.netlify|ssl-fp|ff-int|force-field|cost-optimizer|notifyr|spinstate|defence-shield|"
                           r"[A-Za-z]:\\|/Users/|/home/|bearer |sk-[A-Za-z0-9]|ghp_", re.I)
    assert forbidden.findall(text) == []
    hosts = set(re.findall(r"https?://([A-Za-z0-9.\-\[\]:]+)", text))
    assert hosts <= {"estate.invalid", "127.0.0.1:18080", "localhost:18080"}, hosts


# -- playing the estate ---------------------------------------------------------------------------------------------

def eval_count(c) -> int:
    """A body_repeat count: a number, or a limit name plus an offset such as ``max_events+1``."""
    if isinstance(c, int):
        return c
    name, _, off = c.partition("+")
    return DOC["limits"][name] + int(off or 0)


def _header_pairs(headers) -> list:
    """An estate's headers: a dict, or a list of [name, value] pairs so that a header can repeat (format version 2)."""
    return list(headers.items()) if isinstance(headers, dict) else [tuple(p) for p in headers]


def _body_bytes(spec: dict) -> bytes:
    if "body_repeat" in spec:
        r = spec["body_repeat"]
        n = int(eval_count(r["count"]))
        raw = b"[" + b",".join([json.dumps(r["item"]).encode()] * n) + b"]"
    elif "body_raw" in spec:
        raw = spec["body_raw"].encode()
    elif spec.get("body") is None:
        raw = b""
    else:
        raw = json.dumps(spec["body"]).encode()
    pad = spec.get("body_pad_to")
    if pad:
        size = {"max_response_bytes": DOC["limits"]["max_response_bytes"],
                "max_response_bytes+1": DOC["limits"]["max_response_bytes"] + 1,
                "max_ledger_bytes": DOC["limits"]["max_ledger_bytes"],
                "max_ledger_bytes+1": DOC["limits"]["max_ledger_bytes"] + 1}[pad]
        assert len(raw) < size
        raw += b" " * (size - len(raw))
    return raw


class Estate:
    """The scripted routes and a record of every request that reached it."""

    def __init__(self, routes: dict):
        self.routes, self.seen = routes, []

    def answer(self, method: str, target: str, headers: dict, body):
        key = f"{method} {target}"
        self.seen.append({"key": key, "headers": {k.lower(): v for k, v in headers.items()}, "body": body})
        return self.routes.get(key, NO_ROUTE)


class _Resp:
    def __init__(self, status, raw, headers, drip=None):
        self.status, self._raw, self._drip = status, raw, drip
        self.headers = email.message.Message()
        for k, v in _header_pairs(headers):
            self.headers[k] = v          # Message appends: a repeated header stays repeated

    def read(self, n=-1):
        if self._drip:                   # a reply that arrives a byte per interval: the whole read takes this long
            time.sleep(self._drip["interval"] * len(self._raw))
        return self._raw if n is None or n < 0 else self._raw[:n]

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class ScriptedOpener:
    def __init__(self, estate: Estate):
        self.estate = estate

    def __call__(self, req, timeout=None):
        u = urllib.parse.urlsplit(req.full_url)
        target = u.path + (f"?{u.query}" if u.query else "")
        body = json.loads(req.data) if req.data else None
        spec = self.estate.answer(req.get_method(), target, dict(req.header_items()), body)
        if spec.get("transport") == "error":
            raise OSError("vector transport error")
        raw, headers, status = _body_bytes(spec), spec.get("headers", {}), spec["status"]
        if status >= 300:                                    # what NO_REDIRECT does: a 3xx is an HTTPError, never followed
            m = email.message.Message()
            for k, v in _header_pairs(headers):
                m[k] = v
            raise urllib.error.HTTPError(req.full_url, status, "vector", m, io.BytesIO(raw))
        return _Resp(status, raw, headers, spec.get("drip"))


class SocketEstate:
    def __init__(self, estate: Estate):
        outer = estate

        class H(BaseHTTPRequestHandler):
            def _do(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n)) if n else None
                spec = outer.answer(self.command, self.path, dict(self.headers), body)
                if spec.get("transport") == "error":
                    self.connection.shutdown(socket.SHUT_RDWR)
                    return
                raw = _body_bytes(spec)
                self.send_response(spec["status"])
                for k, v in _header_pairs(spec.get("headers", {})):
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                drip = spec.get("drip")
                try:
                    if drip:                     # a byte per interval: no single socket wait ever times out
                        self.wfile.flush()
                        for i in range(len(raw)):
                            self.wfile.write(raw[i:i + 1])
                            self.wfile.flush()
                            time.sleep(drip["interval"])
                    else:
                        self.wfile.write(raw)
                except OSError:              # the client gave up at its deadline
                    pass

            do_GET = do_POST = _do

            def log_message(self, *a):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.server.daemon_threads = True
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


# -- running a vector -----------------------------------------------------------------------------------------------

def _build(overrides: dict, base_url: str, opener=None) -> fc.FieldClient:
    cfg = {**CLIENT0, **overrides}
    kw = {"timeout": cfg.get("timeout", 10.0)}
    if "deadline" in cfg:
        kw["deadline"] = cfg["deadline"]
    if cfg.get("prefixes"):
        kw["prefixes"] = cfg["prefixes"]
    if opener is not None:
        kw["opener"] = opener
    return fc.FieldClient(overrides.get("base_url", base_url), cfg["agent_id"], cfg["token_id"],
                          shared_secret=cfg.get("shared_secret"), **kw)


def _subset(got: dict, want: dict, where: str):
    for k, v in want.items():
        assert got.get(k) == v, f"{where}: {k}: got {got.get(k)!r}, want {v!r}"


def _verdict_dict(v: fc.Verdict) -> dict:
    return {"decision": v.decision, "clause_id": v.clause_id, "reason": v.reason}


def _record_dict(r: fc.UsageRecord) -> dict:
    return {"agent_id": r.agent_id, "model": r.model, "input_tokens": r.input_tokens, "output_tokens": r.output_tokens,
            "cache_read_tokens": r.cache_read_tokens, "cache_write_5m": r.cache_write_5m, "cache_write_1h": r.cache_write_1h,
            "cache_write_unsplit": r.cache_write_unsplit, "event_id": r.event_id,
            "ts": r.ts.strftime("%Y-%m-%dT%H:%M:%SZ"), "not_computable": list(r.not_computable)}


def _when(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def _run_step(c: fc.FieldClient, step: dict, where: str):
    t0 = time.monotonic()
    try:
        _run_step_inner(c, step, where)
    finally:
        if "within_seconds" in step:     # a step that must end by its deadline, not when the server stops dripping
            assert time.monotonic() - t0 < step["within_seconds"], f"{where}: took longer than {step['within_seconds']} s"


def _run_step_inner(c: fc.FieldClient, step: dict, where: str):
    call, want_raise = step["call"], step.get("raises")
    try:
        if call == "check":
            got = _verdict_dict(c.check(*step["args"]))
        elif call == "killed":
            got = c.killed()
        elif call == "guard":
            got = _verdict_dict(c.guard(*step["args"]))
        elif call == "report_usage":
            got = c.report_usage(*step["args"])
        elif call == "estate_usage":
            a = step["args"]
            got = [_record_dict(r) for r in c.estate_usage(_when(a["start"]), _when(a["end"]), *([a["source"]] if "source" in a else []))]
        else:
            raise AssertionError(f"{where}: unknown call {call!r}")
    except Exception as exc:  # noqa: BLE001 - the vector names the class it expects
        assert want_raise, f"{where}: unexpected {type(exc).__name__}: {exc}"
        assert type(exc).__name__ == want_raise, f"{where}: raised {type(exc).__name__}, want {want_raise}: {exc}"
        text = str(exc)
        for s in step.get("message_contains", []):
            assert s in text, f"{where}: {s!r} not in {text!r}"
        for s in step.get("message_excludes", []) + [CLIENT0["shared_secret"], CLIENT0["token_id"]]:
            assert s not in text, f"{where}: {s!r} leaked into {text!r}"
        if "verdict" in step:
            v = getattr(exc, "verdict", "absent")
            if step["verdict"] is None:
                assert v is None, f"{where}: want no verdict (not re-checked), got {v!r}"
            else:
                assert v is not None and v != "absent", where
                _subset(_verdict_dict(v), step["verdict"], where)
        return
    assert not want_raise, f"{where}: expected {want_raise}, got {got!r}"
    want = step.get("returns")
    if isinstance(want, dict):
        _subset(got, want, where)
    else:
        assert got == want, f"{where}: got {got!r}, want {want!r}"


def _check_requests(vec: dict, estate: Estate):
    keys = Counter(s["key"] for s in estate.seen)
    if "requests" in vec:
        assert dict(keys) == vec["requests"], f"{vec['id']}: requests {dict(keys)} != {vec['requests']}"
    for never in vec.get("never_requested", []):
        assert never not in keys, f"{vec['id']}: {never} was requested"
    for s in estate.seen:
        assert s["headers"].get("x-field-auth") == CLIENT0["shared_secret"], f"{vec['id']}: secret header missing"
        if s["key"] == "POST /sentinel/check":
            cfg = {**CLIENT0, **vec.get("client", {})}
            assert set(s["body"]) == {"agent_id", "action", "token_id"} and s["body"]["token_id"] == cfg["token_id"]
    if vec.get("token_never_sent"):
        assert CLIENT0["token_id"] not in json.dumps(estate.seen)
    for key, checks in vec.get("sent_body_checks", {}).items():
        bodies = [s["body"] for s in estate.seen if s["key"] == key]
        assert bodies and all(len(b["note"]) == checks["note_length"] for b in bodies)


@pytest.mark.parametrize("mode", ["opener", "socket"])
@pytest.mark.parametrize("vec", [v for v in VECTORS if not v.get("construct_only")], ids=lambda v: v["id"])
def test_vector(vec, mode):
    estate = Estate(vec["estate"])
    overrides = vec.get("client", {})
    server = SocketEstate(estate) if mode == "socket" else None
    try:
        if server:
            c = _build(overrides, server.base)
        else:
            c = _build(overrides, CLIENT0["base_url"], opener=ScriptedOpener(estate))
        for i, step in enumerate(vec["steps"]):
            _run_step(c, step, f"{vec['id']} step {i} ({mode})")
        _check_requests(vec, estate)
    finally:
        if server:
            server.close()


@pytest.mark.parametrize("vec", [v for v in VECTORS if v.get("construct_only")], ids=lambda v: v["id"])
def test_construction_vectors(vec):
    for i, step in enumerate(vec["steps"]):
        cfg = step["client"]
        try:
            _build(cfg, cfg["base_url"], opener=lambda *a, **k: None)
        except ValueError:
            assert step.get("raises") == "ValueError", f"{vec['id']} step {i}: {cfg} was refused"
        else:
            assert "raises" not in step, f"{vec['id']} step {i}: {cfg} was accepted"


def test_every_vector_assertion_can_fail():
    """A runner that passes everything proves nothing: flip one expectation in each family and see it fail."""
    for vid, mutate in [("r1-sentinel-500", lambda v: v["steps"][0]["returns"].update(decision="ALLOW")),
                        ("r2-killed-true", lambda v: v["steps"][0].update(returns=False)),
                        ("r3-no-cap-404", lambda v: v["steps"][0].update(raises="Blocked")),
                        ("r5-escalate-not-rechecked", lambda v: v.update(requests={"POST /sentinel/check": 2, "GET /killswitch/heartbeat/vector-agent": 3})),
                        ("u-happy-counts-only", lambda v: v["steps"][0]["returns"][0].update(input_tokens=1))]:
        vec = json.loads(json.dumps(next(v for v in VECTORS if v["id"] == vid)))
        mutate(vec)
        with pytest.raises(AssertionError):
            _play(vec)


def _play(vec):
    estate = Estate(vec["estate"])
    c = _build(vec.get("client", {}), CLIENT0["base_url"], opener=ScriptedOpener(estate))
    for i, step in enumerate(vec["steps"]):
        _run_step(c, step, f"{vec['id']} step {i}")
    _check_requests(vec, estate)


# -- the vectors against this repository's real services -----------------------------------------------------------------

def _scripted(vec_id: str, key: str) -> dict:
    return next(v for v in VECTORS if v["id"] == vec_id)["estate"][key]


def test_the_real_apps_answer_as_the_vectors_say(stack):
    from tests.conftest import AGENT_ID

    token = stack.mint_token()
    stack.set_cap()
    sent = lambda action, tok=token, agent=AGENT_ID: stack.sentinel.post(  # noqa: E731
        "/check", json={"agent_id": agent, "action": action, "token_id": tok})
    # R1: an out-of-scope action is BLOCK with clause D.scope
    r = sent("transfer funds")
    want = _scripted("r1-block-raises-blocked-with-clause", "POST /sentinel/check")
    assert r.status_code == want["status"] and {k: r.json()[k] for k in want["body"]} == want["body"]
    # R1/R5: an in-scope action that needs a human is ESCALATE with E.escalation_trigger
    r = sent("send invoice email")
    want = _scripted("r5-escalate-not-rechecked", "POST /sentinel/check")
    assert r.status_code == want["status"] and {k: r.json()[k] for k in want["body"]} == want["body"]
    # R1: an in-scope action is ALLOW
    r = sent("draft invoices")
    want = _scripted("r1-allow", "POST /sentinel/check")
    assert r.status_code == want["status"] and r.json()["decision"] == want["body"]["decision"]
    # R4: an agent id the kill-switch has never seen is killed=true, status unregistered
    r = stack.killswitch.get("/heartbeat/never-registered")
    want = _scripted("r4-unknown-agent-halts-before-any-check", "GET /killswitch/heartbeat/vector-agent")
    assert r.status_code == want["status"] and {k: r.json()[k] for k in want["body"]} == want["body"]
    # R2: a registered, alive agent is killed=false
    r = stack.killswitch.get(f"/heartbeat/{AGENT_ID}")
    want = _scripted("r2-alive-only-on-explicit-false", "GET /killswitch/heartbeat/vector-agent")
    assert r.status_code == want["status"] and r.json()["killed"] == want["body"]["killed"]
    # R3: a usage POST for an agent with no cap is 404 (and for one with a cap, accepted with 200 or 201)
    r = stack.governor.post("/usage", json={"agent_id": "no-cap-agent", "model": "claude-haiku-4-5", "input_tokens": 1,
                                            "output_tokens": 1, "cache_read_tokens": 0, "note": ""})
    assert r.status_code == _scripted("r3-no-cap-404", "POST /governor/usage")["status"]
    r = stack.governor.post("/usage", json={"agent_id": AGENT_ID, "model": "claude-haiku-4-5", "input_tokens": 1,
                                            "output_tokens": 1, "cache_read_tokens": 0, "note": ""})
    assert r.status_code in (200, 201)
