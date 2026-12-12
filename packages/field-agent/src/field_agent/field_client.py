"""Stdlib-only, fail-closed FIELD client for an agent that cannot use the facade.

Lifted from ``SpinStateLabs/cost-optimizer`` ``src/cost_optimizer/field_client.py``
(with its ``safe_http.py`` helpers) at commit 817aace, decision P28(c), so that the
next FIELD-guarded gateway (pattern D of the Claude Platform deploy guide: an
MCP gateway that calls ``guard()`` before every tool it serves) does not
re-implement the five rules. Behaviour is unchanged from the source; the tests
in ``tests/test_field_client.py`` are the source's tests plus contract tests
against this repo's real sentinel, spend-governor and kill-switch apps.

``FieldAgent`` (``field_agent.agent``) remains the SDK's main path: httpx,
per-service URLs, the sentinel's own ``Governor`` classes. ``FieldClient`` is the
smaller alternative for a process that talks to one path-routed estate URL and
wants nothing but the standard library inside this module. It ports the five
rules every non-SDK client must implement
(``plugins/field-agent/skills/field-agent/rest-api.md``):

1. unreachable sentinel, or any non-200 on /check  -> BLOCK
2. unreachable kill-switch, or non-200 heartbeat    -> killed
3. failed usage POST (incl. the no-cap 404)         -> unmetered: stop, never continue silently
4. killed=true for an unknown agent id              -> halt
5. ESCALATE is never retried until ALLOW            -> a human has the item

Paths assume the estate's path-routed proxy (/sentinel, /governor, /killswitch), as on
the GB10 and Fly estates; override with ``prefixes`` if an estate differs.

Whole-call deadline (C-W7-09 fix rounds, red-team F6): every call, not only ``estate_usage``, ends by ``deadline`` seconds
(default: the ``timeout``), however the reply arrives; ``timeout`` alone is a per-socket wait and a server that sends a
byte at a time never trips it. A call past its deadline is the same failure as an unreachable estate (BLOCK, killed,
Unmetered, FieldClientError). The call runs in a daemon thread that is abandoned at the deadline. The abandoned thread is
ended without closing anything it might still be using (round 4): the default opener hands every socket its connections
create to the call (a TLS socket is registered before its handshake runs), the deadline SHUTS them down (``shutdown``
only; the descriptor is never closed or detached from another thread, because an ``ssl.SSLObject`` keeps the descriptor
number and a number closed and reused by an unrelated connection would be read and written by the abandoned thread), and
each of those sockets waits in ticks of 0.1 s (``_POLL``) that look at the call's abort flag, repeated until ``timeout``
has passed, so the thread ends by itself within about one tick of the deadline on every platform, including Windows where
``shutdown`` does not wake a silent peer's wait. The thread then closes its own socket as its call unwinds. What the
deadline cannot interrupt, and so what can outlive it: (1) a DNS lookup or a TCP connect that has not finished (one
blocking call: it ends at its own ``timeout``, once per address tried; on Windows ``localhost`` is tried as ``::1`` first
and then as ``127.0.0.1``, so a stalled ``::1`` connect can use up to ``timeout`` before the IPv4 try starts); (2) a send
blocked on a full buffer (up to ``timeout``; a request is a few hundred bytes); (3) a custom opener that hangs before it
returns (below). In each case the CALL still fails closed at the deadline; only the abandoned daemon thread lives on, and
only until its own ``timeout``. An injected opener is called as given: only a reply it has already returned can be
aborted, so a custom opener that hangs before it returns leaves its thread to its own timeout (residual). ``deadline`` and
``timeout`` are read once per call into locals, validated, and only the locals used (a property that answers differently
on each read cannot make the checked value differ from the used one). A ``deadline`` or ``timeout`` above
``threading.TIMEOUT_MAX`` is refused at construction (F6a); both are also checked on every call, so one reassigned
afterwards to None, NaN, zero, a negative, a bool or a too-long value is an unreachable estate, never an unbounded wait.

Hardening: redirects are never followed (a 3xx is a failure); any transport or parse
error is a failure; an action that was escalated once is not re-checked by the same
client (rule 5 across calls); the shared secret is only sent over https, or plain http
to a loopback or private-network address (the GB10 LAN estate).

``estate_usage(start, end)`` is one read, added from cost-optimizer (C-W7-09, ADR-0180 P1): the usage records of
every agent on the estate, from the sealed ledger. The same fail-closed rules apply, and a body that does not
match the expected shape is a hard failure (``FieldClientError``) with no partial data. The caller guards it under
its own action scope first. Its response cap is larger than the other calls' (``MAX_LEDGER_BYTES``): a list of
events cannot fit in 64 KiB; a reply over that cap is refused, never truncated.

What this module does NOT do: it sends no operator identity headers, holds no
token beyond the opaque ``token_id`` it is given, never retries, never sleeps,
and makes no request other than the four it documents (``POST /check``,
``GET /heartbeat/{agent}``, ``POST /usage``, and for ``estate_usage`` only
``GET /events?event_type=usage.recorded``), each only when the caller asks.

Published vectors: ``packages/field-agent/contract/field-client-vectors.json`` holds, for each rule and the usage
read, the request and response that must yield BLOCK, killed, stop, halt, no re-check or a hard failure. A copy
of this file elsewhere is held to those vectors (ADR-0179 S5, S9).
"""
from __future__ import annotations

import http.client
import ipaddress
import json
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone

try:                                  # a Python built without TLS has no https to guard
    import ssl
except ImportError:  # pragma: no cover
    ssl = None

