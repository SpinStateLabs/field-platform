"""field_agent.field_client.estate_usage: the cost-optimizer's own tests for it, ported (C-W7-09, ADR-0180 P1).

Source: ``SpinStateLabs/cost-optimizer`` ``tests/test_estate.py`` ``EstateUsageTests`` and the helpers it uses from
``tests/_fakes.py`` (``FakeNet``, ``ledger_event``, ``ledger_route``), at ``origin/main`` e60e9cc3 (the client file is
byte-identical to c67b650b, the commit ADR-0180 names). Changes from the source: the import path and patch target,
the FF-P2 constant written out, the loopback names. Every assertion is the source's except the three changed by
the C-W7-09 fix round (red-team F4a, ADR-0180 P7a): ``ledger_event`` gives each event its own hash (the source gave
every event the same one, which the duplicate rule now refuses), and an absent ``cache_read_tokens`` is read as not
computable instead of refusing the read (its new tests are in ``test_field_client_estate_usage_hardening.py``).
Fakes only, no network.
"""
import email.message
import io
import json
import unittest
import urllib.error
from datetime import datetime, timezone
from unittest import mock

from field_agent.field_client import FieldClient, FieldClientError

FIELD = "https://field.test"
LEDGER = f"{FIELD}/ledger/events"
TOKEN, SECRET = "tok-estate-TEST-never-shown", "field-secret-TEST-never-shown"
UTC = timezone.utc
START, END = datetime(2026, 11, 1, tzinfo=UTC), datetime(2026, 11, 8, tzinfo=UTC)


class _Resp:
    def __init__(self, status, body, headers=None):
        self.status, self._b = status, body
        self.headers = email.message.Message()  # what http.client gives: a case-insensitive message
        for k, v in (headers or {}).items():
            self.headers[k] = v

    def read(self, n=-1):
        return self._b if n is None or n < 0 else self._b[:n]

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeNet:
    def __init__(self):
        self.routes, self.seen = {}, []

    def route(self, method, url, status=200, body=None, headers=None):
        self.routes[(method, url)] = (status, body, headers or {})

    def __call__(self, req, timeout=None):
        url = req.full_url
        base = url.split("?", 1)[0]
        hdrs = {k.lower(): v for k, v in req.header_items()}
        body = json.loads(req.data) if req.data else None
        self.seen.append((req.get_method(), url, hdrs, body))
        hit = self.routes.get((req.get_method(), base))
        status, payload, headers = hit or (404, {"message": "no route"}, {})
        if isinstance(payload, Exception):
            raise payload
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        if status >= 300:
            m = email.message.Message()
            for k, v in headers.items():
                m[k] = v
            raise urllib.error.HTTPError(url, status, "fake", m, io.BytesIO(raw))
        return _Resp(status, raw, headers)


def ledger_event(agent="mkt-writer", model="claude-sonnet-5-5", ts="2026-11-06T10:00:00Z", inp=1000, out=200, cr=5000,
                 cw5=None, cw1=None, unsplit=None, note="SECRET-NOTE-CONTENT", **extra):
    """One sealed-ledger `usage.recorded` event. The note is free text that must never reach a record."""
    payload = {"event_id": f"evt-{agent}-{ts}", "model": model, "input_tokens": inp, "output_tokens": out,
               "cache_read_tokens": cr, "note": note, "cost_units": 1, "priced": True, "price_book": "anthropic-list-2026-10-27"}
    if cw5 is not None:
        payload["cache_write_5m_tokens"] = cw5
    if cw1 is not None:
        payload["cache_write_1h_tokens"] = cw1
    if unsplit is not None:
        payload["cache_write_tokens"] = unsplit
    return {"event_type": "usage.recorded", "agent_id": agent, "payload": payload, "hash": f"h-{agent}-{ts}", "prev_hash": "p" * 8,
            "ts": ts, **extra}


def ledger_route(net: FakeNet, events, status=200):
    net.route("GET", LEDGER, status, events)
    return net


def client(net, token=TOKEN, secret=SECRET):
    return FieldClient(FIELD, "cost-optimizer", token, shared_secret=secret, opener=net)


