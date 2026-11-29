# federation-broker

Inter-org crossing-decision service: it DECIDES whether a governed request
may cross the org boundary and ledgers the verdict; it does not carry the
traffic. Inbound, a counterparty org's agent may exchange a governed request
with ours only if its **manifest** declares federation with us and our
**contract** (registered by the GC) covers the requested scope and data
class. Outbound, our own agent is held to the mirror of the same rules
against the same contract. FIELD letter **F** (Federation). Exec owners:
**CIO / GC**.

## Decision sequence (first failing clause decides)

### Inbound (`direction: "inbound"`, the default)

| # | Check | Clause on failure |
|---|---|---|
| 1 | Counterparty manifest is VALID (`field validate`) | `I.manifest` BLOCK |
| 2 | Manifest declares `isolated: false` | `F.isolated` BLOCK |
| 3 | Manifest lists our org in `allowed_peers` | `F.peer` BLOCK |
| 4 | We hold an active contract for that org | `F.peer` BLOCK |
| 5 | The contract holds their Ed25519 public key (a keyless contract BLOCKs inbound, D-19) and the manifest signature is present and valid | `F.peer` BLOCK |
| 6 | Requested scope ∈ contract `allowed_scopes` | `F.peer` BLOCK |
| 7 | Data class ∈ contract `allowed_data_classes` | `F.peer` BLOCK |

### Outbound (`direction: "outbound"`) — our agent asks to cross out

| # | Check | Clause on failure |
|---|---|---|
| 1 | OUR manifest is VALID | `I.manifest` BLOCK |
| 2 | OUR manifest declares `isolated: false` | `F.isolated` BLOCK |
| 3 | OUR `allowed_peers` names the counterparty org (the same lenient case-insensitive substring rule the inbound check uses for our org) | `F.peer` BLOCK |
| 4 | We hold an active contract for that org — the SAME contract as inbound: one GC instrument covers both directions | `F.peer` BLOCK |
| — | *Signature step: SKIPPED.* The contract key is the counterparty's; it cannot verify our own manifest | — |
| 5 | Requested scope ∈ contract `allowed_scopes` | `F.peer` BLOCK |
| 6 | Data class ∈ contract `allowed_data_classes` | `F.peer` BLOCK |

The outbound verdict's `agent_id` is `<home_org>/<our agent>`; an ALLOW on a
keyed contract says in its reasons that the signature step was skipped.

### Request names per direction

| Field | Inbound | Outbound |
|---|---|---|
| `direction` | `"inbound"` (default) | `"outbound"` |
| `counterparty_org` | required — the org asking in | required — the org we cross into |
| `counterparty_agent_id` | required — their agent | optional — the peer agent called (recorded, not checked) |
| `counterparty_manifest` | required — their manifest | refused (422) |
| `manifest_signature` | required (the contract must hold their key: inbound needs one) | refused (422) — never checked outbound |
| `agent_id` | refused (422) | required — OUR agent |
| `manifest` | refused (422) | required — OUR agent's manifest |
| `scope`, `data_class`, `request_summary` | same | same |

Every crossing verdict is a ledger event (`federation.allow|block`) whose
payload carries `direction`; the verdict's `context` carries `direction`,
`home_org` and `counterparty_org`.

Every contract **write** is a ledger event too (C-553): `federation.contract.registered` (a new contract id),
`federation.contract.replaced` (a write under an existing id: a moved org, a swapped, added or removed key, changed
scopes, a reactivation, or the same text again), `federation.contract.deactivated` (an active contract written
inactive) and `federation.contract.refused` (a second active contract for an org, 409). The payload carries the
contract id, the org, `active_before` and `active_after`, `key_present_before` and `key_present_after`, a 12-digit
fingerprint of the PUBLIC key (`key_fp_before`, `key_fp_after`; never the key, and never a fingerprint of private-key
material) and, for a refusal, the contract that already holds the org. The operator fields come from the same
`operator_auth` merge every other service's write record uses. Delivery is best effort like the crossing records: a
ledger that cannot be reached never undoes or refuses the write, and the gap is logged by exception type only.
A write refused with 422 (a bad body, a bad org name or key) changes nothing and records nothing here; under an
operator layer the guard's own `operator.*` rows still record the attempt. The gap is countable: `GET /health` shows
`contract_ledger_gaps`, how many of these records failed to deliver since the process started (a count only; a
broker with no ledger counts none). The record is appended after the write commits, so a crash between the two leaves
a write with no record and no count: "every write is a ledger event" cannot be audited from the ledger alone.

