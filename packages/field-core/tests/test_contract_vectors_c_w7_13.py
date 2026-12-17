"""C-W7-13 (ADR-0180 P3-P5, ADR-0179 S4/S5/S9): the published ledger and signature vectors, and the vendorable surface.

``contract/ledger-vectors.json`` and ``contract/signature-vectors.json`` are what a consumer that vendors a copy of
``field_core`` (and ``sealed_ledger``) holds its copy to. This file plays them against the code in this repository, and
pins four things a consumer relies on:

* every verification branch a vector names yields exactly the verdict the file says (chain ok, link break, hash mismatch,
  unencodable text; ledger, caller, manifest and anchor signatures);
* ``contract/SURFACE.md`` lists the modules a consumer may vendor, and none of them imports anything outside that list, the
  standard library and ``pydantic``, ``PyYAML`` and ``cryptography`` (one named, pinned exception, below);
* the files hold only test-only public keys, never a private key or an estate, host or token value (ADR-0180 P4a);
* ``contract/make_vectors.py`` rebuilds both files byte for byte, so a format change cannot slip in without a ``version`` bump.

The anchor vectors are played against the real ``verify_anchors`` in ``services/sealed-ledger/tests/``.
"""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from field_core.ledger import (
    GENESIS_HASH,
    LedgerEvent,
    compute_event_hash,
    event_signing_bytes,
    verify_chain,
)
from field_core.signing import (
    caller_signing_bytes,
    key_fingerprint,
    sign_caller,
    sign_event,
    sign_manifest,
    verify_caller_signature,
    verify_event_signature,
    verify_manifest,
)

REPO = Path(__file__).resolve().parents[3]
CONTRACT = REPO / "packages" / "field-core" / "contract"
LEDGER_PATH = CONTRACT / "ledger-vectors.json"
SIGNATURE_PATH = CONTRACT / "signature-vectors.json"
SURFACE_PATH = CONTRACT / "SURFACE.md"
LEDGER = json.loads(LEDGER_PATH.read_text(encoding="ascii"))
SIGS = json.loads(SIGNATURE_PATH.read_text(encoding="ascii"))

THIRD_PARTY = {"pydantic", "yaml", "cryptography"}
SRC = {
    "field_core": REPO / "packages" / "field-core" / "src" / "field_core",
    "sealed_ledger": REPO / "services" / "sealed-ledger" / "src" / "sealed_ledger",
}
#: The one import in the surface that leaves it (SURFACE.md, "Known exception"): ``store._operator_fields`` imports
#: ``field_core.operator_auth`` on EVERY call, before operator auth's mode is read, so switching operator auth off does not
#: avoid the import. It is called only by rotate, place_hold and release_hold, never by append. With the module absent it
#: returns {} while FIELD_OPERATOR_REQUIRE and FIELD_OPERATOR_REGISTRY are both off and raises ImportError when either is
#: on (fail closed; services/sealed-ledger/tests/test_operator_fields_fail_closed.py). The test fails if this set grows,
#: shrinks or changes.
KNOWN_OUTSIDE = {("sealed_ledger.store", "field_core.operator_auth")}


def _ids(items: list[dict]) -> list[str]:
    return [i["id"] for i in items]


# --------------------------------------------------------------------------------------------- the files themselves


@pytest.mark.parametrize("doc,kind", [(LEDGER, "field-core/ledger-vectors"), (SIGS, "field-core/signature-vectors")])
def test_each_file_has_a_version_a_kind_and_says_it_is_test_only(doc, kind):
    assert doc["version"] == 1 and isinstance(doc["version"], int)
    assert doc["kind"] == kind
    assert doc["test_only"] is True
    assert "TEST-ONLY" in doc["note"]


def test_every_vector_id_is_unique_within_its_file():
    for items in (LEDGER["chains"], LEDGER["hash_cases"], LEDGER["signing_bytes"], LEDGER["parse_rejects"],
                  LEDGER["anchors"]["cases"], SIGS["manifest"]["cases"], SIGS["event_signature"]["cases"],
                  SIGS["caller_signature"]["cases"], SIGS["anchor_signature"]["cases"]):
        ids = _ids(items)
        assert len(ids) == len(set(ids))