__all__ = [
    "DECISIONS",
    "DEFAULT_PREFIXES",
    "NO_REDIRECT",
    "Blocked",
    "Escalated",
    "FieldClient",
    "FieldClientError",
    "FieldStop",
    "Halted",
    "Unmetered",
    "UsageRecord",
    "Verdict",
    "status_of",
]

DECISIONS = {"ALLOW", "BLOCK", "ESCALATE"}
# /ledger is the sealed-ledger's prefix by analogy with the three verified ones; an estate that differs overrides it.
DEFAULT_PREFIXES = {"sentinel": "/sentinel", "governor": "/governor", "killswitch": "/killswitch", "ledger": "/ledger"}
USAGE_EVENT = "usage.recorded"
MAX_EVENTS = 200_000
#: A safety bound, not a business number: the most JSON values a ledger reply may hold, checked by counting `,` in the
#: raw bytes BEFORE any parse (every extra array element or object member costs one comma), so a body of millions of
#: `{}` that fits under MAX_LEDGER_BYTES is refused without being built (red-team F5). 16 = MAX_EVENTS events at up to
#: 16 separators each; a real event (event + payload, about 14) fits.
MAX_STRUCTURE = MAX_EVENTS * 16
#: A safety bound: the largest token count accepted. It is the spend-governor's own bound on a usage count
#: (``spend_governor.core.MAX_AMOUNT``, which its UsageRequest enforces); a larger value cannot have come from the
#: governor, so it is refused, not summed (red-team F9). ``tests/test_field_client_estate_usage_hardening.py`` holds the
#: two equal.
MAX_COUNT = 10**12
_TS_KEYS = ("ts", "timestamp", "recorded_at", "created_at")
# Other agents' governor records are untrusted input that ends up as snapshot keys and report cells: both ids must be
# identifiers, never free text (no `|`, newline, `$`, space, `/`). The model id also allows a date suffix, a `:`
# provider prefix and the `[1m]` context suffix.
_AGENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
_MODEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:\[\]-]{0,79}$")
# A response that says it is one page of more, or that the ledger holds more events than it returned.
_NEXT_PAGE_HEADERS = {"x-next-cursor", "next-cursor", "x-next-page", "x-continuation-token", "x-cursor"}
_ASCII_DIGITS = re.compile(r"[0-9]{1,15}")
#: Ledger hash and governor event id (F4a): explicit ASCII classes (not ``\w``), at most _ID_MAX characters.
_ID_MAX = 128
_ID = re.compile(r"[A-Za-z0-9._:-]{1,%d}" % _ID_MAX)


# -- an opener that never follows redirects (source: cost_optimizer/safe_http.py) --
#
# urllib's default opener follows 3xx and re-sends request headers, so a redirect could
# carry the FIELD secret to another endpoint or host, or turn a refused check into an
# apparent ALLOW. FieldClient uses NO_REDIRECT by default: a 3xx surfaces as an
# HTTPError and is handled as a failure (fail closed).

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None


# An empty ProxyHandler replaces urllib's default one, which reads http_proxy / HTTPS_PROXY /
# ALL_PROXY from the environment AT IMPORT: x-field-auth (the shared secret) must go to the
# FIELD estate only, never to a proxy configured for the process (reviewer C-41, proven).
NO_REDIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect()).open

#: A reply larger than this is refused, not read into memory (reviewer C-41 finding 2).
MAX_RESPONSE_BYTES = 64 * 1024
#: The cap for ``estate_usage`` only: a list of ledger events. Larger is refused, as above (never truncated).
MAX_LEDGER_BYTES = 64 << 20


def status_of(resp) -> int | None:
    code = getattr(resp, "status", None)
    if code is None and hasattr(resp, "getcode"):
        code = resp.getcode()
    return code if isinstance(code, int) else None


# -- verdicts and stops ---------------------------------------------------------

@dataclass(frozen=True)
class Verdict:
    decision: str
    clause_id: str | None = None
    reason: str | None = None

    @property
    def allowed(self) -> bool:
        return self.decision == "ALLOW"


class FieldStop(Exception):
    def __init__(self, message: str, verdict: Verdict | None = None):
        super().__init__(message)
        self.verdict = verdict


class Blocked(FieldStop):
    pass


class Escalated(FieldStop):
    """A human now holds the item. Do not retry (rule 5)."""


class Halted(FieldStop):
    pass


class Unmetered(FieldStop):
    pass


class FieldClientError(FieldStop):
    """An estate read that failed or returned an unexpected shape. Nothing was read (no partial data)."""


class _Unreachable(Exception):
    pass


class _Refused(_Unreachable):
    """A reply that was received and refused before any parse (too complex); never raised by the three small calls."""


@dataclass(frozen=True)
class UsageRecord:
    """One `usage.recorded` event of the estate ledger: counts only, never the governor `note`.

    `cache_read_tokens` is None when the event carries no cache-read count (ADR-0180 P7a: the governor's
    `usage.recorded` payload does not have one today): no zero is assumed and the record's USD is not computable
    (`cache_read_not_computable`). `cache_write_5m` / `cache_write_1h` are None when the record has no cache-write
    fields (FF-P2): the record's USD is then not computable. `cache_write_unsplit` is set when the ledger gave one
    undivided cache-write count. A count that is present but invalid is never a None: it fails the whole read.
    """
    agent_id: str
    model: str
    ts: datetime
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int | None
    cache_write_5m: int | None = None
    cache_write_1h: int | None = None
    cache_write_unsplit: int | None = None
    event_id: str | None = None

    @property
    def ff_p2(self) -> bool:
        return self.cache_write_5m is None and self.cache_write_1h is None and self.cache_write_unsplit is None

    @property
    def cache_read_not_computable(self) -> bool:
        return self.cache_read_tokens is None

    @property
    def not_computable(self) -> tuple[str, ...]:
        out = ("ADR-0180 P7a: cache reads not recorded",) if self.cache_read_not_computable else ()
        return out + (("FF-P2: cache writes not recorded",) if self.ff_p2 else ())


