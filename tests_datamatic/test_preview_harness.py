"""DM-03 preview harness: synthetic Today, evidence binding, scope denial, scenarios, and
proof that the normal application cannot serve any of it."""

from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from app.datamatic.errors import ErrorBody
from app.datamatic.factory import create_app
from app.datamatic.modules import REGISTRY, ModuleConfigurationError
from app.datamatic.settings import RuntimeSettings
from app.datamatic.today.models import EvidenceResponse, OutletsResponse, TodayResponse
from preview_datamatic.app import create_preview_app
from tests_datamatic import egress_guard

BASE = "/api/v1/preview"
ID = r"^[0-9a-f]{32}$"


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    app = create_preview_app()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://preview.test"
    ) as c:
        c.app = app  # type: ignore[attr-defined]
        yield c


async def today(client: httpx.AsyncClient, outlet: str = "tampines") -> httpx.Response:
    return await client.get(f"{BASE}/today", params={"outlet_id": outlet})


async def evidence(
    client: httpx.AsyncClient, body: dict[str, Any], subject: str, **override: str
) -> httpx.Response:
    params = {
        "outlet_id": body["scope"]["outlet_id"],
        "trading_date": body["scope"]["trading_date"],
        "snapshot_id": body["snapshot"]["snapshot_id"],
        "subject": subject,
        **override,
    }
    return await client.get(f"{BASE}/today/evidence", params=params)


async def scenario(client: httpx.AsyncClient, **body: Any) -> None:
    response = await client.put("/harness/v1/scenario", json=body)
    assert response.status_code == 200, response.text


# ── Today ────────────────────────────────────────────────────────────────────


async def test_outlets_are_the_fixed_synthetic_scope(client: httpx.AsyncClient) -> None:
    response = await client.get(f"{BASE}/outlets")
    body = OutletsResponse.model_validate(response.json())
    assert body.data_label == "sample" and body.sample_set == "dm03-synthetic-v1"
    assert [o.outlet_id for o in body.outlets] == ["tampines", "jurong-east", "woodlands"]
    assert body.default_outlet_id == "tampines"
    assert body.viewer.display_name == "Sample manager"
    assert response.headers["cache-control"] == "no-store"


async def test_tampines_today_carries_scope_freshness_and_exact_figures(
    client: httpx.AsyncClient,
) -> None:
    response = await today(client)
    assert response.status_code == 200
    assert response.headers["x-request-id"]
    raw = response.json()
    body = TodayResponse.model_validate(raw)
    assert body.status == "ready" and body.data_label == "sample"
    assert raw["scope"] == {
        "outlet_id": "tampines",
        "outlet_name": "Tampines",
        "market": "Singapore",
        "timezone": "Asia/Singapore",
        "business_date": "2027-01-19",
        "trading_date": "2027-01-18",
        "currency": "SGD",
    }
    assert raw["snapshot"] == {
        "snapshot_id": "snap-tampines-20270118-r1",
        "revision": 1,
        "published_at": "2027-01-18T23:55:00Z",
    }
    assert raw["freshness"] == {
        "status": "fresh",
        "as_of": "2027-01-19T00:00:00Z",
        "last_synced_at": "2027-01-18T23:54:00Z",
        "stale_after_hours": 24,
    }
    assert (raw["source_coverage"]["current"], raw["source_coverage"]["expected"]) == (3, 3)
    assert raw["outlet_coverage"] == {"reporting": 1, "in_scope": 1}
    perf = raw["performance"]
    assert perf["net_sales"]["value"] == {"amount": "12480.00", "currency": "SGD"}
    assert perf["covers"]["value"] == 312
    assert perf["average_check"]["value"] == {"amount": "40.00", "currency": "SGD"}
    comparison = perf["comparison"]
    assert comparison["mean"] == {"amount": "12000.00", "currency": "SGD"}
    assert comparison["difference"] == {"amount": "480.00", "currency": "SGD"}
    assert comparison["change_percent"] == "4.0"
    assert [
        (d["trading_date"], d["net_sales"]["amount"], d["is_current"]) for d in perf["chart"]
    ] == [
        ("2026-12-21", "11400.00", False),
        ("2026-12-28", "12300.00", False),
        ("2027-01-04", "11700.00", False),
        ("2027-01-11", "12600.00", False),
        ("2027-01-18", "12480.00", True),
    ]
    # Money is never a JSON number.
    assert '"amount": 1' not in json.dumps(raw)