_HEX = re.compile(r"[0-9a-f]+")
_B64 = re.compile(r"[A-Za-z0-9+/=\n]*")
_TS = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+00:00")
_LABEL = re.compile(r"field-core-vectors/v\d+/[a-z0-9-]+/test-only")
_ID = re.compile(r"[a-z0-9]+([._:-][a-z0-9]+)*")
#: free text (descriptions, test payload words): letters, digits and plain punctuation only. Braces and brackets are there for canonical JSON text. No at-sign, no colon-slash
#: pair, no backslash, no angle bracket, no percent: nothing that spells a mailbox, a URL, a path or an escape.
_TEXT = re.compile(r"[A-Za-z0-9 .,;:()'\"=+*\-\u00e0-\u00ff\u2713\ud800\n/_{}\[\]]{0,600}")
_FORBIDDEN = [
    (re.compile(r"@|%40|\[at\]", re.I), "mailbox"),
    (re.compile(r"://"), "URL"),
    (re.compile(r"[A-Za-z]:\\|\\\\|/home/|/Users/|~/|\.\./"), "path"),
    (re.compile(r"\.fly\.dev|\.internal\b|\.local\b|\.onion\b", re.I), "estate or host name"),
    (re.compile(r"\b(10|127|169\.254|172\.(1[6-9]|2\d|3[01])|192\.168)\.\d+\.\d+(\.\d+)?\b"), "address"),
    (re.compile(r"PRIVATE KEY|BEGIN (RSA|EC|OPENSSH|ENCRYPTED)"), "private key"),
    (re.compile(r"(?i)(secret|token|password|api[_-]?key)\s*[:=]\s*\S"), "credential"),
]


def _walk(node, where=""):
    """Every (location, decoded string) in a parsed JSON document: keys and values, at any depth."""
    if isinstance(node, dict):
        for k, v in node.items():
            yield f"{where}/{k}#key", k
            yield from _walk(v, f"{where}/{k}")
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from _walk(v, f"{where}[{i}]")
    elif isinstance(node, str):
        yield where, node


def _shape(value: str) -> str | None:
    """The allowed shape a decoded string value has, or None. PEMs are checked separately (``_check_pem``)."""
    if value.startswith("-----BEGIN"):
        return "pem"
    if value and _HEX.fullmatch(value):
        return "hex"
    if _TS.fullmatch(value):
        return "timestamp"
    if _LABEL.fullmatch(value):
        return "label"
    if value and _ID.fullmatch(value):
        return "id"
    if _TEXT.fullmatch(value):
        return "text"
    if _B64.fullmatch(value):
        return "base64"
    return None


def _check_pem(value: str) -> str:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PublicKey

    assert re.fullmatch(r"-----BEGIN PUBLIC KEY-----\n[A-Za-z0-9+/=\n]+-----END PUBLIC KEY-----\n", value), "not one public PEM"
    key = serialization.load_pem_public_key(value.encode("ascii"))      # raises for a private key or garbage
    assert isinstance(key, (Ed25519PublicKey, X25519PublicKey, ec.EllipticCurvePublicKey))
    return type(key).__name__


@pytest.mark.parametrize("path", [LEDGER_PATH, SIGNATURE_PATH], ids=["ledger", "signature"])
def test_the_files_hold_only_values_of_an_allowed_shape_and_nothing_a_public_repository_must_not_carry(path):
    """Parse first, so an escaped at-sign or slash is decoded before the scan; check keys and values at every depth."""
    text = path.read_text(encoding="ascii")                         # the file itself is ASCII: one spelling
    doc = json.loads(text)
    seen_pems = 0
    for where, value in _walk(doc):
        for pattern, name in _FORBIDDEN:
            assert not pattern.search(value), f"{path.name}{where}: looks like a {name}"
        shape = _shape(value)
        assert shape is not None, f"{path.name}{where}: a value of no allowed shape"
        if shape == "pem":
            _check_pem(value)
            seen_pems += 1
    assert seen_pems >= 2