class FieldClient:
    def __init__(self, base_url: str, agent_id: str, token_id: str, shared_secret: str | None = None,
                 timeout: float = 10.0, opener=NO_REDIRECT, prefixes: dict | None = None,
                 deadline: float | None = None):
        if not (base_url and agent_id and token_id):
            raise ValueError("base_url, agent_id and token_id are required")
        u = urllib.parse.urlparse(base_url)
        # urllib's default opener also opens file:, ftp: and data: URLs, so a misconfigured base_url such as
        # file:///srv/estate would read a LOCAL FILE as the sentinel's answer and defeat every fail-closed rule.
        if u.scheme not in ("http", "https") or not u.hostname:
            raise ValueError("base_url must be an http:// or https:// URL with a host")
        if shared_secret and u.scheme != "https" and not _private_host(u.hostname):
            raise ValueError("the shared secret is only sent over https (or http to a loopback/private address)")
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 < timeout <= threading.TIMEOUT_MAX:
            # None means "no timeout" to urllib (a stalled peer would block check() and killed() for ever); NaN and inf the
            # same; above threading.TIMEOUT_MAX (the platform's longest wait) a join would raise OverflowError (F6a)
            raise ValueError("timeout must be a finite number of seconds greater than 0 and at most threading.TIMEOUT_MAX")
        if deadline is None:
            deadline = timeout   # no new number: a call may take no longer in total than one socket wait (red-team F6)
        if isinstance(deadline, bool) or not isinstance(deadline, (int, float)) or not 0 < deadline <= threading.TIMEOUT_MAX:
            raise ValueError("deadline must be a finite number of seconds greater than 0 and at most threading.TIMEOUT_MAX")
        self.base_url = base_url.rstrip("/")
        self.deadline = deadline
        self.agent_id = agent_id
        self._token_id = token_id
        self._secret = shared_secret
        self.timeout = timeout
        self._open = opener
        self.prefixes = {**DEFAULT_PREFIXES, **(prefixes or {})}
        self._escalated: set[str] = set()

    def __repr__(self) -> str:  # never show the token or the secret
        return f"FieldClient(base_url={self.base_url!r}, agent_id={self.agent_id!r})"

    def _request(self, method: str, service: str, path: str, body: dict | None = None,
                 max_bytes: int = MAX_RESPONSE_BYTES, max_structure: int | None = None) -> tuple[int, object, list]:
        """One call; (status, parsed JSON or None, response headers as (lower-case name, value) pairs, repeats kept).
        A 3xx or any non-2xx is returned as its status with None and no headers (an HTTPError's headers are not read:
        its body is never a result). Every transport check is here, so every call goes through it: scheme, same host,
        no redirect, no proxy, the read cap, and a whole-call deadline (the per-socket timeout alone lets a server that
        sends a byte at a time hold the call for ever). A JSON object with a repeated key is not a result (F7)."""
        headers = {"content-type": "application/json"}
        if self._secret:
            headers["x-field-auth"] = self._secret
        data = json.dumps(body).encode() if body is not None else None
        url = f"{self.base_url}{self.prefixes[service]}{path}"
        sent, base = urllib.parse.urlsplit(url), urllib.parse.urlsplit(self.base_url)
        if sent.scheme not in ("http", "https"):
            raise _Unreachable(service)  # belt and braces: whatever got into base_url or a prefix, never file:/ftp:/data:
        # F-R656-1: a prefix such as "@evil.example" turns "http://127.0.0.1:8080@evil.example/check" into a request to
        # another host, carrying the shared secret. The request must go to the base URL's own scheme, host and port.
        try:
            same = (sent.scheme, sent.hostname, sent.port) == (base.scheme, base.hostname, base.port)
        except ValueError:                              # an unparsable port
            same = False
        if not same:
            raise _Unreachable(service)
        # `deadline` and `timeout` are public attributes and can be reassigned after construction (from another thread, or by a
        # property that answers differently each time it is read): read each ONCE into a local, validate that local, and use
        # only the locals below, so the value that was checked is the value that is used (no check-then-use gap). A None, NaN,
        # bool, zero, negative or over-long value is the same failure as an unreachable estate (a join(None) would wait for
        # ever).
        deadline, timeout = self.deadline, self.timeout
        for wait in (deadline, timeout):
            if isinstance(wait, bool) or not isinstance(wait, (int, float)) or not 0 < wait <= threading.TIMEOUT_MAX:
                raise _Unreachable(service)
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        box: dict = {}
        sink = _SocketSink()
        # The default opener is rebuilt per call with connection classes that hand every socket they create to `sink`, so
        # the deadline can shut a socket that exists before any header has been read (F6b). An injected opener is called
        # as given (the tests inject scripted ones): only a reply it has already returned can be aborted.
        opener = _capturing_opener(sink) if self._open is NO_REDIRECT else self._open

        def work():
            try:
                with opener(req, timeout=timeout) as resp:
                    box["resp"] = resp
                    status, raw = status_of(resp), resp.read(max_bytes + 1)
                    box["out"] = (status, raw, _headers(resp))
            except urllib.error.HTTPError as e:  # includes every 3xx: redirects are never followed
                e.close()
                box["out"] = (e.code, None, [])
            except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, ValueError):
                box["failed"] = True
            except BaseException:  # noqa: BLE001 - whatever else an opener raises is a failure, never a result
                box["failed"] = True

        t = threading.Thread(target=work, name="field-client-call", daemon=True)
        try:
            t.start()
        except RuntimeError:
            raise _Unreachable(service) from None
        try:
            t.join(deadline)
        except (OverflowError, ValueError, TypeError):  # a deadline the platform cannot wait for: fail closed (F6a)
            sink.abort()
            _abort(box.get("resp"))
            raise _Unreachable(service) from None
        if t.is_alive():  # the deadline: abandon the call; shut its socket(s) so the thread ends (F6b)
            sink.abort()
            _abort(box.get("resp"))
            raise _Unreachable(service)
        if box.get("failed") or "out" not in box:
            raise _Unreachable(service)
        status, raw, resp_headers = box["out"]
        if raw is None:
            return status, None, []
        if len(raw) > max_bytes:
            raw = b""                              # refused: no body, so every rule fails closed
        elif max_structure is not None and raw.count(b",") > max_structure:
            raise _Refused(service)                # too many values to build: refused before any parse (F5)
        try:
            parsed = json.loads(raw, object_pairs_hook=_no_duplicate_keys) if raw else None
        except (ValueError, RecursionError):
            parsed = None
        return (status if status is not None else -1), parsed, resp_headers

    def _call(self, method: str, service: str, path: str, body: dict | None = None) -> tuple[int, dict | None]:
        status, parsed, _ = self._request(method, service, path, body)
        return status, parsed if isinstance(parsed, dict) else None

    def check(self, action: str) -> Verdict:
        """Rule 1: anything but a well-formed 200 verdict is BLOCK."""
        try:
            status, body = self._call("POST", "sentinel", "/check",
                                      {"agent_id": self.agent_id, "action": action, "token_id": self._token_id})
        except _Unreachable:
            return Verdict("BLOCK", reason="sentinel unreachable")
        if status != 200:
            return Verdict("BLOCK", reason=f"sentinel HTTP {status}")
        decision = (body or {}).get("decision")
        if not isinstance(decision, str) or decision not in DECISIONS:
            return Verdict("BLOCK", reason="unrecognised verdict")
        clause = (body or {}).get("clause_id")
        return Verdict(decision, clause[:80] if isinstance(clause, str) and clause.isprintable() else None)

    def killed(self) -> bool:
        """Rules 2 and 4: only an explicit killed=false from a 200 means alive."""
        try:
            status, body = self._call("GET", "killswitch", f"/heartbeat/{urllib.parse.quote(self.agent_id, safe='')}")
        except _Unreachable:
            return True
        return not (status == 200 and body is not None and body.get("killed") is False)

    def report_usage(self, model: str, input_tokens: int, output_tokens: int, cache_read_tokens: int = 0,
                     note: str = "") -> None:
        """Rule 3: raise Unmetered unless the governor accepted the record."""
        counts = (input_tokens, output_tokens, cache_read_tokens)
        if not (isinstance(model, str) and model) or any(isinstance(c, bool) or not isinstance(c, int) or c < 0 for c in counts):
            raise Unmetered("invalid usage record: spend is unmetered")
        note = note if isinstance(note, str) else ""
        try:
            status, _ = self._call("POST", "governor", "/usage", {
                "agent_id": self.agent_id, "model": model, "input_tokens": int(input_tokens),
                "output_tokens": int(output_tokens), "cache_read_tokens": int(cache_read_tokens), "note": note[:200]})
        except _Unreachable:
            raise Unmetered("spend-governor unreachable: spend is unmetered") from None
        if status not in (200, 201):
            raise Unmetered(f"spend-governor HTTP {status}: spend is unmetered (404 = no cap)")

    def estate_usage(self, start: datetime, end: datetime, source: str = "sealed-ledger") -> list[UsageRecord]:
        """Every agent's `usage.recorded` events on the estate with start <= ts < end (UTC).

        Shape implemented (from the sealed-ledger's own tests and app, and the contract test in
        tests/test_field_client.py): `GET {ledger}/events?event_type=usage.recorded` -> a JSON list of events
        `{event_type, agent_id, payload, hash, prev_hash, <timestamp>}` where payload is the governor's usage record
        `{model, input_tokens, output_tokens, cache_read_tokens, ...}`. The event timestamp key
        (`ts` | `timestamp` | `recorded_at` | `created_at`, event or payload level) is read from either level.
        Cache-read and cache-write fields do not exist today (ADR-0180 P7a, FF-P2): an absent `cache_read_tokens` makes
        that record's `cache_read_tokens` None (not computable; no zero is assumed); a present one must be a valid count.
        When the governor gains the cache-write fields they are read as
        `cache_write_5m_tokens` + `cache_write_1h_tokens` (both, or neither) or one `cache_write_tokens` (unsplit).
        `source` must be "sealed-ledger": "governor" and "none" are refused before any call.

        Fail-closed: unreachable, non-200 (a 3xx included), a body that is not a list, a response that says it is
        one page of more (a `Link` whose rel list holds `next`, RFC 8288, quoted or not, or a next-cursor header), a
        repeated `Link` or `X-Total-Count` header, an `X-Total-Count` that is not ASCII digits or differs from the
        events returned, a JSON object with a repeated key, a reply holding more than MAX_STRUCTURE values (counted
        before any parse), a call that outlives the client's `deadline`, any event that is not a dict of the shape above, an agent_id or payload.model that is
        not an identifier, a count that is not an integer in 0..MAX_COUNT (a present `cache_read_tokens` included), a missing or
        out-of-range timestamp, an event of another type (the
        server ignored the filter), a hash or payload.event_id that is not 1 to 128 characters of ``A-Z a-z 0-9 . _ : -`` (an allow-list: a control, format,
        zero-width, space, combining, filler or look-alike character, or an id over 128 characters, is refused, never cut), a repeated event (same hash
        or same event_id, compared exactly), a reply over MAX_LEDGER_BYTES, or more
        than MAX_EVENTS -> FieldClientError, and nothing is returned: partial data is never presented as the
        estate's usage. Only the shared secret travels (x-field-auth); the token id is never sent or named. The
        governor `note` is free text and is never read into a record. Error texts carry positions and field names,
        never values from the body.
        """
        if source != "sealed-ledger":
            raise FieldClientError(f"estate read refused: read_source {source!r} has no verified read endpoint; "
                                   "use the sealed ledger")
        if not (isinstance(start, datetime) and isinstance(end, datetime) and start.tzinfo and end.tzinfo and start < end):
            raise FieldClientError("estate read refused: start and end must be timezone-aware with start < end")
        try:
            status, body, headers = self._request("GET", "ledger",
                                                  f"/events?event_type={urllib.parse.quote(USAGE_EVENT, safe='')}",
                                                  max_bytes=MAX_LEDGER_BYTES, max_structure=MAX_STRUCTURE)
        except _Refused:
            raise FieldClientError("sealed-ledger reply holds too many values to read: estate usage not read") from None
        except _Unreachable:
            raise FieldClientError("sealed-ledger unreachable: estate usage not read") from None
        if status != 200:
            raise FieldClientError(f"sealed-ledger HTTP {status}: estate usage not read")
        if not isinstance(body, list):
            raise FieldClientError("sealed-ledger body is not a JSON list of events: estate usage not read")
        names = [n for n, _ in headers]
        if names.count("link") > 1 or names.count("x-total-count") > 1:  # which one a reader sees is not defined: refuse (F1)
            raise FieldClientError("sealed-ledger sent a repeated Link or X-Total-Count header: estate usage not read")
        link = next((v for n, v in headers if n == "link"), "")
        if _link_has_next(link) or any(n in _NEXT_PAGE_HEADERS for n in names):
            raise FieldClientError("sealed-ledger response is paginated (next-page header): estate usage not read")
        total = next((v for n, v in headers if n == "x-total-count"), "").strip()
        if total and (not _ASCII_DIGITS.fullmatch(total) or int(total) != len(body)):
            raise FieldClientError("sealed-ledger X-Total-Count differs from the events returned: estate usage not read")
        if len(body) > MAX_EVENTS:
            raise FieldClientError(f"sealed-ledger returned more than {MAX_EVENTS} events: estate usage not read")
        out: list[UsageRecord] = []
        seen_hash: set[str] = set()
        seen_id: set[str] = set()
        try:
            for i, ev in enumerate(body):
                rec = _usage_record(ev, i)
                # A repeat of the ledger hash OR of the governor's event id is a replay, retry or overlap (F4a).
                # Both are non-empty exact strings here (_usage_record refused anything else), compared exactly: no case
                # folding ("e1" and "E1" are two ids; ledger hashes and uuid4 ids are generated lower-case, never folded).
                h, e = ev["hash"], ev["payload"]["event_id"]
                if h in seen_hash or e in seen_id:
                    raise FieldClientError(f"event {i}: duplicate event hash or event_id: estate usage not read")
                seen_hash.add(h)
                seen_id.add(e)
                if start <= rec.ts < end:
                    out.append(rec)
        except (ValueError, OverflowError):  # belt and braces: nothing a body does may escape as another exception type
            raise FieldClientError("sealed-ledger event could not be read: estate usage not read") from None
        return out

    def guard(self, action: str) -> Verdict:
        """Call before every write. Returns on ALLOW; raises otherwise. Never retries."""
        if self.killed():
            raise Halted("kill-switch says stop (or is unreachable)")
        if action in self._escalated:
            raise Escalated(f"already escalated: {action!r} waits for Don (not re-checked)")
        v = self.check(action)
        if v.decision == "ALLOW":
            return v
        if v.decision == "ESCALATE":
            self._escalated.add(action)
            raise Escalated(f"escalated: {action!r} waits for Don", v)
        raise Blocked(f"blocked: {action!r} ({v.clause_id or v.reason})", v)