An org name is checked on write with the normaliser the store compares by (C-553): stripped, at most
256 characters, and refused (422, the message names the rule and never the name) when nothing is left after
normalising, when it has no letter, digit, punctuation or symbol (combining marks only), or when it holds a control
character (newline, tab, NUL) or a format, separator, private-use, surrogate or unassigned character: Unicode
categories Cc, Cf, Zl, Zp, Co, Cs, Cn and any space separator other than the ASCII space (no-break and ideographic
spaces), plus the invisible characters PR 322's normaliser drops (Hangul fillers, Mongolian selectors, the braille
blank, the object replacement character). Visible punctuation, marks inside a name and letters of any script pass,
and so do confusable letters (a Cyrillic look-alike is a different org; documented, not changed). Rows stored before
the rule still list and still decide crossings as before.

Two limits of that rule, stated so an operator is not surprised (reviewer C-1058 F-395-2, F-395-3): every format
character (category Cf) is refused, so a name that needs a zero-width non-joiner (some Persian spellings) or a
zero-width joiner (joined emoji, some Indic conjuncts) cannot be registered; register the spelling without it. And
"unassigned" is whatever the running Python's Unicode table says, so a character added in a newer Unicode version
is refused on one deployment and accepted on another with a newer interpreter; the broker does not pin a table
version, so keep the interpreters of one estate on the same minor version.

## API & CLI

`PUT /contracts/{id}` · `GET /contracts` · `POST /crossing` · `GET /health`

```
fedbroker add-contract FED-2026-001 --org "Borealis Example Corp" \
  --scope "exchange invoice status" --data-class "invoice metadata" [--ref gc-vault/...] \
  [--pubkey their-public.pem]          # PEM file or PEM text; exit 1 unless exactly one Ed25519 public key
fedbroker crossing --org ... --agent-id ... --manifest their-manifest.yaml \
  --scope ... --data-class ... [--signature B64]      # exit 0 ALLOW, 1 BLOCK
fedbroker crossing --direction outbound --org "Borealis Example Corp" \
  --agent-id invoicing-agent --manifest our-manifest.yaml --scope ... --data-class ...
fedbroker keygen [--out-dir DIR]  |  fedbroker sign --manifest m.yaml --key private.pem
fedbroker serve [--port 8010]
```

`--pubkey` is validated BEFORE any request as exactly one Ed25519 public key
PEM block — nothing before or after it but whitespace, so
`cat public.pem private.pem`, a trailing note or a second key is refused
(exit 1, nothing sent, the value never echoed). The same validator sits on
`FederationContract.counterparty_pubkey_pem`, so a raw `PUT` with a bad key
is a 422, and that 422 never quotes the request (`input` is dropped from
every validation error). The key is sent, stored and listed in canonical
PEM form. `add-contract` REPLACES a contract with the same id:
re-registering without `--pubkey` makes it keyless again, and a keyless contract BLOCKs every inbound crossing (it stays valid outbound).

Agents ask from code with the field-agent SDK (`FieldAgent.cross` /
`fieldagent cross`, `FIELD_FEDERATION_URL`) — the SDK asks this service; it
never relays traffic.

Home org comes from `FIELD_ORG_NAME` (default "Spin State Labs").

## Enforced vs. Declared