async def test_needs_attention_is_ranked_with_owners_deadlines_and_records(
    client: httpx.AsyncClient,
) -> None:
    raw = (await today(client)).json()
    items = raw["attention"]
    assert [i["item_id"] for i in items] == ["po-1182", "chk-014", "stk-042"]
    po, checklist, stock = items
    assert po["title"] == "Two units still due" and po["summary"] == "8 of 10 accepted"
    assert {f["key"]: f["value"] for f in po["facts"]} == {
        "ordered": 10,
        "accepted": 8,
        "outstanding": 2,
    }
    assert po["deadline"] == {
        "status": "promised",
        "due_at": None,
        "due_date": "2027-01-21",
        "basis": {
            "record_type": "supplier_message",
            "record_id": "MSG-3041",
            "revision": 1,
            "line": 1,
        },
    }
    assert [r["record_id"] for r in po["supporting_records"]] == ["PO-1182", "GR-2207", "MSG-3041"]
    assert po["owner"] == {"key": "buyer", "role": "Buyer", "team": "Procurement"}
    assert checklist["deadline"]["status"] == "overdue"
    assert checklist["deadline"]["due_at"] == "2027-01-18T23:30:00Z"  # 07:30 SGT
    assert stock["summary"] == "14 expected, 12 counted"
    assert {f["key"]: f["value"] for f in stock["facts"]}["variance"] == -2
    assert stock["deadline"] == {
        "status": "due",
        "due_at": "2027-01-19T02:00:00Z",  # 10:00 SGT
        "due_date": None,
        "basis": {
            "record_type": "stock_count",
            "record_id": "STK-042",
            "revision": 1,
            "line": None,
        },
    }
    assert [o["key"] for o in raw["owners"]] == ["buyer", "shift-lead", "stock-lead"]


# ── evidence ─────────────────────────────────────────────────────────────────


async def test_net_sales_evidence_highlights_line_07_of_tp_0118_revision_1(
    client: httpx.AsyncClient,
) -> None:
    body = (await today(client)).json()
    response = await evidence(client, body, "metric:net_sales")
    doc = EvidenceResponse.model_validate(response.json())
    assert doc.snapshot.snapshot_id == body["snapshot"]["snapshot_id"]
    assert doc.scope.model_dump(mode="json") == body["scope"]
    (record,) = doc.records
    assert (record.ref.record_id, record.ref.revision, record.outlet_id) == (
        "TP-0118",
        1,
        "tampines",
    )
    highlighted = [line for line in record.lines if line.highlighted]
    assert [(line.line, line.label) for line in highlighted] == [(7, "Net sales")]
    assert highlighted[0].money is not None and highlighted[0].money.amount == "12480.00"
    assert doc.calculation.kind == "definition"
    assert doc.calculation.inputs[0].source.line == 7


async def test_change_evidence_shows_all_four_dated_inputs_and_the_steps(
    client: httpx.AsyncClient,
) -> None:
    body = (await today(client)).json()
    doc = (await evidence(client, body, "metric:change_vs_prior_mondays")).json()
    calc = doc["calculation"]
    assert calc["kind"] == "formula" and calc["status"] == "available"
    dated = [
        (i["trading_date"], i["money"]["amount"], i["source"]["record_id"]) for i in calc["inputs"]
    ]
    assert dated == [
        ("2027-01-18", "12480.00", "TP-0118"),
        ("2026-12-21", "11400.00", "TP-0094"),
        ("2026-12-28", "12300.00", "TP-0100"),
        ("2027-01-04", "11700.00", "TP-0106"),
        ("2027-01-11", "12600.00", "TP-0112"),
    ]
    steps = {s["key"]: s for s in calc["steps"]}
    assert steps["mean"]["money"]["amount"] == "12000.00"
    assert steps["difference"]["money"]["amount"] == "480.00"
    assert steps["result"]["percent"] == "4.0"
    assert [r["ref"]["record_id"] for r in doc["records"]] == [
        "TP-0118",
        "TP-0094",
        "TP-0100",
        "TP-0106",
        "TP-0112",
    ]


async def test_average_check_evidence_is_net_sales_over_covers(client: httpx.AsyncClient) -> None:
    body = (await today(client)).json()
    calc = (await evidence(client, body, "metric:average_check")).json()["calculation"]
    assert calc["formula"] == "Net sales ÷ covers"
    assert [(i["key"], i["source"]["line"]) for i in calc["inputs"]] == [
        ("net-sales", 7),
        ("covers", 9),
    ]
    assert calc["steps"][0]["money"] == {"amount": "40.00", "currency": "SGD"}