def _parse_ts(v) -> datetime | None:
    """ISO 8601 (with Z or an offset, any sub-second precision) -> aware UTC datetime, else None."""
    if not isinstance(v, str) or not v:
        return None
    try:
        dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
        return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
    except (ValueError, OverflowError):   # OverflowError: an offset that moves the date out of range (F8)
        return None


def _count(d: dict, key: str, where: str, required: bool = True) -> int | None:
    if key not in d and not required:
        return None          # absent is not a value; present-but-null is invalid (below)
    v = d.get(key)
    if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= MAX_COUNT:
        raise FieldClientError(f"{where}: {key} is not an integer from 0 to {MAX_COUNT}: estate usage not read")
    return v


def _clean_id(val) -> bool:
    """A ledger hash or governor event id the duplicate check may rest on (F4a, round 4): 1 to 128 characters, every one
    of ``A-Z a-z 0-9 . _ : -``, compared exactly. An allow-list, not a list of bad characters: round 3 refused what
    ``str.isprintable()`` calls unprintable, but a printable character can still be invisible or look like another
    (combining marks Mn/Mc/Me, the Hangul fillers U+3164 U+115F U+1160 U+FFA0, U+2800 braille blank, a Cyrillic ``e``),
    and the record kept only the first 128 characters while the duplicate check compared all of them. The real ids are
    ``str(uuid.uuid4())`` (event_id: hex and ``-``) and a ledger hash (hex), both inside the set; a longer or wider
    alphabet is refused until an ADR widens it. ``fullmatch`` on a ``str``: no trailing-newline gap."""
    return isinstance(val, str) and _ID.fullmatch(val) is not None


