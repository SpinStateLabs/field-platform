"""C-W7-13 (ADR-0180 P4): the anchor cases of ``packages/field-core/contract/ledger-vectors.json`` played against the real
``verify_anchors`` over a real ``LedgerStore``, and the sealed_ledger half of the vendorable surface (SURFACE.md)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from sealed_ledger.anchors import verify_anchors
from sealed_ledger.store import LedgerStore

REPO = Path(__file__).resolve().parents[3]
DOC = json.loads((REPO / "packages" / "field-core" / "contract" / "ledger-vectors.json").read_text(encoding="ascii"))
ANCHORS = DOC["anchors"]
CASES = ANCHORS["cases"]


def _store(tmp_path):
    path = tmp_path / "events.jsonl"
    path.write_text("".join(json.dumps(e, separators=(",", ":")) + "\n" for e in ANCHORS["events"]), encoding="utf-8")
    return LedgerStore(path)


@pytest.mark.parametrize("case", CASES, ids=[c["id"] for c in CASES])
def test_anchor_case(tmp_path, case):
    store = _store(tmp_path)
    assert store.verify().ok                      # the vector ledger is itself a valid chain
    anchors_path = tmp_path / "anchors.jsonl"
    anchors_path.write_text("".join((ln if isinstance(ln, str) else json.dumps(ln)) + "\n" for ln in case["lines"]),
                            encoding="utf-8")
    key = ANCHORS["keys"][case["public_key"]]["public_pem"] if case["public_key"] else None
    got = verify_anchors(store, anchors_path, key, min_anchors=case["min_anchors"])
    expect = case["expect"]
    assert got.ok is expect["ok"]
    assert got.anchors_checked == expect["anchors_checked"]
    assert got.signatures_checked == expect["signatures_checked"]
    if "distinct_positions" in expect:
        assert got.distinct_positions == expect["distinct_positions"]
    if "first_failure_contains" in expect:
        assert got.first_failure is not None and expect["first_failure_contains"] in got.first_failure
    else:
        assert got.first_failure is None


def test_the_anchor_vectors_cover_pass_and_every_failure_branch():
    ids = {c["id"] for c in CASES}
    assert {"anchor-ok-signed", "anchor-history-rewritten", "anchor-chain-shrank", "anchor-signature-invalid",
            "anchor-unsigned-but-key", "anchor-out-of-order", "anchor-conflict", "anchor-position-zero-wrong-hash",
            "anchor-no-records", "anchor-garbage-line", "anchor-floor-not-met", "anchor-floor-needs-key"} <= ids


def test_importing_the_sealed_ledger_surface_loads_only_listed_modules():
    code = (
        "import sys, json\n"
        "import sealed_ledger, sealed_ledger.anchors, sealed_ledger.bundle, sealed_ledger.filters, sealed_ledger.store\n"
        "print(json.dumps(sorted(m for m in sys.modules if m.split('.')[0] in "
        "('field_core','sealed_ledger','typer','httpx','fastapi','starlette','uvicorn','httpcore'))))\n"
    )
    out = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, check=True)
    loaded = set(json.loads(out.stdout))
    allowed = {"field_core", "field_core.ledger", "field_core.signing", "field_core.conformance", "field_core.delegation",
               "field_core.manifest", "field_core.validation",
               "sealed_ledger", "sealed_ledger.anchors", "sealed_ledger.bundle", "sealed_ledger.filters",
               "sealed_ledger.store"}
    assert loaded <= allowed, sorted(loaded - allowed)
    assert {"sealed_ledger.anchors", "sealed_ledger.store"} <= loaded