async def test_po_1182_quantities_come_from_order_and_receipt_and_the_date_from_the_message(
    client: httpx.AsyncClient,
) -> None:
    body = (await today(client)).json()
    doc = (await evidence(client, body, "exception:po-1182")).json()
    inputs = {
        i["key"]: (i["count"], i["source"]["record_id"]) for i in doc["calculation"]["inputs"]
    }
    assert inputs == {"ordered": (10, "PO-1182"), "accepted": (8, "GR-2207")}
    assert doc["calculation"]["steps"][0]["count"] == 2
    records = {r["ref"]["record_id"]: r for r in doc["records"]}
    assert list(records) == ["PO-1182", "GR-2207", "MSG-3041"]
    message = [line for line in records["MSG-3041"]["lines"] if line["highlighted"]]
    assert "Thursday 21 January" in message[0]["text"]
    assert doc["gaps"] == []


async def test_without_the_message_only_the_promise_date_disappears(
    client: httpx.AsyncClient,
) -> None:
    await scenario(client, outlet_id="tampines", scenario="no_message")
    body = (await today(client)).json()
    assert body["snapshot"]["snapshot_id"] == "snap-tampines-20270118-nomsg-r1"  # new snapshot
    po = body["attention"][0]
    assert po["deadline"] == {"status": "unknown", "due_at": None, "due_date": None, "basis": None}
    assert {f["key"]: f["value"] for f in po["facts"]}["outstanding"] == 2
    assert [r["record_id"] for r in po["supporting_records"]] == ["PO-1182", "GR-2207"]
    assert {"code": "promise_date_unsupported", "subject": "exception:po-1182"} in body["gaps"]
    doc = (await evidence(client, body, "exception:po-1182")).json()
    assert [r["ref"]["record_id"] for r in doc["records"]] == ["PO-1182", "GR-2207"]
    assert "MSG-3041" not in json.dumps(doc)


async def test_evidence_is_bound_to_outlet_date_snapshot_and_subject(
    client: httpx.AsyncClient,
) -> None:
    tampines = (await today(client)).json()
    jurong = (await today(client, "jurong-east")).json()
    swapped = await evidence(client, tampines, "metric:net_sales", outlet_id="jurong-east")
    wrong_date = await evidence(client, tampines, "metric:net_sales", trading_date="2027-01-11")
    unknown = await evidence(client, tampines, "metric:net_sales", snapshot_id="snap-unknown-r1")
    for response in (swapped, wrong_date, unknown):
        assert response.status_code == 409
        body = ErrorBody.model_validate(response.json())
        assert body.code == "snapshot_mismatch"
        assert "12480" not in response.text and "9860" not in response.text
    assert swapped.json()["message"] == unknown.json()["message"]  # no existence oracle
    missing = await evidence(client, jurong, "exception:po-1182")
    assert missing.status_code == 404
    bad = await evidence(client, tampines, "metric:<script>")
    assert bad.status_code == 422 and bad.json()["code"] == "invalid_request"


async def test_a_changed_snapshot_gets_a_new_id_and_old_evidence_stays_old(
    client: httpx.AsyncClient,
) -> None:
    first = (await today(client)).json()
    await scenario(client, outlet_id="tampines", scenario="revised")
    second = (await today(client)).json()
    assert second["snapshot"]["snapshot_id"] == "snap-tampines-20270118-r2"
    assert second["performance"]["net_sales"]["value"]["amount"] == "12520.00"
    old = (await evidence(client, first, "metric:net_sales")).json()
    new = (await evidence(client, second, "metric:net_sales")).json()
    old_line = next(line for line in old["records"][0]["lines"] if line["highlighted"])
    new_line = next(line for line in new["records"][0]["lines"] if line["highlighted"])
    assert (old["snapshot"]["revision"], old["records"][0]["ref"]["revision"]) == (1, 1)
    assert old_line["money"]["amount"] == "12480.00"
    assert (new["snapshot"]["revision"], new["records"][0]["ref"]["revision"]) == (2, 2)
    assert new_line["money"]["amount"] == "12520.00"


# ── scope and states ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("outlet", ["woodlands", "atlantis", "tampines-x"])
async def test_outlets_outside_the_scope_get_one_minimal_denial(
    client: httpx.AsyncClient, outlet: str
) -> None:
    response = await today(client, outlet)
    assert response.status_code == 403
    body = response.json()
    assert set(body) == {"status", "code", "message", "request_id"}
    assert body["code"] == "scope_not_available"
    assert body["message"] == "This outlet isn't available to you."
    assert outlet not in response.text
    params = {
        "outlet_id": outlet,
        "trading_date": "2027-01-18",
        "snapshot_id": "snap-tampines-20270118-r1",
        "subject": "metric:net_sales",
    }
    denied = await client.get(f"{BASE}/today/evidence", params=params)
    assert denied.status_code == 403 and "12480" not in denied.text