def _usage_record(ev, i: int) -> UsageRecord:
    where = f"event {i}"
    if not isinstance(ev, dict):
        raise FieldClientError(f"{where}: not an object: estate usage not read")
    if ev.get("event_type") != USAGE_EVENT:
        raise FieldClientError(f"{where}: event_type is not {USAGE_EVENT!r} (filter not honoured): estate usage not read")
    agent = ev.get("agent_id")
    if not isinstance(agent, str) or not _AGENT.fullmatch(agent):
        raise FieldClientError(f"{where}: agent_id is not an agent id: estate usage not read")
    p = ev.get("payload")
    if not isinstance(p, dict):
        raise FieldClientError(f"{where}: payload is not an object: estate usage not read")
    model = p.get("model")
    if not isinstance(model, str) or not _MODEL.fullmatch(model):
        raise FieldClientError(f"{where}: payload.model is not a model id: estate usage not read")
    # F4a: the two keys the duplicate check rests on must be present and exact: a non-string (an int id), an empty one or one
    # with leading/trailing whitespace could be compared as different from the same id and slip a replay through.
    for name, val in (("hash", ev.get("hash")), ("payload.event_id", p.get("event_id"))):
        if not _clean_id(val):
            raise FieldClientError(f"{where}: {name} is not 1 to {_ID_MAX} characters of A-Z a-z 0-9 . _ : -: estate usage not read")
    ts = None
    for k in _TS_KEYS:
        ts = _parse_ts(ev.get(k)) or _parse_ts(p.get(k))
        if ts is not None:
            break
    if ts is None:
        raise FieldClientError(f"{where}: no timestamp ({'|'.join(_TS_KEYS)}): estate usage not read")
    cw5 = _count(p, "cache_write_5m_tokens", where, required=False)
    cw1 = _count(p, "cache_write_1h_tokens", where, required=False)
    if (cw5 is None) != (cw1 is None):
        raise FieldClientError(f"{where}: cache_write_5m_tokens and cache_write_1h_tokens must both be present: estate usage not read")
    unsplit = _count(p, "cache_write_tokens", where, required=False)
    if unsplit is not None and cw5 is not None:
        raise FieldClientError(f"{where}: cache_write_tokens and the 5m/1h split cannot both be present: estate usage not read")
    return UsageRecord(agent, model, ts, _count(p, "input_tokens", where), _count(p, "output_tokens", where),
                       _count(p, "cache_read_tokens", where, required=False), cw5, cw1, unsplit,
                       p["event_id"])        # the id the duplicate check used, whole: _clean_id refused anything over 128