def test_every_pem_is_a_public_key_and_every_ed25519_one_is_the_key_its_label_derives():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PublicKey

    def derived(label: str) -> str:
        key = Ed25519PrivateKey.from_private_bytes(hashlib.sha256(label.encode("ascii")).digest())
        return key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode("ascii")

    keys = SIGS["keys"]
    for name, key in keys.items():
        if name == "not_ed25519":
            continue
        assert _check_pem(key["public_pem"]) == "Ed25519PublicKey", name
        assert key["public_pem"] == derived(key["label"]), name
    block = keys["not_ed25519"]                                       # the non-Ed25519 keys are scanned too
    assert set(block) == {"ec_p256", "x25519"}
    assert isinstance(serialization.load_pem_public_key(block["ec_p256"].encode()), ec.EllipticCurvePublicKey)
    assert isinstance(serialization.load_pem_public_key(block["x25519"].encode()), X25519PublicKey)
    for name, key in LEDGER["anchors"]["keys"].items():               # the anchor keys are the same published keys
        assert key["public_pem"] == keys[name]["public_pem"] == derived(keys[name]["label"])
        assert isinstance(serialization.load_pem_public_key(key["public_pem"].encode()), Ed25519PublicKey)


def test_every_published_key_is_a_test_key_derived_from_a_label_and_its_fingerprint_is_right():
    for name, key in SIGS["keys"].items():
        if name == "not_ed25519":
            continue
        assert key["label"].startswith("field-core-vectors/v1/") and key["label"].endswith("/test-only")
        assert key["fingerprint"] == key_fingerprint(key["public_pem"])


def test_the_scan_can_fail():
    for bad in ("someone" + "@" + "example.org", "a%40b", "https" + "://host", "C:" + "\\Users\\x", "10" + ".1.2.3",
                "my-app.fly" + ".dev", "-----BEGIN " + "PRIVATE KEY-----", "token" + "=abc123"):
        assert any(p.search(bad) for p, _ in _FORBIDDEN), bad
    assert _shape("a<b") is None and _shape("x\\y") is None


def test_make_vectors_rebuilds_both_files_byte_for_byte():
    out = subprocess.run([sys.executable, str(CONTRACT / "make_vectors.py"), "--check"], capture_output=True, text=True)
    assert out.returncode == 0, out.stdout + out.stderr


# --------------------------------------------------------------------------------------------- ledger vectors


def test_the_genesis_is_sixty_four_zeros():
    assert LEDGER["genesis_hash"] == GENESIS_HASH == "0" * 64


@pytest.mark.parametrize("case", LEDGER["hash_cases"], ids=_ids(LEDGER["hash_cases"]))
def test_hash_case(case):
    ev = case["event"]
    assert hashlib.sha256(case["canonical_text"].encode("utf-8")).hexdigest() == case["sha256"]
    assert compute_event_hash(ev) == case["sha256"]
    if "hash" in ev:
        assert ev["hash"] == case["sha256"]


@pytest.mark.parametrize("case", LEDGER["signing_bytes"], ids=_ids(LEDGER["signing_bytes"]))
def test_signing_bytes_case(case):
    assert event_signing_bytes(case["event"]).decode("utf-8") == case["text"]
    assert event_signing_bytes(LedgerEvent(**case["event"])).decode("utf-8") == case["text"]
    assert '"signature"' not in case["text"]
    assert f'"hash":"{case["event"]["hash"]}"' in case["text"]


@pytest.mark.parametrize("case", LEDGER["chains"], ids=_ids(LEDGER["chains"]))
def test_chain_case(case):
    result = verify_chain([LedgerEvent(**e) for e in case["events"]], genesis=case["genesis"])
    expect = case["expect"]
    assert result.ok is expect["ok"]
    assert result.length == expect["length"]
    assert result.first_break_index == expect["first_break_index"]
    if "reason_starts_with" in expect:
        assert result.reason is not None and result.reason.startswith(expect["reason_starts_with"])
    else:
        assert result.reason is None


@pytest.mark.parametrize("case", LEDGER["parse_rejects"], ids=_ids(LEDGER["parse_rejects"]))
def test_parse_reject_case(case):
    with pytest.raises(ValueError):          # pydantic's ValidationError is a ValueError
        LedgerEvent(**case["event"])


