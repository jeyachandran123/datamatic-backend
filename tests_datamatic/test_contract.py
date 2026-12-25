"""The pinned OpenAPI contract: deterministic export, checksum, drift and compatibility rule."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from app.datamatic.contract import (
    baseline_document,
    check,
    compare,
    export_document,
    judge,
    render,
    sha256,
    write,
)

ROOT = Path(__file__).resolve().parent.parent
PINNED = ROOT / "contracts" / "openapi" / "datamatic-api.json"
#: The approved pre-DM-05R release, copied byte for byte from its designated snapshot.
APPROVED_1_3_0 = ROOT / "contracts" / "openapi" / "approved" / "datamatic-api-1.3.0.json"
APPROVED_1_3_0_SHA256 = "047af419f197c4c6900fef07356921d09067f6a88e1515795d6e66321adb4c71"
#: The forward baseline (DM-05A): the approved DM-05R-F contract, copied from its snapshot.
APPROVED_2_0_0 = ROOT / "contracts" / "openapi" / "approved" / "datamatic-api-2.0.0.json"
APPROVED_2_0_0_SHA256 = "679d4c0adb60ad4770c08ce260488dfa02f585b95dbfe63b2f814d20cc2d6582"


def test_the_pinned_contract_matches_its_checksum_and_the_factory() -> None:
    data = PINNED.read_bytes()
    recorded = PINNED.with_name(PINNED.name + ".sha256").read_text(encoding="utf-8").split()[0]
    assert recorded == sha256(data)
    assert render(export_document()) == data
    ok, lines = check(PINNED)
    assert ok, lines


def test_export_is_deterministic_and_machine_independent(monkeypatch: pytest.MonkeyPatch) -> None:
    first = render(export_document())
    monkeypatch.setenv("DATAMATIC_ENV", "production")
    monkeypatch.setenv("DATAMATIC_MODULES", "synthetic-unknown-marker")
    second = render(export_document())
    assert first == second
    text = first.decode()
    assert b"\r\n" not in first and text.endswith("}\n")
    for marker in ("C:\\", "/Users/", "/home/", str(ROOT), "datamatic-build", "202"):
        assert marker not in text
    doc = json.loads(first)
    # DM-02 made the contract the data-mode document (1.1.0); DM-04 adds company sign-in
    # and the signed-in API as an additive minor version (1.2.0); DM-05 adds onboarding
    # (claim, organisation, people, mappings, connections) as another additive minor (1.3.0).
    # DM-05R replaced the connection owner ID with a purpose-bound selection and changed the
    # connection and owner responses: incompatible, so the application contract is 2.0.0.
    # The OpenAPI specification version is separate and the URL namespace stays /api/v1.
    # DM-05A adds the workflow health routes and one ownership field: additive, so 2.1.0.
    assert doc["info"]["version"] == "2.1.0"
    assert doc["openapi"].startswith("3.")
    assert set(doc["paths"]) == {
        "/health/live",
        "/api/v1/admin/health",
        "/health/ready",
        "/api/v1/auth/sign-in",
        "/api/v1/auth/callback",
        "/api/v1/auth/sign-out",
        "/api/v1/me",
        "/api/v1/outlets",
        "/api/v1/today",
        "/api/v1/today/evidence",
        "/api/v1/admin/employees/{employee_id}/grants",
        "/api/v1/admin/employees/{employee_id}/status",
        "/api/v1/workflows/health",
        "/api/v1/workflows/jobs",
        "/api/v1/workflows/jobs/{job_id}",
        "/api/v1/workflows/jobs/{job_id}/replay",
        "/api/v1/workflows/reviews",
        "/api/v1/setup/status",
        "/api/v1/setup/claim",
        "/api/v1/setup/organisation",
        "/api/v1/setup/organisation/nodes",
        "/api/v1/setup/organisation/nodes/{kind}/{key}",
        "/api/v1/setup/organisation/nodes/{kind}/{key}/owner",
        "/api/v1/setup/organisation/nodes/{kind}/{key}/owner-candidates",
        "/api/v1/setup/organisation/nodes/{kind}/{key}/owners",
        "/api/v1/setup/people",
        "/api/v1/setup/people/assignees",
        "/api/v1/setup/people/{employee_id}/access",
        "/api/v1/setup/mappings",
        "/api/v1/setup/mappings/batches",
        "/api/v1/setup/mappings/batches/{batch_id}/confirm",
        "/api/v1/setup/mappings/decisions",
        "/api/v1/setup/mappings/reconciliation",
        "/api/v1/setup/connections",
        "/api/v1/setup/connections/credentials",
        "/api/v1/setup/owner-candidates",
        "/api/v1/setup/connections/{connection_id}",
        "/api/v1/setup/connections/{connection_id}/state",
        "/api/v1/setup/connections/{connection_id}/reauthorise",
        "/api/v1/setup/connections/{connection_id}/verify",
    }
    ready = doc["paths"]["/health/ready"]["get"]
    assert ready["operationId"] == "getReadyStatus"
    assert set(ready["responses"]) == {"200", "503"}
    assert doc["components"]["schemas"]["ReadyStatus"]["additionalProperties"] is False


def _doc() -> dict:
    return json.loads(PINNED.read_bytes())


def test_an_incompatible_response_change_is_breaking() -> None:
    old, new = _doc(), _doc()
    new["components"]["schemas"]["LiveStatus"]["properties"]["status"]["const"] = "up"
    kinds = [(c.kind, c.where) for c in compare(old, new)]
    assert ("breaking", "GET /health/live 200 (LiveStatus).status") in kinds


@pytest.mark.parametrize(
    "mutate, kind",
    [
        (
            lambda d: d["components"]["schemas"]["LiveStatus"]["properties"].pop("service"),
            "breaking",
        ),
        (
            lambda d: d["components"]["schemas"]["LiveStatus"]["required"].remove("status"),
            "breaking",
        ),
        (lambda d: d["paths"].pop("/api/v1/admin/health"), "breaking"),
        (lambda d: d["paths"]["/health/live"]["get"].update(operationId="renamed"), "breaking"),
        (
            lambda d: d["components"]["schemas"]["LiveStatus"]["properties"].update(
                extra={"type": "string"}
            ),
            "additive",
        ),
        (
            lambda d: d["paths"].update(
                {"/health/other": copy.deepcopy(d["paths"]["/health/live"])}
            ),
            "additive",
        ),
    ],
)
def test_changes_are_classified(mutate, kind: str) -> None:  # type: ignore[no-untyped-def]
    old, new = _doc(), _doc()
    mutate(new)
    assert kind in {c.kind for c in compare(old, new)}


def test_drift_fails_the_check_and_recovery_passes(tmp_path: Path) -> None:
    pinned = tmp_path / "datamatic-api.json"
    doc = _doc()
    doc["components"]["schemas"]["LiveStatus"]["properties"]["status"]["const"] = "up"
    data = render(doc)
    pinned.write_bytes(data)
    pinned.with_name(pinned.name + ".sha256").write_text(
        f"{sha256(data)}  {pinned.name}\n", encoding="utf-8"
    )
    ok, lines = check(pinned)
    assert not ok and any("breaking" in line for line in lines)
    pinned.write_bytes(PINNED.read_bytes())
    pinned.with_name(pinned.name + ".sha256").write_bytes(
        PINNED.with_name(PINNED.name + ".sha256").read_bytes()
    )
    assert check(pinned)[0]


def test_a_breaking_change_cannot_be_pinned_without_a_major_bump(tmp_path: Path) -> None:
    pinned = tmp_path / "pinned.json"
    doc = _doc()
    doc["components"]["schemas"]["LiveStatus"]["properties"]["status"]["const"] = "up"
    pinned.write_bytes(render(doc))
    with pytest.raises(SystemExit, match="refusing to pin"):
        write(tmp_path / "out.json", pinned)
    assert not (tmp_path / "out.json").exists()


# ── DM-03: the preview harness contract, separate from the production one ────

PREVIEW = ROOT / "contracts" / "openapi" / "datamatic-preview-api.json"


def test_the_preview_contract_is_pinned_and_matches_the_harness() -> None:
    from preview_datamatic.contract import export_document as preview_document

    data = PREVIEW.read_bytes()
    recorded = PREVIEW.with_name(PREVIEW.name + ".sha256").read_text(encoding="utf-8").split()[0]
    assert recorded == sha256(data)
    assert render(preview_document()) == data
    ok, lines = check(PREVIEW, exporter=preview_document)
    assert ok, lines


def test_the_production_contract_has_no_preview_route() -> None:
    production = json.loads(PINNED.read_bytes())
    assert not any("preview" in path or "harness" in path for path in production["paths"])
    assert production["info"]["version"] == "2.1.0"
    preview = json.loads(PREVIEW.read_bytes())
    # The harness runs in standalone mode, so /health/ready (data mode) is not in it; every
    # path the two share is byte-for-byte the same operation.
    shared = sorted(set(production["paths"]) & set(preview["paths"]))
    assert shared == ["/api/v1/admin/health", "/health/live"]
    for path in shared:
        assert preview["paths"][path] == production["paths"][path]


# ── DM-05R final corrections: judged against the approved release, not the pin ──


def _versioned(doc: dict, version: str) -> dict:
    out = copy.deepcopy(doc)
    out["info"]["version"] = version
    return out


def test_the_approved_baselines_are_the_untouched_designated_snapshots() -> None:
    assert sha256(APPROVED_1_3_0.read_bytes()) == APPROVED_1_3_0_SHA256
    assert baseline_document(APPROVED_1_3_0)["info"]["version"] == "1.3.0"
    assert sha256(APPROVED_2_0_0.read_bytes()) == APPROVED_2_0_0_SHA256
    assert baseline_document(APPROVED_2_0_0)["info"]["version"] == "2.0.0"


def test_dm05a_only_adds_to_the_approved_2_0_0_release() -> None:
    """The forward baseline: every difference is additive, and a minor version covers it."""
    base, candidate = baseline_document(APPROVED_2_0_0), export_document()
    changes = compare(base, candidate)
    assert changes and all(c.kind == "additive" for c in changes), [str(c) for c in changes]
    ok, lines = judge(base, candidate)
    assert ok, lines
    # Left at 2.0.0 the same additions would be refused: they need the new version.
    assert not judge(base, _versioned(candidate, "2.0.0"))[0]


def test_a_tampered_baseline_is_refused(tmp_path: Path) -> None:
    copy_ = tmp_path / APPROVED_1_3_0.name
    copy_.write_bytes(APPROVED_1_3_0.read_bytes().replace(b'"1.3.0"', b'"1.3.1"', 1))
    copy_.with_name(copy_.name + ".sha256").write_bytes(
        APPROVED_1_3_0.with_name(APPROVED_1_3_0.name + ".sha256").read_bytes()
    )
    with pytest.raises(SystemExit, match="checksum"):
        baseline_document(copy_)


def test_the_dm05r_changes_are_breaking_and_found_in_requests_and_responses() -> None:
    changes = compare(baseline_document(APPROVED_1_3_0), export_document())
    found = {(c.kind, c.where, c.what) for c in changes}
    expected = {
        (
            "breaking",
            "POST /api/v1/setup/connections body (ConnectionCreate).owner_id",
            "property removed",
        ),
        (
            "breaking",
            "POST /api/v1/setup/organisation/nodes/{kind}/{key}/owner body"
            " (OwnerAssign).owner_selection",
            "required property added",
        ),
        (
            "breaking",
            "GET /api/v1/setup/organisation 200 (OrgList).nodes[] (OrgNode).owner"
            " (OwnerSummary).employee_id",
            "property removed",
        ),
        (
            "breaking",
            "GET /api/v1/setup/connections 200 (Connections).connections[] (ConnectionView).state",
            'response enum value(s) added: "owner_required"',
        ),
        (
            "breaking",
            "GET /api/v1/setup/people 200 (People).people[] (Person).role_label",
            "response may now be null",
        ),
    }
    assert expected <= found, sorted(found)
    # Breaking changes are reported even though operations were added in the same release.
    assert ("additive", "POST /api/v1/setup/people/assignees", "operation added") in found


@pytest.mark.parametrize(
    "version, accepted",
    [("1.3.0", False), ("1.4.0", False), ("1.3.1", False), ("2.0.0", True)],
)
def test_the_candidate_needs_a_major_version_over_the_approved_release(
    version: str, accepted: bool
) -> None:
    ok, lines = judge(baseline_document(APPROVED_1_3_0), _versioned(export_document(), version))
    assert ok is accepted, lines
    assert ("accepted" if accepted else "rejected") in lines
    if not accepted:
        assert "refused: breaking change(s) need major version 2.0.0" in lines


def test_an_additive_control_needs_only_a_minor_version() -> None:
    base = baseline_document(APPROVED_1_3_0)
    additive = _versioned(base, "1.4.0")
    additive["components"]["schemas"]["LiveStatus"]["properties"]["extra"] = {"type": "string"}
    additive["paths"]["/health/other"] = copy.deepcopy(additive["paths"]["/health/live"])
    additive["paths"]["/health/other"]["get"]["operationId"] = "getOtherStatus"
    ok, lines = judge(base, additive)
    assert ok, lines
    assert all(not line.startswith("breaking") for line in lines)
    same_version, lines = judge(base, _versioned(additive, "1.3.0"))
    assert not same_version and "refused: changes need a new version" in lines


@pytest.mark.parametrize(
    "mutate, expected",
    [
        (
            lambda d: d["components"]["schemas"]["ConnectionCreate"]["properties"].pop(
                "owner_selection"
            ),
            "(ConnectionCreate).owner_selection: property removed",
        ),
        (
            lambda d: d["components"]["schemas"]["ConnectionCreate"]["required"].append(
                "credential_id"
            ),
            "(ConnectionCreate).credential_id: now required",
        ),
        (
            lambda d: d["components"]["schemas"]["ConnectionStateChange"]["properties"]["state"][
                "enum"
            ].remove("enabled"),
            'request enum value(s) removed: "enabled"',
        ),
        (
            lambda d: d["components"]["schemas"]["Readiness"]["properties"]["owner"]["enum"].append(
                "unknown"
            ),
            'response enum value(s) added: "unknown"',
        ),
        (
            lambda d: d["components"]["schemas"]["ConnectionView"]["properties"].update(
                revision={"anyOf": [{"type": "integer"}, {"type": "null"}]}
            ),
            "(ConnectionView).revision: response may now be null",
        ),
        (
            lambda d: d["components"]["schemas"]["ConnectionView"]["properties"].update(
                revision={"type": "string"}
            ),
            "(ConnectionView).revision: type changed: integer -> string",
        ),
        (
            lambda d: d["components"]["schemas"]["PeopleLookup"]["properties"]["query"].update(
                maxLength=30
            ),
            "request maxLength tightened: 60 -> 30",
        ),
        (
            lambda d: d["components"]["schemas"]["ConnectionView"]["required"].remove("owner"),
            "(ConnectionView).owner: no longer always present",
        ),
    ],
)
def test_a_future_incompatible_change_under_an_unchanged_2_0_0_is_refused(
    mutate, expected: str  # type: ignore[no-untyped-def]
) -> None:
    pinned = baseline_document(APPROVED_2_0_0)
    assert pinned["info"]["version"] == "2.0.0"
    future = copy.deepcopy(pinned)
    mutate(future)
    ok, lines = judge(pinned, future)
    assert not ok, lines
    assert any(line.startswith("breaking") and expected in line for line in lines), lines
    assert judge(pinned, _versioned(future, "3.0.0"))[0]


def test_an_unchanged_document_is_accepted_at_its_own_version() -> None:
    ok, lines = judge(_doc(), _doc())
    assert ok and lines[1] == "accepted", lines


def test_the_version_never_goes_down() -> None:
    ok, lines = judge(_doc(), _versioned(_doc(), "1.9.0"))
    assert not ok and "refused: the version went down" in lines