def _headers(resp) -> list[tuple[str, str]]:
    """Response headers as (lower-cased name, value) pairs, a repeated header kept as repeats ([] when none)."""
    h = getattr(resp, "headers", None)
    try:
        return [(str(k).lower(), str(v)) for k, v in h.items()] if h is not None else []
    except (AttributeError, TypeError):
        return []


class _SocketSink:
    """Every socket a call's connection creates, so the deadline can reach one that no response owns yet (F6b). After
    `abort()` a socket that arrives late (a connect that completes past the deadline) is shut on arrival."""

    def __init__(self):
        self._lock = threading.Lock()
        self._socks: list = []
        self._aborted = False

    @property
    def aborted(self) -> bool:
        return self._aborted

    def add(self, sock):
        with self._lock:
            if not self._aborted:
                self._socks.append(sock)
                return sock
        # A late arrival is added by the thread that made it (the call's own thread, never the deadline's), so it is that
        # thread's to close: shut, then close it here. No other thread has seen it, so no descriptor is closed under a reader.
        _shut(sock)
        try:
            sock.close()
        except Exception:  # noqa: BLE001
            pass
        raise OSError("call abandoned at its deadline")

    def abort(self) -> None:
        with self._lock:
            self._aborted = True            # first: every socket of this call stops at its next poll tick (below)
            socks, self._socks = self._socks, []
        for s in socks:
            _shut(s)


#: How long one wait on a call's socket lasts before it looks at the abort flag. The per-socket `timeout` is still the
#: longest any one read may wait (see `_Abortable`); this only bounds how late a thread notices the deadline.
_POLL = 0.1


def _shut(sock) -> None:
    """Shut the connection down (`shutdown(SHUT_RDWR)`) and nothing else. NEVER close or detach the descriptor: the thread
    that owns the socket may still be inside it, and an `ssl.SSLObject` keeps the descriptor NUMBER, so a number closed here
    and reused by an unrelated connection would be read and written by the abandoned thread (round 4, F6b: wrong-version,
    unexpected-message and reset errors on healthy TLS calls elsewhere in the process). The owning thread closes its own
    socket when its call unwinds. `shutdown` wakes a blocked read on Linux; on Windows it does not wake a silent peer's
    wait, which is what the poll loop of `_Abortable` is for."""
    stop = getattr(sock, "_abort_shutdown", None)
    try:
        if stop is not None:
            stop()
        else:                                # a socket this module did not create (a test double): plain shutdown, no close
            socket.socket.shutdown(sock, socket.SHUT_RDWR)
    except Exception:  # noqa: BLE001 - best effort; a socket already closed is fine
        pass