def test_the_chain_vectors_cover_every_verification_branch():
    wanted = {"chain-ok-three", "chain-ok-empty", "chain-first-not-genesis", "chain-continuation-ok", "chain-tampered-payload",
              "chain-rehashed-tamper", "chain-broken-link", "chain-event-deleted", "chain-events-reordered",
              "chain-unencodable-text", "chain-signing-failed-inside-hash", "chain-signing-failed-stripped",
              "chain-caller-fields-inside-hash", "chain-caller-ts-edited", "chain-optional-null-equals-omitted",
              "chain-signature-outside-hash", "chain-hold-event-without-operator-fields",
              "chain-hold-operator-fields-stripped", "chain-rotation-event-without-operator-fields",
              "chain-rotation-operator-fields-added"}
    assert wanted <= set(_ids(LEDGER["chains"]))
    reasons = {c["expect"].get("reason_starts_with") for c in LEDGER["chains"]}
    assert {None, "link break at index", "hash mismatch at index", "hash cannot be recomputed at index"} <= reasons


# --------------------------------------------------------------------------------------------- signature vectors


def _key(name: str) -> str:
    return SIGS["keys"][name]["public_pem"]


@pytest.mark.parametrize("case", SIGS["manifest"]["cases"], ids=_ids(SIGS["manifest"]["cases"]))
def test_manifest_case(case):
    assert verify_manifest(case["data"], case["signature"], case["public_key"]) is case["expect"]


def test_manifest_canonical_bytes_and_fingerprints():
    from field_core.signing import canonical_manifest_bytes

    for case in SIGS["manifest"]["canonical"]:
        assert canonical_manifest_bytes(case["data"]).decode("utf-8") == case["text"]
    for case in SIGS["fingerprints"]["cases"]:
        assert key_fingerprint(case["public_key"]) == case["expect"]
    for case in SIGS["fingerprints"]["rejects"]:
        with pytest.raises(ValueError):
            key_fingerprint(case["public_key"])


@pytest.mark.parametrize("case", SIGS["event_signature"]["cases"], ids=_ids(SIGS["event_signature"]["cases"]))
def test_event_signature_case(case):
    assert verify_event_signature(case["event"], case["public_key"]) is case["expect"]
    if case["event"].get("hash") and all(k in case["event"] for k in ("event_id", "prev_hash")):
        try:
            model = LedgerEvent(**case["event"])
        except ValueError:
            return
        assert verify_event_signature(model, case["public_key"]) is case["expect"]


@pytest.mark.parametrize("case", SIGS["caller_signature"]["cases"], ids=_ids(SIGS["caller_signature"]["cases"]))
def test_caller_signature_case(case):
    assert verify_caller_signature(case["event"], case["public_key"]) is case["expect"]


@pytest.mark.parametrize("case", SIGS["anchor_signature"]["cases"], ids=_ids(SIGS["anchor_signature"]["cases"]))
def test_anchor_signature_case(case):
    assert verify_manifest(case["record"], case["signature"], case["public_key"]) is case["expect"]


