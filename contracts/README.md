# Datamatic API contract

`openapi/datamatic-api.json` is the Datamatic API's OpenAPI document, exported from the code
by `app/datamatic/contract.py`. The API owns it: the web app keeps a pinned copy and generates
its types from that copy, never the other way round.

- **Deterministic.** Keys are sorted, indent is 2, line endings are LF, the file ends with a
  newline, and the export uses fixed synthetic settings. The same code always gives the same
  bytes, whatever machine or environment exports it.
- **Checksummed.** `openapi/datamatic-api.json.sha256` holds its SHA-256. `check` fails if
  either file is edited by hand.
- **Versioned.** `info.version` is the *application contract's* version and follows semantic
  versioning; it is **`2.1.0`** now. It is not the OpenAPI specification version (the
  document's top-level `openapi` field, `3.1.x`, which only says which OpenAPI dialect the file
  is written in) and it is not the URL namespace: every route stays under `/api/v1`. A major
  contract version does not move the routes; it tells clients that the document changed in a
  way an older client cannot follow.
- **One document for both modes.** It is exported in data mode, so it includes readiness. A
  standalone API serves a subset (no `/health/ready`), which the web app handles: it calls
  readiness only when its server is configured for data mode.

## The preview harness contract

`openapi/datamatic-preview-api.json` (with its `.sha256`) describes the **local preview
harness** in `preview_datamatic/` (DM-03): the production routes it shares, byte-identical,
plus the synthetic Today routes under `/api/v1/preview`. It is a separate document on purpose:
the production contract above never lists a preview route, and a test asserts both. The
harness's `/harness/v1` controls are in neither. `contract --preview` compares and
re-exports it under the same compatibility rule; it is `1.0.0`.

## 2.0.0 (DM-05R) and the paired client upgrade

DM-05R replaced the employee-ID owner fields with opaque, purpose-bound selections and changed
connection responses. That is incompatible with a 1.x client, so the project adopted `2.0.0`
(DM-05R-F). Against the approved 1.3.0 release the checker reports 11 breaking and 10 additive
changes, among them: `owner_id` removed from `ConnectionCreate` and `ConnectionUpdate`;
`owner_inactive`, `owner.employee_id` and `owner.since` removed from `ConnectionView`;
`owner_required` added to the connection `state` and check `outcome` enums (a 1.x client could
not handle the new value); `OrgNode.owner.employee_id` removed; `OwnerAssign.owner_selection`
a new required property; `Person.role_label` may now be null. Sensitive fields were not
restored for compatibility.

The web app is upgraded in the same change, as a pair: it pins the 2.0.0 document, regenerates
its types from it, and its proxy allowlist forwards the new purpose-specific lookups
(`.../owner-candidates`, `setup/people/assignees`) and `ga_` selections in person paths. A 1.x
web app must not be deployed against a 2.0.0 API, nor the other way round.

## 2.1.0 (DM-05A)

Additive: the five `/api/v1/workflows/...` operations, and the new properties behind the first
role and outlet owner review. `openapi/approved/datamatic-api-2.0.0.json` is the forward baseline;
the 1.3.0 file stays as the historical fixture, and `check` verifies both. The signed envelopes
between Datamatic and the workflow engine are private: they carry their own `v` and are not in
this document.

## Compatibility rule

`app/datamatic/contract.py` compares two documents and lists each change as **breaking** or
**additive**. It follows `$ref`s into `components/schemas` (and a single `allOf`), compares
each component once per direction, and inspects request bodies, parameters and responses:
fields, requiredness, types, nullability, enums and request constraints. Direction matters:

| Breaking (needs a new major version) | Additive (minor version) |
|---|---|
| an operation removed, or its `operationId` changed | an operation added |
| a request parameter or property newly required, or a new required one | an optional request property added |
| a request enum value, type or nullability removed; a request pattern or format changed; a request bound tightened | a request bound loosened |
| a response property removed, or made optional | a response property added |
| a response enum value **added**, a response that may now be null, a type changed | a response enum value removed |
| a response status removed | |

A breaking change is reported even when the same release also adds an endpoint.

- `python scripts\datamatic.py contract` compares the running code with the pin;
  `contract --write` refuses a breaking change unless the major number has gone up, and a
  version may never go down.
- `python -m app.datamatic.contract compat --baseline FILE [--candidate FILE]` judges a
  candidate against an **approved release**, not against its own regenerated pin. `check`
  runs it against `openapi/approved/datamatic-api-2.0.0.json`, the approved baseline, and
  `datamatic-api-1.3.0.json`, the pre-DM-05R contract. Both were byte-copied from a pre-change
  source snapshot and are verified by their `.sha256` before use. An approved file is never
  rewritten; a tampered copy is refused.
- `tests_datamatic/test_contract.py` shows the rule working: the DM-05R changes are rejected
  at 1.3.0, 1.3.1 and 1.4.0 and accepted at 2.0.0; an additive-only change is accepted at a
  minor bump; eight future incompatible changes are each rejected under an unchanged 2.0.0.

`check` fails on any difference between code and pin, so no change, breaking or not, can
ship unnoticed.

## Updating the web app's copy

```powershell
python scripts\datamatic.py contract --write
cd ..\datamatic-frontend
node scripts/datamatic.mjs contract --sync ..\datamatic-backend\contracts\openapi\datamatic-api.json
node scripts/datamatic.mjs check
```

The preview copy is updated the same way with `contract --preview --write` here and
`contract --sync-preview <path>` in the web app.
