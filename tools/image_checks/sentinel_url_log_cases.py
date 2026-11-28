"""Required deploy check: no part of a secret placed in FIELD_SENTINEL_URL reaches a force-gateway log record, output,
warning, HTTP response or ledger event.

Run inside the gateway image that is about to be deployed (docs/runbooks: GB10 section 2.1, Fly checklist "Prove the
image"), never in a serving container. All secrets are synthetic. The only stand-in is the transport
(httpx.HTTPTransport.handle_request), so the gateway's own code, its log filter and httpx's own client logging run.
Exit 0: no marker found in any case, and both controls held (the capture sees an unfiltered request line; without the
filter the same cases do show markers). Anything else is a failed check."""

import base64
import contextlib
import io
import json
import logging
import os
import sys
import tempfile
import traceback
import warnings

os.environ["FIELD_DATA_DIR"] = tempfile.mkdtemp(
    prefix="sentinel-url-check-"
)  # never the machine's own data

import httpx
from fastapi.testclient import TestClient
from force_gateway import api

print(
    "module",
    api.__file__,
    "| httpx",
    httpx.__version__,
    "| python",
    sys.version.split()[0],
)

USER, PW = "zzUSERzz", "zzS3CRETPWzz"
Q, FRAG, PATHSEC = "zzS3CRETQUERYzz", "zzS3CRETFRAGzz", "zzS3CRETPATHzz"
FULL = "８００４"  # full-width digits 8004
ARAB = "٨٠٠٤"  # Arabic-Indic digits 8004
CASES = [
    ("plain control: userinfo", f"http://{USER}:{PW}@sentinel.example:8004"),
    ("IDN host, userinfo", f"http://{USER}:{PW}@bücher.example:8004"),
    ("IDN host, query token", f"http://bücher.example:8004?token={Q}"),
    (
        "IDN host, userinfo, path, query, fragment",
        f"http://{USER}:{PW}@bücher.example:8004/{PATHSEC}?token={Q}#{FRAG}",
    ),
    (
        "IDN upper-case host and scheme",
        f"HTTP://{USER}:{PW}@BÜCHER.Example:8004/?token={Q}",
    ),
    (
        "punycode host written out",
        f"http://{USER}:{PW}@xn--bcher-kva.example:8004?token={Q}",
    ),
    (
        "full-width digit port, userinfo",
        f"http://{USER}:{PW}@sentinel.example:{FULL}",
    ),
    (
        "full-width digit port, query token",
        f"http://sentinel.example:{FULL}/?token={Q}",
    ),
    (
        "Arabic-Indic digit port, userinfo, path, query",
        f"http://{USER}:{PW}@sentinel.example:{ARAB}/{PATHSEC}?token={Q}",
    ),
    (
        "IDN host and full-width port",
        f"http://{USER}:{PW}@bücher.example:{FULL}?token={Q}",
    ),
    (
        "explicit port 80",
        f"http://{USER}:{PW}@sentinel.example:80/?token={Q}",
    ),
    (
        "https explicit port 443",
        f"https://{USER}:{PW}@sentinel.example:443/{PATHSEC}?token={Q}",
    ),
    (
        "IPv6 host, userinfo, query",
        f"http://{USER}:{PW}@[::1]:8004?token={Q}",
    ),
    (
        "percent-encoded userinfo",
        f"http://{USER}:{PW}%40x@sentinel.example:8004?token={Q}",
    ),
    (
        "non-ASCII password, IDN host",
        f"http://{USER}:{PW}é@bücher.example:8004",
    ),
    ("user only (token as user name)", f"http://{PW}@bücher.example:{FULL}"),
    (
        "trailing dot host",
        f"http://{USER}:{PW}@sentinel.example.:8004?token={Q}",
    ),
    (
        "port out of range",
        f"http://{USER}:{PW}@sentinel.example:99999?token={Q}",
    ),
    ("unclosed bracket", f"http://{USER}:{PW}@[::1:8004?token={Q}"),
    ("no scheme", f"{USER}:{PW}@sentinel.example:8004?token={Q}"),
    (
        "space in host",
        f"http://{USER}:{PW}@senti nel.example:8004?token={Q}",
    ),
]


def markers(url):
    out = {USER, PW, Q, FRAG, PATHSEC} & {
        m for m in (USER, PW, Q, FRAG, PATHSEC) if m in url
    }
    found = set(out)
    for u, p in (
        (USER, PW),
        (USER, PW + "é"),
        (PW, ""),
        (USER, PW + "@x"),
        (USER, PW + "%40x"),
    ):
        for enc in ("utf-8", "latin-1"):
            try:
                found.add(
                    base64.b64encode((f"{u}:{p}").encode(enc)).decode().rstrip("=")[:24]
                )
            except UnicodeError:
                pass
    return found


class Capture(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, record):
        try:
            text = record.getMessage()
        except Exception as ex:  # a record that cannot be formatted: keep its raw parts  # noqa: BLE001
            text = f"{record.msg!r} {record.args!r} ({type(ex).__name__})"
        if record.exc_info:
            text += "".join(traceback.format_exception(*record.exc_info))
        self.lines.append(f"{record.name} {record.levelname} {text}")


SCENARIOS = [
    "verdict 200",
    "http 500",
    "http 302 with location",
    "not json",
    "connect error naming the url",
    "read timeout naming the url",
    "unexpected error naming the url",
]
current = {"s": "verdict 200", "calls": 0, "seen": []}