class _Abortable:
    """Mixin for the sockets of one call. `_arm(sink, total)` turns the socket's single long wait (`total` = the client's
    `timeout`) into short waits of `_POLL` seconds that are repeated until `total` has passed (a read that outlives `total`
    still raises the TimeoutError it always did) or the call's deadline has fired (OSError). That makes a blocked read end
    within about `_POLL` of the deadline on every platform without closing anything another thread might still use.
    A send runs with the full `total` (a request is a few hundred bytes; a send blocked on a full buffer can outlive the
    deadline by up to `total`, and only `shutdown` can wake it, on Linux)."""

    _sink = None
    _total = None
    _life = None

    def _arm(self, sink, total) -> None:
        self._sink, self._total, self._life = sink, total, threading.Lock()
        if total is not None:
            self._tick()

    def _tick(self) -> None:
        try:
            self.settimeout(min(_POLL, self._total))
        except OSError:
            pass                             # closed meanwhile

    def _poll(self, fn, *a, **k):
        total = self._total
        if total is None:
            return fn(*a, **k)
        end = time.monotonic() + total
        while True:
            if self._sink.aborted:
                raise OSError("call abandoned at its deadline")
            try:
                return fn(*a, **k)
            except TimeoutError:             # one tick; socket.timeout is TimeoutError from 3.10
                if time.monotonic() >= end:
                    raise

    def _full(self, fn, *a, **k):
        total = self._total
        if total is None:
            return fn(*a, **k)
        if self._sink.aborted:
            raise OSError("call abandoned at its deadline")
        self.settimeout(total)
        try:
            return fn(*a, **k)
        finally:
            self._tick()

    def _abort_shutdown(self) -> None:
        """Shutdown from another thread, never on a descriptor the owner has closed (the lock is the owner's close, below):
        a number closed and reused between the check and the call would shut an unrelated connection."""
        life = self._life
        if life is None:
            socket.socket.shutdown(self, socket.SHUT_RDWR)
            return
        with life:
            if self.fileno() >= 0:
                socket.socket.shutdown(self, socket.SHUT_RDWR)   # not SSLSocket.shutdown: that drops the TLS object

    def _real_close(self, *a, **k):
        life = self._life
        if life is None:
            return super()._real_close(*a, **k)
        with life:
            return super()._real_close(*a, **k)

    def detach(self):
        life = self._life
        if life is None:
            return super().detach()
        with life:
            return super().detach()


class _PollSocket(_Abortable, socket.socket):
    def recv(self, *a, **k):
        return self._poll(super().recv, *a, **k)

    def recv_into(self, *a, **k):
        return self._poll(super().recv_into, *a, **k)

    def send(self, *a, **k):
        return self._full(super().send, *a, **k)

    def sendall(self, *a, **k):
        return self._full(super().sendall, *a, **k)


if ssl is not None:
    class _PollSSL(_Abortable, ssl.SSLSocket):
        # `recv`, `recv_into` and `makefile` readers all end in `read`.
        def read(self, *a, **k):
            return self._poll(super().read, *a, **k)

        def send(self, *a, **k):
            return self._full(super().send, *a, **k)

        def sendall(self, *a, **k):
            return self._full(super().sendall, *a, **k)

        def handshake(self) -> None:
            self._poll(self.do_handshake)
else:  # pragma: no cover - a Python built without TLS has no https to guard
    _PollSSL = None


def _pollable(sock, sink: _SocketSink):
    """The connection's raw socket as an abortable one (same descriptor, same family and type), registered with the sink.
    Called by the thread that made the socket, so closing it here on a refusal is safe."""
    if type(sock) is not socket.socket:      # not the stock class (a test double): registered as it is
        return sink.add(sock)
    total = sock.gettimeout()
    try:
        fd = sock.detach()
        p = _PollSocket(fileno=fd)
    except BaseException:
        try:
            sock.close()
        except Exception:  # noqa: BLE001
            pass
        raise
    p._arm(sink, total if total and total > 0 else None)
    try:
        return sink.add(p)
    except OSError:
        p.close()
        raise


class _SinkContext:
    """An `ssl.SSLContext` stand-in for one connection: `wrap_socket` registers the TLS socket with the call's sink BEFORE
    the handshake runs, then handshakes in short polled waits. Every other attribute is the real context's (verification
    is untouched)."""

    def __init__(self, ctx, sink: _SocketSink):
        self._ctx, self._sink = ctx, sink
        if _PollSSL is not None:
            ctx.sslsocket_class = _PollSSL    # documented: "can be overridden on an instance"

    def __getattr__(self, name):
        return getattr(self._ctx, name)

    def wrap_socket(self, sock, **kw):
        kw["do_handshake_on_connect"] = False
        total = getattr(sock, "_total", None) or sock.gettimeout()
        tls = self._ctx.wrap_socket(sock, **kw)
        try:
            if isinstance(tls, _Abortable):
                tls._arm(self._sink, total if total and total > 0 else None)
            self._sink.add(tls)               # raises OSError if the call was already abandoned (and shuts `tls`)
            if isinstance(tls, _Abortable):
                tls.handshake()
            else:
                tls.do_handshake()
        except BaseException:
            _shut(tls)
            try:
                tls.close()                   # this is the owning thread: closing is safe here
            except Exception:  # noqa: BLE001
                pass
            raise
        return tls


