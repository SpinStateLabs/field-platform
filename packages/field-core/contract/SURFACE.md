# field-core vendorable surface and published vectors

Work item C-W7-13; proposal ADR-0180 (P3, P4, P4a, P5) and ADR-0179 (S4, S5, S9) in the consolidation record.

A consumer that keeps its own copy of the ledger and signing code (a vendored copy, pinned to a commit of this
repository) may copy exactly the modules below, and must hold its copy to the two vector files in this directory.

## Modules a consumer may vendor

<!-- surface:begin -->
field_core
field_core.ledger
field_core.signing
field_core.conformance
field_core.delegation
field_core.manifest
field_core.validation
sealed_ledger
sealed_ledger.anchors
sealed_ledger.bundle
sealed_ledger.filters
sealed_ledger.store
<!-- surface:end -->

`field_core` and `sealed_ledger` are the package `__init__` files. Paths: `packages/field-core/src/field_core/` and
`services/sealed-ledger/src/sealed_ledger/`.

## What they need

Only the standard library and three third-party packages: `pydantic`, `PyYAML` (imported as `yaml`) and
`cryptography`. They import nothing else from this repository. Not needed, and not part of the surface: `typer`,
`httpx`, `fastapi` (the rest of field-core and sealed-ledger use them).

A test (`packages/field-core/tests/test_contract_vectors_c_w7_13.py`) walks every import in every listed file, at any
depth, and fails on anything outside this list, the standard library and those three packages. It also imports the
field-core part in a clean interpreter and fails if another `field_core` module is loaded.

### Known exception

`sealed_ledger.store._operator_fields()` (store.py, near line 760) imports `field_core.operator_auth` on every call,
before operator auth's mode is read, so turning operator auth off does NOT avoid the import. It is called by `rotate`,
`place_hold` and `release_hold`, not by `append`. `operator_auth` is not on this surface (it is large and reaches
further modules). So a vendored `store` without it breaks rotation and legal holds unless one of these holds:

* the copy is taken at or after the commit of field-platform PR 1481, where a missing `operator_auth` gives `{}`
  while `FIELD_OPERATOR_REQUIRE` and `FIELD_OPERATOR_REGISTRY` are both off, and raises `ImportError` (fail closed,
  before any write) when either is on; or
* the consumer also vendors `operator_auth` and what it needs.

Appends are unaffected. Before PR 1481 a missing module raised `ImportError` from `rotate`, `place_hold` and
`release_hold` whatever the flags were, and `place_hold` raised it after the hold marker was written. The test pins this
one pair; it fails if the exception grows, shrinks or moves, so this paragraph cannot go stale.

## Vectors

| File | Holds |
|---|---|
| `ledger-vectors.json` | the 64-zero genesis; canonical text and sha-256 of events; the signing bytes; chains (ok, empty, link break, hash mismatch, deleted, reordered, rehashed tamper, continuation from a head, unencodable text, `signing_failed`, caller fields, null versus omitted optional keys, a signature outside the hash); events the model must reject; anchors files and the verdict of `verify_anchors` on each |
| `signature-vectors.json` | manifest signatures and canonical bytes; key fingerprints; per-event (ledger) signatures; caller signatures; a sealed event carrying both; anchor record signatures |

Both files carry a `version` (now 1), a `kind` and `"test_only": true`. They are played here by
`packages/field-core/tests/test_contract_vectors_c_w7_13.py` and `services/sealed-ledger/tests/test_anchor_vectors_c_w7_13.py`.

A consumer replays the same files against its copy: for each case, run the named function on the given input and
compare with `expect`. A chain case names `reason_starts_with` (a stable prefix), not the full text.

`make_vectors.py` rebuilds both files byte for byte (`--check` to compare). Ed25519 signing is deterministic, so the
signatures in the files are exactly what a correct signer produces.

### Public-repository condition (ADR-0180 P4a)

Every key is generated for the vectors from `sha256(label)` and named test-only in the file. Only public keys are
published, and no file holds a private key, an estate or app name, a host, a path or a token id. What is enforced, by
`test_contract_vectors_c_w7_13.py`: the file is parsed and every key and decoded string value must have an allowed shape
(hex, base64, timestamp, label, identifier, plain text) and match none of the patterns for a mailbox, URL, path, host,
private address or credential; every PEM must decode as a public key; every Ed25519 key must equal the key derived from
its label. No secret scanner runs in CI on this repository for these files: running one (gitleaks, detect-secrets or
GitHub secret scanning) over the branch before a push is a reviewer step, not a test.

### Changing a format (ADR-0180 P5, ADR-0179 S9)

A change to a vector's format or to a rule it pins bumps `version` and ships over three releases: old and new files are
both published, consumers move, the old one is dropped. Until a consumer moves, its pin shows it behind.

## Licence fields

Not changed by this item. ADR-0180 P6 (align the `license` fields of the two `pyproject.toml` files with the root
`LICENSE`) is recorded as accepted by the owner, and the meaning of the licence for vendored copies on customer hosts
goes to counsel (C-W6-33). Those fields still read `Proprietary` here.
