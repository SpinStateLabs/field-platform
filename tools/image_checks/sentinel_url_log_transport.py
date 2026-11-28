"""Required deploy check, second part (see sentinel_url_log_cases.py): the real HTTP transport (httpcore), a stand-in
sentinel on a loopback port chosen at start, log level DEBUG. No network is needed. Synthetic secrets only.
Exit 0: requests arrived, httpcore lines were captured, and no marker is in any log, output, response or ledger event."""

import base64
import contextlib
import io
import json
import logging
import os
import sys
import tempfile
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

os.environ["FIELD_DATA_DIR"] = tempfile.mkdtemp(
    prefix="sentinel-url-check-"
)  # never the machine's own data
from fastapi.testclient import TestClient
from force_gateway import api

USER, PW, Q, PATHSEC = "zzUSERzz", "zzS3CRETPWzz", "zzS3CRETQUERYzz", "zzS3CRETPATHzz"
MARKS = [
    USER,
    PW,
    Q,
    PATHSEC,
    base64.b64encode((f"{USER}:{PW}").encode()).decode()[:24],
]
seen = []


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers.get("content-length") or 0))
        seen.append((self.path, self.headers.get("authorization", "")))
        body = json.dumps(
            {"decision": "BLOCK", "reason": "synthetic", "clause_id": "c"}
        ).encode()
        self.send_response(self.server.status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


server = ThreadingHTTPServer(
    ("127.0.0.1", 0), H
)  # any free port: 8004 is taken on a full machine
PORT = server.server_address[1]
FULL = "".join(
    chr(0xFF10 + int(d)) for d in str(PORT)
)  # the same port in full-width digits
server.status = 200
threading.Thread(target=server.serve_forever, daemon=True).start()

CASES = [
    (
        "loopback, userinfo, path, query",
        "http://%s:%s@127.0.0.1:%d/%s?token=%s" % (USER, PW, PORT, PATHSEC, Q),  # noqa: UP031
    ),
    (
        "loopback name, full-width port",
        f"http://{USER}:{PW}@localhost:{FULL}?token={Q}",
    ),
    ("loopback, query only", "http://127.0.0.1:%d?token=%s" % (PORT, Q)),  # noqa: UP031
    (
        "IDN host that does not resolve",
        f"http://{USER}:{PW}@bücher.invalid:{FULL}?token={Q}",
    ),
    (
        "closed port",
        f"http://{USER}:{PW}@127.0.0.1:1/{PATHSEC}?token={Q}",
    ),
]


class Capture(logging.Handler):
    lines = []  # noqa: RUF012

    def emit(self, record):
        text = record.getMessage()
        if record.exc_info:
            text += "".join(traceback.format_exception(*record.exc_info))
        self.lines.append(f"{record.name} {record.levelname} {text}")


root = logging.getLogger()
root.addHandler(Capture(logging.DEBUG))
root.setLevel(logging.DEBUG)
ledgered = []
api._ledger_event = lambda app, kind, payload: ledgered.append((kind, payload))
total, httpcore_lines, found = 0, 0, []
for status in (200, 500):
    server.status = status
    for label, url in CASES:
        os.environ["FIELD_SENTINEL_URL"] = url
        del Capture.lines[:], ledgered[:], seen[:]
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            app = api.create_app(enforce=True)
            with TestClient(app, raise_server_exceptions=False) as client:
                bodies = client.get("/health").text
                r = client.post(
                    "/v1/messages",
                    headers={"x-field-agent-id": "a", "x-field-token": "t"},
                    json={
                        "model": "m",
                        "max_tokens": 1,
                        "messages": [{"role": "user", "content": "x"}],
                    },
                )
                bodies += f"{r.status_code} {r.text}"
        total += len(seen)
        httpcore_lines += sum(l.startswith("httpcore") for l in Capture.lines)
        for kind, text in (
            ("log", "\n".join(Capture.lines)),
            ("output", out.getvalue()),
            ("response", bodies),
            ("ledger", repr(ledgered)),
        ):
            hit = [m for m in MARKS if m in text]
            if hit:
                line = next(
                    (l for l in text.splitlines() if any(m in l for m in hit)), ""
                )
                for m in MARKS:
                    line = line.replace(m, "<marker>")
                found.append((status, label, kind, line[:260]))
        print(
            "status %d | %-34s | answer %s | requests received %d"  # noqa: UP031
            % (status, label, r.status_code, len(seen))
        )
server.shutdown()
print(
    "requests received in all: %d; httpcore log lines captured: %d"  # noqa: UP031
    % (total, httpcore_lines)
)
print("FINDINGS", len(found))
for f in found:
    print(" | ".join(map(str, f)))
sys.exit(1 if found or not total or not httpcore_lines else 0)