def _capturing(conn_class, sink: _SocketSink):
    """A subclass of an http.client connection class that hands every socket it creates to the call's sink: the raw TCP
    socket (as an abortable one) as soon as its connect has finished, and the TLS-wrapped socket as soon as it replaces
    it. It changes nothing else: same context, same verification, same arguments."""

    class _Capturing(conn_class):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            if issubclass(conn_class, http.client.HTTPSConnection):
                # `ctx.wrap_socket` detaches the raw socket it is given, so a socket captured before the wrap can no
                # longer reach a TLS handshake that is blocked in it (round 3, F6b-tls). The context handed to the stock
                # connect() therefore wraps with the handshake deferred, reports the wrapped socket, and only then
                # handshakes: the deadline can reach it mid-handshake. Same context, same verification, same arguments.
                self._context = _SinkContext(self._context, sink)
            create = self._create_connection
            # A connect (and the DNS lookup before it) is a single blocking call that cannot be woken: it ends at its own
            # `timeout`, per address tried, whatever the deadline.
            self._create_connection = lambda *ca, **ck: _pollable(create(*ca, **ck), sink)

        def connect(self):
            super().connect()
            sink.add(self.sock)

    return _Capturing


class _CapturingHTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, sink: _SocketSink):
        super().__init__()
        self._sink = sink

    def do_open(self, http_class, req, **kw):
        return super().do_open(_capturing(http_class, self._sink), req, **kw)


class _CapturingHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, sink: _SocketSink):
        super().__init__()                    # context=None: the stock default context, with certificate verification
        self._sink = sink

    def do_open(self, http_class, req, **kw):
        return super().do_open(_capturing(http_class, self._sink), req, **kw)


def _capturing_opener(sink: _SocketSink):
    """`NO_REDIRECT` (no proxy, no redirect, stock HTTP and HTTPS handlers) plus socket capture."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect(),
                                       _CapturingHTTPHandler(sink), _CapturingHTTPSHandler(sink)).open


def _abort(resp) -> None:
    """Best effort at the deadline: shut the socket of a reply that is still being read so its thread ends. A reply on one
    of this module's sockets is NOT closed from here (its owning thread closes it when the read fails: see `_shut`); a
    reply that is a test double is closed, as its own `close` is what ends a scripted read."""
    sock = None
    try:
        sock = resp.fp.raw._sock  # noqa: SLF001 - http.client's own socket; absent on a test double
    except Exception:  # noqa: BLE001
        pass
    if isinstance(sock, _Abortable):
        _shut(sock)
        return
    if sock is not None:
        _shut(sock)
    try:
        resp.close()
    except Exception:  # noqa: BLE001
        pass


def _no_duplicate_keys(pairs):
    """object_pairs_hook: a JSON object with a repeated key is ambiguous (parsers disagree on which wins), so it is
    not a result (F7)."""
    d: dict = {}
    for k, v in pairs:
        if k in d:
            raise ValueError("duplicate key")
        d[k] = v
    return d


def _link_has_next(value: str) -> bool:
    """RFC 8288: does a Link field value carry any link whose rel parameter lists `next`? The value is a comma
    separated list of `<uri>; param=value` links; `rel` (or `rel*`) is a space separated list, quoted or not, any
    case; single quotes are read as quotes too (fail closed). A value that cannot be tokenised (an unterminated quote
    or `<`) is treated as paginated."""
    links: list[list[str]] = [[""]]            # links -> params -> text
    quote = None
    angle = False
    i = 0
    while i < len(value):
        ch = value[i]
        if quote:
            if ch == "\\" and i + 1 < len(value):
                links[-1][-1] += value[i + 1]
                i += 2
                continue
            if ch == quote:
                quote = None
            links[-1][-1] += ch
        elif angle:
            if ch == ">":
                angle = False
            links[-1][-1] += ch
        elif ch in "\"'":
            quote = ch
            links[-1][-1] += ch
        elif ch == "<":
            angle = True
            links[-1][-1] += ch
        elif ch == ",":
            links.append([""])
        elif ch == ";":
            links[-1].append("")
        else:
            links[-1][-1] += ch
        i += 1
    if quote or angle:
        return True
    for params in links:
        for p in params[1:]:
            name, eq, val = p.partition("=")
            if not eq or name.strip().lower() not in ("rel", "rel*"):
                continue
            val = val.strip()
            if name.strip().lower() == "rel*":
                val = urllib.parse.unquote(val.rsplit("'", 1)[-1]) if val.count("'") >= 2 else urllib.parse.unquote(val)
            val = val.strip("\"'")
            if "next" in val.lower().split():
                return True
    return False


_INTERNAL_NETWORKS = tuple(ipaddress.ip_network(n) for n in (
    "127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "::1/128", "fc00::/7"))


def _private_host(host: str | None) -> bool:
    """Copy of ``field_core.hosts.is_internal_host(host, allow_names=False)``: this client is standard-library
    only (C-489; tools/tests/test_internal_host_c489.py holds the copy equal to the one predicate)."""
    host = (host or "").lower()
    if not host:
        return False
    if host == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False        # not a canonical address (short, hex, octal, decimal forms are refused: C-880 C1)
    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return any(ip.version == n.version and ip in n for n in _INTERNAL_NETWORKS)