| Guarantee | Status | How |
|---|---|---|
| Invalid counterparty manifests never cross | **Enforced in code** | validity checked first; adversarial test presents an unsealed-ledger manifest with a flattering peer entry |
| Isolated counterparties never cross | **Enforced in code** | `F.isolated` |
| No contract / out-of-contract scope or data class ⇒ BLOCK | **Enforced in code** | contract store lookup + allowlists |
| Every crossing is a ledger event | **Enforced in code** (best-effort delivery) | `federation.*` events |
| Every contract write, including a refused one, is a ledger event; the key is never in it | **Enforced in code** (best-effort delivery) | `federation.contract.*` events (`tests/test_contract_ledger_c553.py`) |
| An org name is not blank, control-laden, zero-width or over-long | **Enforced in code** | `validate_org_name` on write, the normaliser the store compares by (C-553) |
| Keyed contracts: unsigned or tampered manifests never cross INBOUND | **Enforced in code** | Ed25519 verify against the contract-registered public key; adversarial tests cover missing signature, tampered manifest, and wrong key |
| A contract key is exactly one Ed25519 public key, and nothing else | **Enforced in code** | validated on write — CLI `--pubkey` exit 1 before any request, API 422 (`tests/test_federation_pubkey_cli.py`: garbage, PEM-shaped garbage, private key, X25519, truncated, blank, non-ASCII, a public key with a private key appended, with trailing text, with leading text, two public keys); only whitespace may differ from the canonical PEM, which is what is stored and listed; a row stored before this check still lists, and its inbound crossings BLOCK (never keyless) |
| A pasted private key is never quoted back or served to a lister | **Enforced in code** | the CLI error and the API 422 never quote the value (`input` dropped from every 422; `hide_input_in_errors` on the model); a legacy stored key containing a `PRIVATE KEY` PEM label lists as `<withheld: …>` and still fails closed (`test_legacy_row_holding_private_key_material_lists_withheld_and_fails_closed`) |
| A presented manifest holding a lone surrogate, or nested past 64 levels or past 50,000 values, never reaches a decision or the ledger | **Enforced in code** | `counterparty_manifest` and `manifest` are walked iteratively (explicit stack, no recursion) on parse: text not encodable as UTF-8 (key or value, any depth), depth over 64, or more than 50,000 values is a 422 naming the field, never the text, and no ledger append (`tests/test_lone_surrogate.py`); a body too deep for the JSON parser itself is its own 4xx, never a 500 |
| Our invalid / isolated / off-peer manifests never cross OUTBOUND | **Enforced in code** | outbound mirror: `I.manifest` checked before the peer list or contract store is read (adversarial test), then `F.isolated`, `F.peer` (`tests/test_federation_outbound.py`) |
| Outbound: no contract / out-of-contract scope or data class ⇒ BLOCK | **Enforced in code** | the same contract lookup and allowlists as inbound |
| With operator checks armed, a crossing is asked by an operator with the `crossing` scope, or by the named agent with its own active token (`x-field-token`), outbound only | **Enforced in code** under enforce; recorded under log-only; not checked when off | `POST /introspect` on delegation-authority must answer active for that agent; anything else falls to the operator check (`tests/test_crossing_caller.py`). No operators file may name `crossing` until every service runs a release that knows it |
| Every verdict and ledger event names its direction | **Enforced in code** | `context.direction` + ledger `payload.direction`; request fields of the other direction are refused (422) |
| Outbound under enforce: the manifest decided on is the registered one | **Enforced in code** | read from the registry record's `manifest_ref` for an active agent; the request's copy is not read; no record, no ref or an unreadable file BLOCKs (`I.manifest`). Log-only decides on the caller's and says in the verdict how the registry's compares (`tests/test_crossing_registry_manifest.py`) |
| Outbound: the manifest presented is the agent's real, registered one, when the operator layer is off or log-only | **Declared only** | our agent presents its own manifest; the broker does not fetch the registry's `manifest_ref` or check that `agent_id` matches it. Outbound is not signature-checked (asymmetry above) |
| Outbound: an agent asks before it crosses | **Declared only** | cooperative — the broker decides what it is asked; an agent that crosses without asking is invisible to it |
| The manifest is *their real one* (inbound) | **Enforced in code** | an INBOUND crossing needs a contract key: a keyless contract BLOCKs inbound (`F.peer`, "inbound crossings require a contract key", C-175, Don D-19) and a keyed one checks the signature; a keyless contract stays valid OUTBOUND |
| A signed manifest is fresh, and the presenter is its owner (replay) | **Declared only** | the signature proves the manifest's origin, not its freshness or who presents it: there is no replay protection (no nonce, timestamp or window is checked; a captured signed manifest verifies again), and the ALLOW is advisory, since the broker decides and does not carry the traffic (the field-agent SDK's `cross` asks first, a cooperative perimeter) |
| The contract was actually signed by both GCs | **Declared only** | `contract_ref` points at the instrument; the broker records, it does not verify signatures |
| Traffic *content* stays inside the declared data class | **Declared only** | the broker gates the request envelope, not a payload inspection |

## LIMITS

- Manifest signing (`fedbroker keygen` / `sign`) provides *authenticity*
  only when the contract carries the counterparty's public key — and an
  inbound crossing is refused without one (C-175), so a keyless contract is
  usable only OUTBOUND. Key exchange is
  out-of-band (the GC receives the public key with the contract
  instrument); there is no revocation/rotation protocol for keys yet.