class EstateUsageTests(unittest.TestCase):
    def setUp(self):
        self.net = FakeNet()

    def test_happy_path_counts_only_and_secret_header(self):
        ledger_route(self.net, [ledger_event(), ledger_event(agent="vid-animator", model="claude-opus-5-5", ts="2026-11-06T11:00:00Z",
                                                            cw5=100, cw1=0),
                                ledger_event(ts="2026-10-30T10:00:00Z")])  # before the window
        recs = client(self.net).estate_usage(START, END)
        self.assertEqual([(r.agent_id, r.model, r.ff_p2) for r in recs],
                         [("mkt-writer", "claude-sonnet-5-5", True), ("vid-animator", "claude-opus-5-5", False)])
        self.assertEqual((recs[0].input_tokens, recs[0].output_tokens, recs[0].cache_read_tokens), (1000, 200, 5000))
        self.assertEqual(recs[0].not_computable, ("FF-P2: cache writes not recorded",))
        self.assertEqual((recs[1].cache_write_5m, recs[1].cache_write_1h, recs[1].not_computable), (100, 0, ()))
        self.assertEqual(recs[0].ts, datetime(2026, 11, 6, 10, tzinfo=UTC))
        method, url, headers, body = self.net.seen[-1]
        self.assertEqual((method, url), ("GET", f"{LEDGER}?event_type=usage.recorded"))
        self.assertEqual(headers.get("x-field-auth"), SECRET)
        self.assertIsNone(body)
        self.assertNotIn(TOKEN, json.dumps(self.net.seen))  # the token id never travels on a ledger read
        self.assertNotIn("SECRET-NOTE-CONTENT", repr(recs))  # the governor note is never read (rule 2)

    def test_window_and_timestamp_keys(self):
        ev = ledger_event(ts="2026-11-07T23:59:59Z")
        del ev["ts"]
        ev["payload"]["recorded_at"] = "2026-11-07T23:59:59Z"
        ledger_route(self.net, [ev, ledger_event(ts="2026-11-08T00:00:00Z")])
        recs = client(self.net).estate_usage(START, END)
        self.assertEqual(len(recs), 1)

    def test_every_fail_closed_path(self):
        bad_events = {
            "not a dict": ["x"],
            "other event type": [dict(ledger_event(), event_type="spend.recorded")],
            "no agent": [dict(ledger_event(), agent_id="")],
            "agent slash": [ledger_event(agent="../x")],
            "agent pipe": [ledger_event(agent="a | 1 | $9.99 |")],
            "agent space": [ledger_event(agent="mkt writer")],
            "agent leading dot": [ledger_event(agent=".hidden")],
            "agent too long": [ledger_event(agent="a" * 81)],
            "model markdown": [ledger_event(model="x | 1 | $9.99 |\n## 4")],
            "model space": [ledger_event(model="claude opus")],
            "model slash": [ledger_event(model="claude/opus")],
            "model dollar": [ledger_event(model="claude-opus-5-5$")],
            "duplicate event": [ledger_event(), ledger_event()],
            "duplicate hash only": [{**ledger_event(hash="h-dup"), "payload": {k: v for k, v in ledger_event()["payload"].items() if k != "event_id"}},
                                    {**ledger_event(agent="vid-animator", hash="h-dup"), "payload": {k: v for k, v in ledger_event()["payload"].items() if k != "event_id"}}],
            "no payload": [dict(ledger_event(), payload=None)],
            "no model": [ledger_event(model="")],
            "negative": [ledger_event(inp=-1)],
            "bool count": [ledger_event(out=True)],
            "float count": [ledger_event(cr=1.5)],
            "string count": [ledger_event(inp="1000")],
            "no timestamp": [{k: v for k, v in ledger_event().items() if k != "ts"}],
            "bad timestamp": [ledger_event(ts="yesterday")],
            "half split": [ledger_event(cw5=10)],
            "split and unsplit": [ledger_event(cw5=10, cw1=0, unsplit=10)],
            "negative cache write": [ledger_event(cw5=-1, cw1=0)],
        }
        for label, events in bad_events.items():
            ledger_route(self.net, events)
            with self.assertRaises(FieldClientError, msg=label) as cm:
                client(self.net).estate_usage(START, END)
            self.assertNotIn("SECRET-NOTE-CONTENT", str(cm.exception), label)
        for label, route in {"500": (500, {"detail": "down"}), "302": (302, {}), "401": (401, {}), "not json": (200, b"not json"),
                             "dict body": (200, {"items": []}), "null body": (200, b""), "unreachable": (200, OSError("refused"))}.items():
            self.net.route("GET", LEDGER, *route)
            with self.assertRaises(FieldClientError, msg=label) as cm:
                client(self.net).estate_usage(START, END)
            for s in (TOKEN, SECRET):
                self.assertNotIn(s, str(cm.exception))
        self.net.routes.clear()  # no route at all -> 404
        with self.assertRaises(FieldClientError):
            client(self.net).estate_usage(START, END)
        ledger_route(self.net, [ledger_event(), ledger_event(agent="b"), ledger_event(agent="c")])
        with mock.patch("field_agent.field_client.MAX_EVENTS", 2):
            with self.assertRaises(FieldClientError):
                client(self.net).estate_usage(START, END)

    def test_identifier_suffixes_accepted(self):
        ledger_route(self.net, [ledger_event(model="claude-opus-5-5[1m]"), ledger_event(model="claude-sonnet-5-5-20261001", agent="a.b_c-1",
                                                                                        ts="2026-11-06T11:00:00Z"),
                                ledger_event(model="anthropic:claude-haiku-5-5", agent="X9", ts="2026-11-06T12:00:00Z")])
        recs = client(self.net).estate_usage(START, END)
        self.assertEqual([(r.agent_id, r.model) for r in recs],
                         [("mkt-writer", "claude-opus-5-5[1m]"), ("a.b_c-1", "claude-sonnet-5-5-20261001"), ("X9", "anthropic:claude-haiku-5-5")])

    def test_paginated_or_short_counted_response_is_refused(self):
        events = [ledger_event(), ledger_event(agent="vid-animator")]
        for label, headers in {
            "Link next": {"Link": '<https://field.test/ledger/events?cursor=abc>; rel="next"'},
            "link next single quotes": {"link": "<https://field.test/ledger/events?cursor=abc>; rel='next'"},
            "X-Next-Cursor": {"X-Next-Cursor": "abc"},
            "x-continuation-token": {"x-continuation-token": "abc"},
            "all three": {"Link": '<https://field.test/ledger/events?cursor=abc>; rel="next"', "X-Next-Cursor": "abc", "X-Total-Count": "5000"},
            "total differs": {"X-Total-Count": "5000"},
            "total not a number": {"X-Total-Count": "many"},
        }.items():
            self.net.route("GET", LEDGER, 200, events, headers)
            with self.assertRaises(FieldClientError, msg=label) as cm:
                client(self.net).estate_usage(START, END)
            self.assertNotIn("abc", str(cm.exception), label)  # no header value in the error
        for headers in ({"X-Total-Count": "2"}, {"Link": '<https://field.test/ledger/events?cursor=0>; rel="prev"'}, {"Content-Type": "application/json"}):
            self.net.route("GET", LEDGER, 200, events, headers)
            self.assertEqual(len(client(self.net).estate_usage(START, END)), 2, headers)

    def test_unknown_sources_and_bad_window_refused_before_any_call(self):
        c = client(self.net)
        for source in ("governor", "none", "ledger"):
            with self.assertRaises(FieldClientError):
                c.estate_usage(START, END, source)
        with self.assertRaises(FieldClientError):
            c.estate_usage(END, START)
        with self.assertRaises(FieldClientError):
            c.estate_usage(datetime(2026, 11, 1), END)
        self.assertEqual(self.net.seen, [])

    def test_redirect_target_never_hit_and_prefix_override(self):
        self.net.route("GET", LEDGER, 302, {}, {"location": "https://evil.example/events"})
        with self.assertRaises(FieldClientError):
            client(self.net).estate_usage(START, END)
        self.assertEqual([u for m, u, h, b in self.net.seen if "evil" in u], [])
        c = FieldClient(FIELD, "cost-optimizer", TOKEN, SECRET, opener=self.net, prefixes={"ledger": "/sealed"})
        self.net.route("GET", f"{FIELD}/sealed/events", 200, [])
        self.assertEqual(c.estate_usage(START, END), [])
