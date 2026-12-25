"""DM-05 pure rules, without a database: the mapping file, trading dates, the operator step's
input checks, the credential adapters and the stack's onboarding guards.

The database-backed behaviour (claim, grants, organisation, mappings, connections) is in
``tests_datamatic/db/test_onboarding.py``.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
from datetime import UTC, date, datetime, time
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from app.datamatic.db import operator
from app.datamatic.onboarding import credentials
from app.datamatic.onboarding import mapping_csv as mc
from app.datamatic.onboarding.trading import trading_date

ROOT = Path(__file__).resolve().parents[1]
HEADER = "source_code,destination_kind,destination_key,effective_from,effective_to,exclude_reason\n"
DESTINATIONS = {
    ("outlet", "tampines"): mc.Destination("outlet", "tampines", "Tampines", "active"),
    ("outlet", "jurong-east"): mc.Destination("outlet", "jurong-east", "Jurong East", "active"),
    ("outlet", "closed"): mc.Destination("outlet", "closed", "Closed outlet", "inactive"),
}


def rows(body: str, current: list[mc.Current] | None = None) -> list[mc.Row]:
    return mc.classify(mc.parse(HEADER + body), DESTINATIONS, current or [])


def by_code(result: list[mc.Row]) -> dict[str, tuple[str, str]]:
    return {r.source_code: (r.status, r.reason) for r in result}


# ── the mapping file ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("text", "code"),
    [
        ("x" * (mc.MAX_BYTES + 1), "file_too_large"),
        (HEADER + "A\x00,outlet,tampines,2026-01-01,,\n", "not_text"),
        ("\n\n", "empty_file"),
        ("code,outlet\nA,tampines\n", "unexpected_header"),
        (HEADER, "no_rows"),
        (
            HEADER + "".join(f"C{i},outlet,tampines,2026-01-01,,\n" for i in range(201)),
            "too_many_rows",
        ),
        (HEADER + 'A,outlet,"tampines\n', "malformed_csv"),
    ],
    ids=lambda v: v if isinstance(v, str) and len(v) < 30 else "",
)
def test_a_file_that_cannot_be_previewed_is_refused_as_a_whole(text: str, code: str) -> None:
    with pytest.raises(mc.MappingFileError) as refused:
        mc.parse(text)
    assert refused.value.code == code


def test_a_bom_and_header_case_are_tolerated() -> None:
    assert mc.parse("\ufeff" + HEADER.upper() + "A,outlet,tampines,2026-01-01,,\n") == [
        ["A", "outlet", "tampines", "2026-01-01", "", ""]
    ]


@pytest.mark.parametrize("cell", ["=1+1", "+cmd", "-2", "@SUM(A1)", "\tx"])
def test_cells_are_data_never_formulas(cell: str) -> None:
    result = rows(f'"{cell}",outlet,tampines,2026-01-01,,\nB,outlet,tampines,2026-01-01,,\n')
    assert (result[0].status, result[0].reason, result[0].apply) == (
        "invalid",
        "formula_like_value",
        False,
    )
    assert result[1].status == "mapped"


def test_every_row_gets_a_status_and_a_reason() -> None:
    result = rows(
        "STORE-TAM,outlet,tampines,2026-01-01,,\n"
        "STAFF-MEAL,,,2026-01-01,,staff_meal\n"
        "NEW-CODE,,,2026-01-01,,\n"
        "BAD CODE,outlet,tampines,2026-01-01,,\n"
        "D1,outlet,tampines,01/01/2026,,\n"
        "D2,outlet,tampines,,,\n"
        "D3,outlet,tampines,2026-02-01,2026-01-01,\n"
        "X1,outlet,tampines,2026-01-01,,staff_meal\n"
        "X2,,,2026-01-01,,Not A Reason\n"
        "K1,warehouse,tampines,2026-01-01,,\n"
        "S1,outlet,orchard,2026-01-01,,\n"
        "S2,outlet,closed,2026-01-01,,\n"
        "SHORT,outlet\n"
    )
    assert by_code(result) == {
        "STORE-TAM": ("mapped", "valid"),
        "STAFF-MEAL": ("excluded", "excluded_by_file"),
        "NEW-CODE": ("unmapped", "no_destination"),
        "BAD CODE": ("invalid", "invalid_code"),
        "D1": ("invalid", "invalid_date"),
        "D2": ("invalid", "missing_effective_from"),
        "D3": ("invalid", "invalid_period"),
        "X1": ("invalid", "excluded_with_destination"),
        "X2": ("invalid", "invalid_exclude_reason"),
        "K1": ("invalid", "invalid_destination"),
        "S1": ("invalid", "destination_not_available"),
        "S2": ("invalid", "destination_inactive"),
        "": ("invalid", "malformed_row"),
    }
    assert [r.line for r in result] == list(range(2, 15))
    assert mc.summary(result) == {
        "mapped": 1,
        "unmapped": 1,
        "ambiguous": 0,
        "invalid": 10,
        "excluded": 1,
    }


def test_nothing_is_guessed_from_a_name() -> None:
    # "Tampines" is a name, not a key; a near-miss key is not corrected.
    result = rows("A,outlet,Tampines,2026-01-01,,\nB,outlet,tampine,2026-01-01,,\n")
    assert [(r.status, r.reason) for r in result] == [
        ("invalid", "invalid_destination"),
        ("invalid", "destination_not_available"),
    ]
    assert all(r.destination_name is None for r in result)


def test_duplicates_and_ambiguous_codes_in_one_file() -> None:
    result = rows(
        "DUP,outlet,tampines,2026-01-01,,\n"
        "DUP,outlet,tampines,2026-01-01,,\n"
        "AMB,outlet,tampines,2026-01-01,,\n"
        "AMB,outlet,jurong-east,2026-03-01,,\n"
        "SEQ,outlet,tampines,2026-01-01,2026-01-31,\n"
        "SEQ,outlet,jurong-east,2026-02-01,,\n"
    )
    assert [(r.source_code, r.status, r.reason) for r in result] == [
        ("DUP", "mapped", "valid"),
        ("DUP", "invalid", "duplicate_row"),
        ("AMB", "ambiguous", "ambiguous_code"),
        ("AMB", "ambiguous", "ambiguous_code"),
        ("SEQ", "mapped", "valid"),
        ("SEQ", "mapped", "valid"),
    ]


def test_rows_against_confirmed_mappings_are_unchanged_or_conflicts() -> None:
    current = [
        mc.Current("SAME", "mapped", "outlet", "tampines", date(2026, 1, 1), None),
        mc.Current("OTHER", "mapped", "outlet", "tampines", date(2026, 1, 1), None),
        mc.Current("OLD", "mapped", "outlet", "tampines", date(2025, 1, 1), date(2025, 12, 31)),
    ]
    result = rows(
        "SAME,outlet,tampines,2026-01-01,,\n"
        "OTHER,outlet,jurong-east,2026-06-01,,\n"
        "OLD,outlet,jurong-east,2026-01-01,,\n",
        current,
    )
    assert [(r.status, r.reason, r.apply) for r in result] == [
        ("mapped", "already_mapped", False),
        ("invalid", "conflicts_with_current", False),
        ("mapped", "valid", True),
    ]


def test_the_digest_binds_the_exact_preview() -> None:
    a = rows("A,outlet,tampines,2026-01-01,,\n")
    b = rows("A,outlet,jurong-east,2026-01-01,,\n")
    assert mc.digest("pos", "till", a) == mc.digest(
        "pos", "till", rows("A,outlet,tampines,2026-01-01,,\n")
    )
    assert (
        len(
            {mc.digest("pos", "till", a), mc.digest("pos", "till", b), mc.digest("pos", "other", a)}
        )
        == 3
    )


# ── trading dates ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("instant", "cutoff", "expected"),
    [
        # 03:30 SGT on 24 December, before a 04:00 cutoff: still the 23rd.
        (datetime(2026, 12, 23, 19, 30, tzinfo=UTC), time(4, 0), date(2026, 12, 23)),
        # 04:30 SGT: the 24th.
        (datetime(2026, 12, 23, 20, 30, tzinfo=UTC), time(4, 0), date(2026, 12, 24)),
        # Exactly at the cutoff: the new day.
        (datetime(2026, 12, 23, 20, 0, tzinfo=UTC), time(4, 0), date(2026, 12, 24)),
        # No cutoff: midnight.
        (datetime(2026, 12, 23, 16, 30, tzinfo=UTC), None, date(2026, 12, 24)),
    ],
)
def test_the_trading_date_follows_the_outlets_zone_and_cutoff(
    instant: datetime, cutoff: time | None, expected: date
) -> None:
    assert trading_date(instant, "Asia/Singapore", cutoff) == expected


def test_a_daylight_saving_zone_uses_local_time_on_each_side() -> None:
    # London: 01:30 local is 00:30 UTC in March after the change, 01:30 UTC before it.
    before = datetime(2026, 3, 28, 1, 30, tzinfo=UTC)
    after = datetime(2026, 3, 30, 0, 30, tzinfo=UTC)
    assert trading_date(before, "Europe/London", time(3, 0)) == date(2026, 3, 27)
    assert trading_date(after, "Europe/London", time(3, 0)) == date(2026, 3, 29)


def test_a_naive_instant_is_refused() -> None:
    with pytest.raises(ValueError):
        trading_date(datetime(2026, 12, 23, 12, 0), "Asia/Singapore", None)


# ── the operator step ───────────────────────────────────────────────────────────


class NoDatabase:
    """Fails the test if a refused designation reaches the database at all."""

    def execute(self, *_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("a refused designation must not touch the database")


@pytest.mark.parametrize(
    ("issuer", "subject", "name", "minutes", "code"),
    [
        ("https://issuer.test/realms/x", "s", "Admin", 4, "ttl_out_of_range"),
        ("https://issuer.test/realms/x", "s", "Admin", 241, "ttl_out_of_range"),
        ("http://issuer.test/realms/x", "s", "Admin", 30, "invalid_issuer"),
        ("https://", "s", "Admin", 30, "invalid_issuer"),
        ("https://issuer.test/realms/x?a=b", "s", "Admin", 30, "invalid_issuer"),
        ("https://user@issuer.test/realms/x", "s", "Admin", 30, "invalid_issuer"),
        ("https://issuer.test/realms/x", "", "Admin", 30, "invalid_request"),
        ("https://issuer.test/realms/x", "s" * 201, "Admin", 30, "invalid_request"),
        ("https://issuer.test/realms/x", "s", "", 30, "invalid_request"),
    ],
    ids=lambda v: v if isinstance(v, str) and len(v) < 40 else str(len(str(v))),
)
def test_the_designation_refuses_bad_input_before_the_database(
    issuer: str, subject: str, name: str, minutes: int, code: str
) -> None:
    with pytest.raises(operator.OperatorRefusal) as refused:
        operator.designate(
            NoDatabase(),  # type: ignore[arg-type]
            issuer=issuer,
            subject=subject,
            display_name=name,
            minutes=minutes,
        )
    assert refused.value.code == code


def test_the_subject_hint_reveals_neither_issuer_nor_subject() -> None:
    hint = operator.subject_hint("https://issuer.test/realms/x", "subject-first-admin")
    assert len(hint) == 12 and all(c in "0123456789abcdef" for c in hint)
    assert hint != operator.subject_hint("https://issuer.test/realms/x", "subject-other")
    assert "first" not in hint


# ── credential adapters ─────────────────────────────────────────────────────────


def test_no_credential_store_answers_unavailable_without_contacting_anything() -> None:
    adapter = credentials.adapter_for("none", engine=None)  # type: ignore[arg-type]
    assert isinstance(adapter, credentials.NoCredentialStore)
    result = asyncio.run(adapter.check(None, "handle", "test"))  # type: ignore[arg-type]
    assert result == credentials.CheckResult("unavailable")


def test_the_test_adapter_refuses_any_other_store() -> None:
    adapter = credentials.adapter_for("test", engine=None)  # type: ignore[arg-type]
    assert isinstance(adapter, credentials.TestCredentialAdapter)
    result = asyncio.run(adapter.check(None, "handle", "vault"))  # type: ignore[arg-type]
    assert result.outcome == "unavailable"


# ── the stack's onboarding guards ───────────────────────────────────────────────


def _stack() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "datamatic_stack_dm05_units", ROOT / "scripts" / "datamatic_stack.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_an_onboarding_run_needs_the_identity_stack(tmp_path: Path) -> None:
    stack = _stack()
    with pytest.raises(stack.StackError, match="--onboarding applies to --identity"):
        stack.cmd_up(tmp_path, None, False, onboarding=True)


@pytest.mark.parametrize(
    "label", ["$(whoami)", "a;b", "x" * 61, ""], ids=["subst", "semi", "long", "empty"]
)
def test_expire_credential_takes_only_a_synthetic_label(tmp_path: Path, label: str) -> None:
    stack = _stack()
    with pytest.raises(stack.StackError, match="synthetic credential label"):
        stack.main(
            ["expire-credential", "--run", "dm02-20261223t000000-abcd", "--label", label],
            workspace=tmp_path,
            copy_root=ROOT,
        )


# ── the hands-on launcher's interactive issuer ──────────────────────────────────


def _assets() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "dm04_identity_assets_dm05_units", ROOT / "scripts" / "dm04_identity_assets.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _generate(tmp_path: Path, *extra: str) -> tuple[dict[str, Any], dict[str, Any], Path]:
    assets = _assets()
    secrets_dir, seed = tmp_path / "secrets", tmp_path / "seed"
    secrets_dir.mkdir()
    argv = ["--run", "dm02-20261224t000000-abcd", "--secrets", str(secrets_dir)]
    argv += ["--seed", str(seed), "--idp-port", "40001", "--web-origin", "https://localhost:40002"]
    assert assets.main([*argv, *extra]) == 0
    document = json.loads((secrets_dir / "idp_realm.json").read_text("utf-8"))
    users = {u["username"]: u for u in document["users"]}
    return document, users, secrets_dir


def test_the_journey_issuer_is_unchanged_by_the_interactive_mode(tmp_path: Path) -> None:
    document, users, secrets_dir = _generate(tmp_path)
    actions = {a["alias"] for a in document["requiredActions"]}
    assert actions == {"VERIFY_PROFILE"}
    for user in users.values():
        assert user["requiredActions"] == []
        assert {c["type"] for c in user["credentials"]} == {"password", "otp"}
        assert all(c.get("temporary") is False for c in user["credentials"] if "temporary" in c)
    assert not (secrets_dir / "sign_in_sheet.txt").exists()


def test_the_interactive_issuer_makes_each_person_enrol_their_own_authenticator(
    tmp_path: Path,
) -> None:
    document, users, secrets_dir = _generate(tmp_path, "--interactive")
    enabled = {a["alias"] for a in document["requiredActions"] if a["enabled"]}
    assert {"UPDATE_PASSWORD", "CONFIGURE_TOTP"} <= enabled
    for user in users.values():
        # No seed exists anywhere: the QR code is made by the issuer in that person's browser.
        assert [c["type"] for c in user["credentials"]] == ["password"]
        assert user["credentials"][0]["temporary"] is True
        assert set(user["requiredActions"]) == {"UPDATE_PASSWORD", "CONFIGURE_TOTP"}
    people = json.loads((secrets_dir / "idp_users.json").read_text("utf-8"))
    assert all(p["totp_seed"] is None for p in people)
    sheet = (secrets_dir / "sign_in_sheet.txt").read_text("utf-8")
    assert "https://localhost:40002" in sheet and "dm-first-admin" in sheet
    assert all(p["password"] in sheet for p in people)
    # Self-registration and password reset stay off; MFA is still required (level 2).
    assert document["registrationAllowed"] is False
    assert document["resetPasswordAllowed"] is False
    assert "auth-otp-form" in json.dumps(document["authenticationFlows"])


def test_an_interactive_run_needs_the_identity_stack(tmp_path: Path) -> None:
    stack = _stack()
    with pytest.raises(stack.StackError, match="--interactive applies to --identity"):
        stack.cmd_up(tmp_path, None, False, interactive=True)