- One active contract per counterparty org, compared by a normalised name (Unicode NFKC, case-folded, whitespace
  collapsed, invisible characters dropped: `ACME  Corp` is `Acme Corp`; C-483). MERGED (dropped): every Unicode format
  character (zero-width space, soft hyphen, direction marks, byte-order mark, the joiners) and a listed set of other
  invisibles (combining grapheme joiner, variation selectors including the Mongolian ones, Hangul fillers, Khmer inherent
  vowels, Braille blank). That list is a chosen SUBSET of Unicode's default-ignorable set, not all of it: the reserved
  unassigned default-ignorable code points (such as U+2065 and U+FFF0-FFF8) and U+16FE4 are left out on purpose.
  KEPT as part of the name: visible marks (an enclosing circle, the vowel signs and tone marks of Hindi or Thai
  names). NOT merged: look-alike letters (Cyrillic or Greek) and punctuation: `Acme` written with a Cyrillic `А` is
  another org. A second active one is refused on write with 409 (C-461), across
  processes: the partial unique index is what prevents a duplicate active row; the `BEGIN IMMEDIATE` write
  transaction is what makes the loser a clean 409 instead of a surfaced lock error (without it, concurrent writers
  failed with a locked-database error in a reviewer's probe). A database from before the rule that already holds
  two active rows for one org still opens: it logs a warning naming the ids, skips the index, and resolves to the
  lowest contract id (compared as text, so `FED-10` sorts before `FED-9`), and that one contract covers
  BOTH directions (one GC instrument). There are no direction-specific
  scopes.
- Outbound skips the signature step by design: a keyed contract holds the
  COUNTERPARTY's key, which cannot verify our own manifest. Outbound
  authenticity rests on our own registry/deploy controls, not on this
  service.
- The peer match is a lenient case-insensitive substring in both directions
  ("Borealis" matches "Borealis Example Corp (Canada)"). Outbound the needle
  is the request's `counterparty_org`, so the exact-name contract lookup
  that follows is what actually binds the org.
- A legacy contract row whose stored key fails the Ed25519 check (now
  including a valid key with other text around it) fails its inbound
  crossings closed; re-register it with `--pubkey` to fix it. It lists as
  stored, except that key text carrying a `PRIVATE KEY` PEM label is listed
  as `<withheld: …>`. Private material in any other shape (e.g. an unarmored
  secret appended to a legacy key) cannot be recognised and lists as stored.
- API authn: optional shared-secret header (`FIELD_SHARED_SECRET` → `x-field-auth`), enforced by middleware when set; off by default for local demos. `/health` stays open for probes. Transport is plain HTTP — TLS belongs to a fronting proxy in real deployments.

### Org-name matching: the joiner collision (C-483; ruled by Don, round 3)

Org names are compared by a normalised key (see LIMITS). The key drops the zero-width joiner U+200D and the
zero-width non-joiner U+200C along with the other invisible characters, on purpose: an invisible character must not
make a second active contract for a visually identical name. The cost: in scripts where a joiner changes how a word is
shaped or read (for example a Persian name with and without a ZWNJ, a Hindi conjunct with and without a ZWJ), two
DIFFERENT names are ONE org. Registering the second while the first is active is refused with 409, and an inbound
crossing naming either spelling finds the one contract. This fails closed: a false 409 (the operator deactivates the
first or registers it under another name), never a second contract and never a bypass. The stored name is kept exactly
as written; only the comparison key drops the joiners. Decision: keep merging joiners and invisible marks, and
document this case.

### Deactivating and reactivating a contract (S10-21)

`fedbroker deactivate CONTRACT_ID` re-registers the stored contract with `active: false` and nothing else changed (same id, key, scopes and reference), so the operator never hand-writes the PUT body or re-pastes the key. While no contract for the org is active, crossings for that org are BLOCKed with "no active federation contract", and the org may register a new contract id (one active contract per org). `fedbroker activate CONTRACT_ID` turns it back on; it is refused with the same 409 while another active contract holds the org. An unknown id is one line, exit 1. The PUT goes through the operator-guarded write, so the operator pair is attached like `add-contract`. Both requests (the GET and the PUT) go through one `httpx.Client` built with `trust_env=False` and `follow_redirects=False`, so the perimeter secret, the operator pair and the contract's public key never travel through an ambient proxy or a redirect. Last write wins: the verbs GET and then PUT, so a change made to the same contract between the two is overwritten. Two rows cannot be flipped with these verbs, because the re-PUT goes through the write model and is refused 422: a contract whose stored key held private-key material (`GET /contracts` serves the `<withheld: ...>` placeholder in its place, and the re-PUT of that placeholder is not a public key), and a legacy row with a name over 256 characters (writes keep the `NAME_MAX` cap). Re-register such a contract with `add-contract` under a valid id and key.