async def test_stale_figures_are_suppressed_with_the_last_sync(client: httpx.AsyncClient) -> None:
    await scenario(client, outlet_id="tampines", scenario="stale")
    body = TodayResponse.model_validate((await today(client)).json())
    assert body.status == "stale" and body.snapshot is None and body.performance is None
    assert body.attention == [] and body.freshness.status == "stale"
    assert body.freshness.last_synced_at is not None
    assert body.freshness.last_synced_at.isoformat() == "2027-01-17T23:54:00+00:00"
    pos = next(s for s in body.source_coverage.sources if s.source_id == "pos")
    assert pos.status == "stale"


async def test_partial_outlet_withholds_the_comparison_and_shows_coverage(
    client: httpx.AsyncClient,
) -> None:
    raw = (await today(client, "jurong-east")).json()
    assert raw["status"] == "partial"
    comparison = raw["performance"]["comparison"]
    assert comparison["status"] == "unavailable"
    assert comparison["reason"] == "comparison_incomplete"
    assert (comparison["days_available"], comparison["days_expected"]) == (3, 4)
    assert comparison["change_percent"] is None and comparison["mean"] is None
    missing = [d for d in raw["performance"]["chart"] if d["status"] == "missing"]
    assert missing == [
        {"trading_date": "2027-01-04", "status": "missing", "net_sales": None, "is_current": False}
    ]
    assert raw["performance"]["average_check"]["value"]["amount"] == "36.79"
    assert (raw["source_coverage"]["current"], raw["source_coverage"]["expected"]) == (2, 3)
    assert raw["attention"][0]["deadline"]["status"] == "unknown"


async def test_zero_covers_and_closed_days(client: httpx.AsyncClient) -> None:
    await scenario(client, outlet_id="tampines", scenario="zero_covers")
    raw = (await today(client)).json()
    assert raw["status"] == "partial"
    assert raw["performance"]["average_check"] == {
        "subject": "metric:average_check",
        "status": "unavailable",
        "value": None,
        "reason": "zero_covers",
    }
    await scenario(client, outlet_id="tampines", scenario="empty")
    empty = (await today(client)).json()
    assert empty["status"] == "empty" and empty["performance"] is None
    assert {"code": "no_trading_recorded", "subject": None} in empty["gaps"]


async def test_faults_delay_and_reset(client: httpx.AsyncClient) -> None:
    await scenario(client, outlet_id="tampines", fault="malformed")
    malformed = await today(client)
    assert malformed.status_code == 200
    with pytest.raises(ValueError):
        TodayResponse.model_validate(malformed.json())
    await scenario(client, outlet_id="tampines", fault="unavailable")
    unavailable = await today(client)
    assert unavailable.status_code == 503 and unavailable.json()["code"] == "unavailable"
    await scenario(client, outlet_id="tampines", delay_ms=300)
    started = time.perf_counter()
    assert (await today(client)).status_code == 200
    # The event loop's timer can fire a few milliseconds early against perf_counter on
    # Windows (clock granularity), so the delay is asserted with that tolerance.
    assert time.perf_counter() - started >= 0.28
    assert (await client.post("/harness/v1/reset")).status_code == 200
    counts = (await client.get("/harness/v1/requests")).json()
    assert counts == {}


async def test_the_harness_makes_no_outbound_connection(client: httpx.AsyncClient) -> None:
    before = egress_guard.summary()["attempts"]
    await client.get(f"{BASE}/outlets")
    body = (await today(client)).json()
    await evidence(client, body, "metric:net_sales")
    assert egress_guard.summary()["attempts"] == before


# ── the normal application cannot serve the preview ──────────────────────────


async def test_the_normal_app_fails_closed_for_every_preview_and_harness_path() -> None:
    app: FastAPI = create_app(RuntimeSettings(_env_file=None))  # type: ignore[call-arg]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://normal.test"
    ) as c:
        for path in (
            f"{BASE}/outlets",
            f"{BASE}/today?outlet_id=tampines",
            f"{BASE}/today/evidence?outlet_id=tampines",
            "/harness/v1/requests",
        ):
            response = await c.get(path, headers={"x-datamatic-preview": "1"})
            assert response.status_code == 404, path
            assert response.json()["code"] == "not_found"
        put = await c.put("/harness/v1/scenario", json={"outlet_id": "tampines"})
        assert put.status_code == 404
    assert "preview" not in REGISTRY
    with pytest.raises(ModuleConfigurationError):
        create_app(RuntimeSettings(_env_file=None, modules="preview"))  # type: ignore[call-arg]


def test_the_harness_controls_are_not_in_the_preview_contract() -> None:
    document = create_preview_app().openapi()
    assert not any(path.startswith("/harness") for path in document["paths"])
    assert sorted(document["paths"]) == [
        "/api/v1/admin/health",
        "/api/v1/preview/outlets",
        "/api/v1/preview/today",
        "/api/v1/preview/today/evidence",
        "/health/live",
    ]