def _seed_key_pem(label: str) -> str:
    """The test-only private key a label names (never stored): sha256(label) is its 32-byte seed."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    key = Ed25519PrivateKey.from_private_bytes(hashlib.sha256(label.encode("ascii")).digest())
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption()).decode("ascii")


def test_signing_reproduces_the_published_signatures_exactly():
    """Ed25519 is deterministic: a signer in another copy must produce these very bytes, not only bytes that verify."""
    ev = SIGS["event_signature"]["sign"]
    pem = _seed_key_pem(SIGS["keys"][ev["key"]]["label"])
    signed = sign_event(LedgerEvent(**ev["event"]), pem)
    assert signed.signature == ev["signature"]
    assert event_signing_bytes(LedgerEvent(**ev["event"])).decode("utf-8") == ev["signing_text"]

    cl = SIGS["caller_signature"]["sign"]
    claim = cl["claim"]
    pem = _seed_key_pem(SIGS["keys"][cl["key"]]["label"])
    assert sign_caller(pem, **claim) == cl["signature"]
    assert caller_signing_bytes(claim["event_type"], claim["agent_id"], claim["payload"], claim["caller_id"],
                                claim["caller_ts"]).decode("utf-8") == cl["signing_text"]

    pem = _seed_key_pem(SIGS["keys"]["ledger"]["label"])
    case = SIGS["manifest"]["cases"][0]
    assert sign_manifest(case["data"], pem) == case["signature"]


def test_a_sealed_event_with_a_caller_claim_passes_all_three_checks():
    sealed = SIGS["caller_signature"]["sealed_event"]
    ev = sealed["event"]
    assert verify_chain([LedgerEvent(**ev)]).ok is sealed["expect"]["chain_ok"]
    assert verify_event_signature(ev, sealed["ledger_public_key"]) is sealed["expect"]["ledger_signature"]
    assert verify_caller_signature(ev, sealed["caller_public_key"]) is sealed["expect"]["caller_signature"]


# --------------------------------------------------------------------------------------------- the surface


def _surface_modules() -> list[str]:
    text = SURFACE_PATH.read_text(encoding="utf-8")
    block = re.search(r"<!-- surface:begin -->(.*?)<!-- surface:end -->", text, re.S)
    assert block, "SURFACE.md needs its <!-- surface:begin --> ... <!-- surface:end --> block"
    return [ln.strip() for ln in block.group(1).splitlines() if ln.strip() and not ln.strip().startswith("```")]


def _file_of(module: str) -> Path:
    pkg, _, sub = module.partition(".")
    base = SRC[pkg]
    return base / (f"{sub}.py" if sub else "__init__.py")


def _imports(path: Path) -> list[tuple[str, int]]:
    """Every module a file imports, at ANY depth (a function-level import counts), with its line."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: list[tuple[str, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.extend((a.name, node.lineno) for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, f"{path.name}:{node.lineno}: a relative import is not a surface import"
            found.append((node.module or "", node.lineno))
    return found


def test_the_surface_names_exactly_the_agreed_modules():
    assert _surface_modules() == [
        "field_core", "field_core.ledger", "field_core.signing", "field_core.conformance", "field_core.delegation",
        "field_core.manifest", "field_core.validation",
        "sealed_ledger", "sealed_ledger.anchors", "sealed_ledger.bundle", "sealed_ledger.filters", "sealed_ledger.store",
    ]


def test_every_surface_module_exists_and_imports_only_the_surface_the_standard_library_and_three_packages():
    surface = set(_surface_modules())
    outside: set[tuple[str, str]] = set()
    for module in surface:
        path = _file_of(module)
        assert path.is_file(), module
        for name, _line in _imports(path):
            top = name.split(".")[0]
            if top in sys.stdlib_module_names or top in THIRD_PARTY or name in surface:
                continue
            outside.add((module, name))
    assert outside == KNOWN_OUTSIDE


def test_the_one_known_exception_is_a_function_level_import_run_only_with_operator_auth():
    path = _file_of("sealed_ledger.store")
    tree = ast.parse(path.read_text(encoding="utf-8"))
    hits = []
    for fn in ast.walk(tree):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for node in ast.walk(fn):
                if isinstance(node, ast.ImportFrom) and node.module == "field_core.operator_auth":
                    hits.append(fn.name)
    assert hits == ["_operator_fields"]
    # and no module-level import of it, so importing the surface never loads operator_auth
    assert not any(isinstance(n, ast.ImportFrom) and n.module == "field_core.operator_auth" for n in tree.body)


def test_importing_the_field_core_surface_loads_no_other_field_core_module_and_no_unlisted_third_party_package():
    code = (
        "import sys, json\n"
        "import field_core, field_core.ledger, field_core.signing, field_core.conformance, field_core.delegation, "
        "field_core.manifest, field_core.validation\n"
        "print(json.dumps(sorted(m for m in sys.modules if m.split('.')[0] in "
        "('field_core','typer','httpx','fastapi','starlette','uvicorn','httpcore','anyio'))))\n"
    )
    out = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, check=True)
    loaded = set(json.loads(out.stdout))
    surface = {m for m in _surface_modules() if m.startswith("field_core")}
    assert loaded == surface, sorted(loaded ^ surface)


def test_surface_md_states_the_three_dependencies_and_the_exception():
    text = SURFACE_PATH.read_text(encoding="utf-8")
    for needle in ("pydantic", "PyYAML", "cryptography", "field_core.operator_auth", "ledger-vectors.json",
                   "signature-vectors.json", "version"):
        assert needle in text, needle
    assert importlib.util.find_spec("field_core") is not None