def fake_transport(self, request):
    current["calls"] += 1
    current["seen"].append(str(request.url))
    s, url = current["s"], str(request.url)
    if s == "verdict 200":
        return httpx.Response(
            200,
            json={"decision": "BLOCK", "reason": "synthetic", "clause_id": "c"},
            request=request,
        )
    if s == "http 500":
        return httpx.Response(500, text="boom " + url, request=request)
    if s == "http 302 with location":
        return httpx.Response(302, headers={"location": url}, request=request)
    if s == "not json":
        return httpx.Response(200, text="not json " + url, request=request)
    if s == "connect error naming the url":
        raise httpx.ConnectError(f"cannot connect to {url}", request=request)
    if s == "read timeout naming the url":
        raise httpx.ReadTimeout(f"timed out on {url}", request=request)
    raise RuntimeError(f"unexpected: {url}")


httpx.HTTPTransport.handle_request = fake_transport
ledgered = []
api._ledger_event = lambda app, kind, payload: ledgered.append((kind, payload))

root = logging.getLogger()
cap = Capture()
root.addHandler(cap)


def run(level):
    root.setLevel(level)
    for name in ("httpx", "httpcore", "force_gateway", "field_core"):
        logging.getLogger(name).setLevel(level)
    findings, reached, sent_secret, rows = [], 0, 0, []
    for label, url in CASES:
        os.environ["FIELD_SENTINEL_URL"] = url
        want = markers(url)
        collected = []
        build_error, calls_before = None, current["calls"]
        for scenario in SCENARIOS:
            current["s"], current["seen"] = scenario, []
            del cap.lines[:]
            del ledgered[:]
            out, err = io.StringIO(), io.StringIO()
            bodies = []
            with (
                contextlib.redirect_stdout(out),
                contextlib.redirect_stderr(err),
                warnings.catch_warnings(record=True) as warned,
            ):
                warnings.simplefilter("always")
                try:
                    app = api.create_app(enforce=True)
                    with TestClient(app, raise_server_exceptions=False) as client:
                        r = client.get("/health")
                        bodies.append(r.text + json.dumps(dict(r.headers)))
                        r = client.post(
                            "/v1/messages",
                            headers={
                                "x-field-agent-id": "agent-synthetic",
                                "x-field-token": "token-synthetic",
                            },
                            json={
                                "model": "m",
                                "max_tokens": 1,
                                "messages": [{"role": "user", "content": "x"}],
                            },
                        )
                        bodies.append(
                            f"{r.status_code} {r.text} {json.dumps(dict(r.headers))}"
                        )
                except (
                    Exception  # noqa: BLE001
                ) as exc:  # a start that fails: what its traceback would print
                    build_error = type(exc).__name__
                    bodies.append("".join(traceback.format_exception(exc)))
                    collected.append((scenario, "startup-traceback", bodies[-1]))
                    bodies.pop()
            reached += bool(current["seen"])
            sent_secret += any(
                any(m in s for m in (Q, PATHSEC)) for s in current["seen"]
            )
            for kind, text in [
                ("log", "\n".join(cap.lines)),
                ("stdout", out.getvalue()),
                ("stderr", err.getvalue()),
                ("warning", " ".join(str(w.message) for w in warned)),
                ("response", "\n".join(bodies)),
                ("ledger", repr(ledgered)),
            ]:
                collected.append((scenario, kind, text))
        for scenario, kind, text in collected:
            hit = sorted(m for m in want if m and m in text)
            if hit:
                line = next(
                    (l for l in text.splitlines() if any(m in l for m in hit)), ""
                )
                for m in sorted(want, key=len, reverse=True):
                    line = line.replace(m, "<marker>")
                findings.append((label, scenario, kind, len(hit), line[:240]))
        requests = current["calls"] - calls_before
        rows.append(
            "  %-48s requests reaching the transport: %d%s"  # noqa: UP031
            % (
                label,
                requests,
                f" | start failed: {build_error}" if build_error else "",
            )
        )
    print(f"\n== log level {logging.getLevelName(level)} ==")
    print("\n".join(rows))
    print(
        "cases %d x scenarios %d; runs that reached the transport %d; of those with a path or query secret in the URL sent: %d"  # noqa: UP031
        % (len(CASES), len(SCENARIOS), reached, sent_secret)
    )
    return findings


# control 1: the capture sees httpx's request line, and WOULD show a secret when no filter applies
root.setLevel(logging.INFO)
logging.getLogger("httpx").setLevel(logging.INFO)
current["s"] = "verdict 200"
saved = set(api._SENTINEL_URL_LOG_FILTER.origins)
api._SENTINEL_URL_LOG_FILTER.origins.clear()
httpx.Client(trust_env=False).post(
    f"http://other.example:8004/check?token={Q}", json={}
)
control = any(Q in l for l in cap.lines)
print(
    "control: an unfiltered request line reaches the capture with its query:", control
)

all_findings = {}
for level in (logging.INFO, logging.DEBUG):
    api._SENTINEL_URL_LOG_FILTER.origins.clear()
    all_findings[level] = run(level)

# control 2: with the filter taken off, the same cases do show a marker (so a clean result comes from the filter)
logging.getLogger("httpx").removeFilter(api._SENTINEL_URL_LOG_FILTER)
off = run(logging.INFO)
print(
    "\ncontrol: with the log filter removed, findings:",
    len(off),
    "in",
    len({f[0] for f in off}),
    "cases",
)

for level, findings in all_findings.items():
    print("\n== FINDINGS at %s: %d ==" % (logging.getLevelName(level), len(findings)))  # noqa: UP031
    for f in findings[:60]:
        print(" | ".join(map(str, f)))
bad = any(all_findings.values()) or not control or not off
print(
    "\nRESULT",
    "markers found or a control failed"
    if bad
    else "no marker in any log, output, warning, response or ledger event",
)
sys.exit(1 if bad else 0)
