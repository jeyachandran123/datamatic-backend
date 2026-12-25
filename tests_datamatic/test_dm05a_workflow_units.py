"""DM-05A, no database and no engine: envelopes, service, gateway, worker, exports and graph.

New cases. The peers here are stand-ins, so nothing in this file proves the integration; that
is ``scripts/smoke/workflow-journey.mjs``, with the real n8n, API and PostgreSQL.
"""

from __future__ import annotations

import base64
import copy
import hmac
import importlib.util
import json
import re
import shutil
import sys
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from joserfc import jwt

from app.datamatic.migrations.versions import v0007_workflow as v7
from app.datamatic.settings import SettingsError
from app.datamatic.workflow import envelope as env
from app.datamatic.workflow import reasons
from app.datamatic.workflow.gateway import create_gateway
from app.datamatic.workflow.provider import SimulatedProvider
from app.datamatic.workflow.routes import runtime
from app.datamatic.workflow.service import create_service
from app.datamatic.workflow.settings import INTAKE_HOOK, RECEIPTS_HOOK, WorkflowSettings
from app.datamatic.workflow.store import Unavailable
from app.datamatic.workflow.telemetry import LedgerCollector, WorkflowMetrics
from app.datamatic.workflow.worker import Worker

ROOT = Path(__file__).resolve().parent.parent
MARKER = "MARKER-free-text"
KEYS = {i: env.new_key(i) for i in (env.PROVIDER, env.INTAKE, env.RECEIPTS, env.DISPATCH)}
NOW = 1_790_000_000.0


def script(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(f"{name}_dm05a", ROOT / "scripts" / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


flow = script("datamatic_workflow")


def event(**changes: Any) -> env.EventBody:
    base: dict[str, Any] = {
        "kind": "supplier_update",
        "external_id": "evt-1",
        "revision": 1,
        "order_ref": "PO-1182",
        "sender_ref": "supplier-contact-01",
        "fields": {"status": "delayed"},
        "occurred_at": datetime(2026, 12, 24, 9, tzinfo=UTC),
    }
    return env.EventBody.model_validate({**base, **changes})


def sealed(
    purpose: str = "event.intake", body: Any = None, clock: float = NOW, **changes: Any
) -> str:
    issuer = env.PURPOSES[purpose].issuer
    signer = env.Signer(issuer, KEYS[issuer], clock=lambda: clock)
    return signer.sign(
        purpose, body or event(), **{"provider": "whatsapp", "account": "wa-1", **changes}
    )


def verifier(audience: str = env.SERVICE, clock: float = NOW) -> env.Verifier:
    known = [i for i in KEYS if (i == env.PROVIDER) == (audience == env.GATEWAY)]
    return env.Verifier(audience, {i: KEYS[i] for i in known}, clock=lambda: clock)


def forged(key: Any = None, header: dict[str, Any] | None = None, **claims: Any) -> str:
    good = {
        "v": 1,
        "iss": env.INTAKE,
        "aud": env.SERVICE,
        "purpose": "event.intake",
        "iat": int(NOW),
        "exp": int(NOW) + 60,
        "jti": str(uuid.uuid4()),
        "provider": "whatsapp",
        "account": "wa-1",
        "connection_revision": 1,
        "body": event().model_dump(mode="json"),
    }
    head = {"alg": "ES256", "typ": env.TYPE, "kid": env.INTAKE, **(header or {})}
    merged = {k: v for k, v in {**good, **claims}.items() if v != "ABSENT"}
    return jwt.encode(head, merged, key or KEYS[env.INTAKE], algorithms=["ES256"])


def refusal(token: str, *purposes: str, by: env.Verifier | None = None) -> str:
    try:
        (by or verifier()).open(token, *(purposes or ("event.intake",)))
    except env.EnvelopeRefused as exc:
        return exc.code
    return "opened"


# ── envelopes ────────────────────────────────────────────────────────────────────────


def test_an_envelope_opens_only_for_its_recipient_purpose_and_time() -> None:
    opened = verifier().open(sealed(connection_revision=4), "event.intake")
    assert (opened.account, opened.connection_revision) == ("wa-1", 4)
    assert env.body_of(opened, env.EventBody).order_ref == "PO-1182"
    unsigned = ".".join(
        base64.urlsafe_b64encode(json.dumps(part).encode()).rstrip(b"=").decode()
        for part in ({"alg": "none", "typ": env.TYPE, "kid": env.INTAKE}, {"v": 1})
    )
    good = sealed()
    head, claims, signature = good.split(".")
    # The classic confusion: the public key used as an HMAC secret, forged without the library.
    hs256 = {"alg": "HS256", "typ": env.TYPE, "kid": env.INTAKE}
    first = base64.urlsafe_b64encode(json.dumps(hs256).encode()).rstrip(b"=").decode()
    mac = hmac.new(KEYS[env.INTAKE].as_pem(private=False), f"{first}.{claims}".encode(), "sha256")
    confused = f"{first}.{claims}." + base64.urlsafe_b64encode(mac.digest()).rstrip(b"=").decode()
    other_body = claims[:-6] + ("AAAAAA" if claims[-6:] != "AAAAAA" else "BBBBBB")
    found = {
        "opened": refusal(good),
        "wrong audience": refusal(forged(aud=env.GATEWAY)),
        "for the gateway": refusal(good, by=verifier(env.GATEWAY)),
        "wrong purpose": refusal(good, "receipt.record"),
        "purpose of another issuer": refusal(forged(purpose="job.dispatch"), "job.dispatch"),
        "another issuer's name": refusal(forged(iss=env.DISPATCH)),
        "signed with another key": refusal(forged(key=KEYS[env.RECEIPTS])),
        "signature replaced": refusal(f"{head}.{claims}.{signature[::-1]}"),
        "claims replaced": refusal(f"{head}.{other_body}.{signature}"),
        "no signature": refusal(unsigned + "."),
        "public key as a shared secret": refusal(confused),
        "expired": refusal(sealed(clock=NOW - 600)),
        "from the future": refusal(sealed(clock=NOW + 60)),
        "valid for a day": refusal(forged(exp=int(NOW) + 86400)),
        "never expires": refusal(forged(exp="ABSENT")),
        "no delivery": refusal(forged(jti="ABSENT")),
        "delivery not an ID": refusal(forged(jti="1")),
        "extra claim": refusal(forged(admin=True)),
        "extra field": refusal(forged(body={**event().model_dump(mode="json"), "text": MARKER})),
        "revision as text": refusal(forged(connection_revision="1")),
        "another provider": refusal(forged(provider="telegram")),
        "account with a path": refusal(forged(account="../wa-1")),
        "version 2": refusal(forged(v=2)),
        "another type": refusal(forged(header={"typ": "JWT"})),
        "critical extension": refusal(forged(header={"crit": ["b64"], "b64": True})),
        "unknown key name": refusal(forged(header={"kid": "dm.nobody.known"})),
        "garbage": refusal("not-an-envelope"),
        "not ASCII": refusal("é.é.é"),
        "too long": refusal("A" * (env.MAX_ENVELOPE_BYTES + 1)),
    }
    assert found == {
        "opened": "opened",
        "wrong audience": "wrong_audience",
        "for the gateway": "unknown_issuer",
        "wrong purpose": "wrong_purpose",
        "purpose of another issuer": "unknown_issuer",
        "another issuer's name": "unknown_issuer",
        "signed with another key": "invalid_signature",
        "signature replaced": "invalid_signature",
        "claims replaced": "invalid_signature",
        "no signature": "unsupported",
        "public key as a shared secret": "unsupported",
        "expired": "expired",
        "from the future": "not_yet_valid",
        "valid for a day": "malformed",
        "never expires": "malformed",
        "no delivery": "malformed",
        "delivery not an ID": "malformed",
        "extra claim": "malformed",
        "extra field": "malformed",
        "revision as text": "malformed",
        "another provider": "malformed",
        "account with a path": "malformed",
        "version 2": "unsupported",
        "another type": "unsupported",
        "critical extension": "unsupported",
        "unknown key name": "unknown_issuer",
        "garbage": "malformed",
        "not ASCII": "malformed",
        "too long": "oversized",
    }


def test_free_text_has_no_place_in_what_the_engine_carries() -> None:
    engine_sees = ("event.intake", "receipt.record", "job.dispatch", "engine.probe")
    for purpose in engine_sees:
        assert env.PURPOSES[purpose].max_bytes == env.MAX_ENVELOPE_BYTES
        assert "text" not in env.PURPOSES[purpose].body.model_fields
    with pytest.raises(ValueError, match="may not sign"):
        env.Signer(env.INTAKE, KEYS[env.INTAKE]).sign(
            "job.dispatch",
            env.DispatchBody(job_id=uuid.uuid4(), attempt=1, payload_sha256="0" * 64),
            provider="whatsapp",
            account="wa-1",
        )


@pytest.mark.parametrize(
    "changes",
    [
        {"service_url": "http://example.com:8090"},
        {"engine_url": "https://n8n:5678"},
        {"provider_url": "http://user:pass@provider-sim:8092"},
        {"gateway_url": "http://workflow-gateway:8091/other"},
        {"env": "production"},
        {"effect_timeout_seconds": 20.0},
    ],
)
def test_no_setting_can_point_a_process_elsewhere(changes: dict[str, Any]) -> None:
    with pytest.raises((SettingsError, ValueError)):
        WorkflowSettings(**changes)


# ── the service ──────────────────────────────────────────────────────────────────────


class FakeStore:
    """Answers as the database would; records what it was asked."""

    def __init__(self, **answers: Any) -> None:
        self.answers = answers
        self.calls: list[str] = []
        self.engine = SimpleNamespace(dispose=self._dispose)

    async def _dispose(self) -> None:
        return None

    def __getattr__(self, name: str) -> Any:
        async def call(*_: Any, **__: Any) -> Any:
            self.calls.append(name)
            answer = self.answers.get(name)
            if isinstance(answer, Exception):
                raise answer
            return answer

        return call


class FakeProvider:
    def __init__(self, outcome: str = "accepted", code: str | None = None) -> None:
        self.sent: list[str] = []
        self.answer = SimpleNamespace(outcome=outcome, code=code)

    async def send(self, _account: str, key: str, *_: Any) -> Any:
        self.sent.append(key)
        return self.answer

    async def look_up(self, *_: Any) -> str:
        return "accepted"


def service(store: FakeStore, provider: Any = None) -> httpx.AsyncClient:
    app = create_service(
        WorkflowSettings(),
        store=store,  # type: ignore[arg-type]
        verifier=verifier(clock=time.time()),
        provider=provider or FakeProvider(),
        metrics=WorkflowMetrics(process=False),
    )
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://workflow-service:8090"
    )


def carrier(purpose: str, body: Any, token: str | None = None) -> dict[str, Any]:
    return {
        "v": 1,
        "purpose": purpose,
        "envelope": token or sealed(purpose, body, clock=time.time()),
    }


DISPATCH = env.DispatchBody(job_id=uuid.uuid4(), attempt=1, payload_sha256="0" * 64)
ALLOWED = SimpleNamespace(
    allowed=True, code=None, operation_key="op_" + "a" * 40, recipient_ref="r", payload={}
)


async def test_a_database_outage_is_never_reported_as_success() -> None:
    receipt = env.ReceiptBody(
        receipt_id="r-1",
        operation_key="op_" + "a" * 40,
        attempt=1,
        kind="delivered",
        occurred_at=datetime.now(UTC),
    )
    provider = FakeProvider()
    async with service(
        FakeStore(intake=Unavailable(), effect_begin=Unavailable(), receipt=Unavailable()),
        provider,
    ) as c:
        found = [
            (r.status_code, r.json()["code"])
            for r in (
                await c.post("/internal/v1/events", json=carrier("event.intake", event())),
                await c.post("/internal/v1/effects", json=carrier("job.dispatch", DISPATCH)),
                await c.post("/internal/v1/receipts", json=carrier("receipt.record", receipt)),
                await c.get("/health/ready"),
            )
        ]
    assert found == [(503, "unavailable")] * 3 + [(503, "database_not_ready")]
    assert provider.sent == []


async def test_nothing_is_sent_unless_the_database_said_so_and_doubt_stays_doubt() -> None:
    refused_gate = SimpleNamespace(allowed=False, code="approval_expired")
    provider = FakeProvider()
    async with service(FakeStore(effect_begin=refused_gate), provider) as c:
        no = await c.post("/internal/v1/effects", json=carrier("job.dispatch", DISPATCH))
    assert (no.status_code, no.json()["code"], provider.sent) == (409, "approval_expired", [])
    # Sent, but the result could not be recorded: an error, never "done".
    async with service(FakeStore(effect_begin=ALLOWED, effect_finish=Unavailable()), provider) as c:
        lost = await c.post("/internal/v1/effects", json=carrier("job.dispatch", DISPATCH))
    assert (lost.status_code, lost.json()["code"]) == (503, "outcome_not_recorded")
    assert len(provider.sent) == 1


async def test_a_refused_envelope_never_reaches_the_database() -> None:
    store = FakeStore()
    late = sealed(clock=time.time() - 600)
    async with service(store) as c:
        answers = {
            "expired": await c.post(
                "/internal/v1/events", json=carrier("event.intake", None, late)
            ),
            "purpose swapped": await c.post(
                "/internal/v1/effects",
                json=carrier("engine.probe", None, sealed(clock=time.time())),
            ),
            "extra field": await c.post(
                "/internal/v1/events", json={**carrier("event.intake", event()), "text": MARKER}
            ),
            "oversized": await c.post(
                "/internal/v1/events",
                json={"v": 1, "purpose": "event.intake", "envelope": "A" * 9000},
            ),
            "far too large": await c.post("/internal/v1/events", content=b"A" * 60000),
        }
        documentation = [(await c.get(p)).status_code for p in ("/docs", "/openapi.json", "/")]
    assert {k: r.status_code for k, r in answers.items()} == {
        "expired": 401,
        "purpose swapped": 403,
        "extra field": 422,
        "oversized": 413,
        "far too large": 413,
    }
    assert store.calls == [] and documentation == [404, 404, 404]
    assert all(MARKER not in r.text for r in answers.values())


# ── the gateway ──────────────────────────────────────────────────────────────────────


def gateway(peer: Any) -> tuple[httpx.AsyncClient, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    async def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return peer(request)  # type: ignore[no-any-return]

    app = create_gateway(
        WorkflowSettings(),
        verifier=verifier(env.GATEWAY, clock=time.time()),
        signers={i: env.Signer(i, KEYS[i]) for i in (env.INTAKE, env.RECEIPTS)},
        hook_tokens={INTAKE_HOOK: "intake-token", RECEIPTS_HOOK: "receipts-token"},
        http=httpx.AsyncClient(transport=httpx.MockTransport(handle)),
        metrics=WorkflowMetrics(process=False),
    )
    return (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://workflow-gateway:8091"
        ),
        seen,
    )


def update() -> dict[str, str]:
    body = env.ProviderUpdate(
        kind="supplier_update",
        external_id="evt-1",
        revision=1,
        order_ref="PO-1182",
        sender_ref="supplier-contact-01",
        fields=env.SupplierFields(status="delayed"),
        text=MARKER,
        occurred_at=datetime.now(UTC),
    )
    return {"envelope": sealed("provider.update", body, clock=time.time())}


def peers(engine: Any) -> Any:
    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/internal/v1/accounts/resolve":
            return httpx.Response(200, json={"code": "resolved", "connection_revision": 3})
        if request.url.path == "/internal/v1/content":
            return httpx.Response(201, json={"code": "staged", "content_ref": "cr_" + "a" * 40})
        return engine(request)  # type: ignore[no-any-return]

    return answer


async def test_free_text_goes_to_the_service_only_and_the_engine_gets_a_reference() -> None:
    client, seen = gateway(peers(lambda _: httpx.Response(202, json={"code": "accepted"})))
    async with client as c:
        answer = await c.post("/provider/v1/updates", json=update())
    assert (answer.status_code, answer.json()["code"]) == (202, "accepted")
    assert [r.url.host for r in seen] == ["workflow-service", "workflow-service", "n8n"]
    carried = json.loads(seen[-1].content)
    opened = verifier(clock=time.time()).open(carried["envelope"], "event.intake")
    body = env.body_of(opened, env.EventBody)
    assert body.content_ref == "cr_" + "a" * 40 and opened.connection_revision == 3
    claims = base64.urlsafe_b64decode(carried["envelope"].split(".")[1] + "==")
    assert MARKER.encode() not in seen[-1].content + claims
    assert seen[-1].headers["X-Datamatic-Hook"] == "intake-token"
    assert "X-Datamatic-Hook" not in seen[0].headers


def _raise(_: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("down")


@pytest.mark.parametrize(
    "engine",
    [
        _raise,
        lambda _: httpx.Response(404, json={"code": 404, "message": "not registered"}),
        lambda _: httpx.Response(503, json={"code": "service_unavailable"}),
        lambda _: httpx.Response(200, text="<html>"),
        lambda _: httpx.Response(200, json={"code": "thank_you"}),
        lambda _: httpx.Response(409, json={"code": "connection_changed"}),
    ],
    ids=["unreachable", "inactive", "service down", "not JSON", "unknown answer", "refused"],
)
async def test_the_provider_is_thanked_only_for_what_was_stored(engine: Any) -> None:
    client, _ = gateway(peers(engine))
    async with client as c:
        answer = await c.post("/provider/v1/updates", json=update())
    assert (answer.status_code, answer.json()["code"]) == (503, "try_again")


# ── the sending side ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        (httpx.Response(202, json={"operation_key": "op_1"}), ("accepted", None)),
        (httpx.Response(202, json={"operation_key": "op_2"}), ("unknown", "unclear_answer")),
        (httpx.Response(503, json={"accepted": False}), ("transient", "provider_busy")),
        (httpx.Response(503, json={}), ("unknown", "unclear_answer")),
        (httpx.Response(422, json={"accepted": False}), ("rejected", "provider_rejected")),
        (httpx.Response(422, json={}), ("unknown", "unclear_answer")),
        (httpx.Response(302, headers={"location": "http://x"}), ("unknown", "unclear_answer")),
        (httpx.ReadTimeout("slow"), ("unknown", "no_answer")),
        (httpx.RemoteProtocolError("cut"), ("unknown", "no_answer")),
        (httpx.ConnectError("down"), ("transient", "provider_unreachable")),
    ],
)
async def test_only_a_clear_answer_counts_as_one(answer: Any, expected: tuple[str, Any]) -> None:
    def handle(_: httpx.Request) -> httpx.Response:
        if isinstance(answer, Exception):
            raise answer
        return answer  # type: ignore[no-any-return]

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        found = await SimulatedProvider(http, "http://provider-sim:8092", "t").send(
            "wa-1", "op_1", 1, "r", {}
        )
    assert (found.outcome, found.code) == expected


# ── the worker ───────────────────────────────────────────────────────────────────────


class Engine:
    """n8n, the service and the gateway as the worker meets them."""

    def __init__(self) -> None:
        self.down: set[str] = set()
        self.not_ready: set[str] = set()
        self.dispatch: Any = lambda _: httpx.Response(200, json={"status": "ok", "code": "x"})

    def __call__(self, request: httpx.Request) -> httpx.Response:
        host, path = request.url.host, request.url.path
        if host in self.down or path in self.down:
            raise httpx.ConnectError("down")
        if request.method == "GET":
            return httpx.Response(503 if path in self.not_ready else 200, json={})
        body = json.loads(request.content)
        if body["purpose"] == "engine.probe":
            opened = verifier(clock=time.time()).open(body["envelope"], "engine.probe")
            nonce = env.body_of(opened, env.ProbeBody).nonce
            return httpx.Response(200, json={"status": "ok", "nonce": nonce})
        return self.dispatch(request)  # type: ignore[no-any-return]


def worker(engine: Engine, store: FakeStore) -> Worker:
    settings = WorkflowSettings(tick_seconds=0.1, worker_id="w1")
    clock = iter(range(0, 10_000, 100))
    return Worker(
        settings,
        store,  # type: ignore[arg-type]
        env.Signer(env.DISPATCH, KEYS[env.DISPATCH]),
        "token",
        httpx.AsyncClient(transport=httpx.MockTransport(engine)),
        WorkflowMetrics(ledger=True, process=False),
        clock=lambda: float(next(clock)),
    )


def job() -> Any:
    return SimpleNamespace(
        job_id=uuid.uuid4(),
        attempt=1,
        delivery_id=uuid.uuid4(),
        provider="whatsapp",
        account_key="wa-1",
        connection_revision=1,
        payload_sha256="0" * 64,
        lease_until=datetime.fromtimestamp(time.time() + 30, UTC),
    )


@pytest.mark.parametrize(
    "down", ["n8n", "workflow-service", "/webhook/datamatic-dispatch-v1", "/healthz/readiness"]
)
async def test_nothing_is_claimed_while_the_way_out_is_closed(down: str) -> None:
    engine, store = Engine(), FakeStore(recover=(0, 0), claim=[], reconcile_due=[], stats=[])
    engine.down.add(down)
    w = worker(engine, store)
    await w.turn()
    closed = store.calls.count("claim")
    engine.down.clear()
    await w.turn()
    assert (closed, store.calls.count("claim"), w.can_dispatch) == (0, 1, True)
    # The gateway only receives: work already queued goes out without it.
    engine.down.add("workflow-gateway")
    await w.turn()
    assert store.calls.count("claim") == 2


async def test_a_part_that_says_it_is_not_ready_is_explained_as_a_part() -> None:
    """The engine answers, its database is gone: never the words for an unfinished connection."""
    engine, store = Engine(), FakeStore(recover=(0, 0), claim=[], reconcile_due=[], stats=[])
    engine.not_ready.add("/healthz/readiness")
    said: dict[str, tuple[bool, str | None]] = {}

    async def component(_worker: str, key: str, up: bool, code: str | None) -> None:
        said[key] = (up, code)

    store.component = component  # type: ignore[attr-defined]
    await worker(engine, store).turn()
    assert said["engine"] == (True, None)
    assert said["engine_database"] == (False, "part_not_ready")
    words = " ".join(reasons.explain("part_not_ready")).lower()
    assert "not ready" in words and "connection" not in words


@pytest.mark.parametrize(
    ("answer", "released"),
    [
        (httpx.Response(200, json={"status": "ok", "code": "accepted"}), None),
        (httpx.Response(409, json={"status": "refused", "code": "approval_expired"}), None),
        (httpx.Response(503, json={"status": "error", "code": "unavailable"}), "engine_failed"),
        (httpx.Response(404, json={"code": 404}), "engine_failed"),
        (httpx.ConnectError("down"), "engine_unavailable"),
        (httpx.ReadTimeout("slow"), "engine_no_answer"),
    ],
)
async def test_a_job_goes_back_only_when_nobody_answered_for_it(
    answer: Any, released: str | None
) -> None:
    given: list[Any] = []
    store = FakeStore()

    async def release(*args: Any) -> str:
        given.append(args[-1])
        return "queued"

    store.release = release  # type: ignore[attr-defined]
    engine = Engine()

    def dispatch(_: httpx.Request) -> httpx.Response:
        if isinstance(answer, Exception):
            raise answer
        return answer  # type: ignore[no-any-return]

    engine.dispatch = dispatch
    await worker(engine, store).dispatch(job())
    assert given == ([released] if released else [])


async def test_a_database_outage_does_not_stop_the_worker_or_count_as_work() -> None:
    import asyncio

    stop = asyncio.Event()
    store = FakeStore(recover=Unavailable(), component=None, stats=[])
    task = asyncio.create_task(worker(Engine(), store).run(stop))
    await asyncio.sleep(0.05)
    assert not task.done()
    stop.set()
    await asyncio.wait_for(task, 5)
    assert "claim" not in store.calls


# ── what is recorded ─────────────────────────────────────────────────────────────────


def test_metric_labels_come_from_fixed_sets_and_silence_is_not_zero() -> None:
    from prometheus_client import generate_latest

    metrics = WorkflowMetrics(ledger=True, process=False)
    before = generate_latest(metrics.registry).decode()
    metrics.step(MARKER, MARKER, 0.1)
    metrics.refused(MARKER)
    assert metrics.ledger is not None
    metrics.ledger.record([("jobs", "queued", 0.0), ("reviews_open", "", 2.0)])
    after = generate_latest(metrics.registry).decode()
    assert "datamatic_workflow_jobs" not in before and MARKER not in after
    assert 'datamatic_workflow_jobs{state="queued"} 0.0' in after
    assert "datamatic_workflow_oldest_waiting_seconds" not in after
    clock = iter([100.0, 160.0])
    ledger = LedgerCollector(clock=lambda: next(clock))
    ledger.record([])
    ages = [m for m in ledger.collect() if m.name.endswith("ledger_age_seconds")]
    assert ages[0].samples[0].value == 60.0


def test_every_reason_the_database_can_give_is_explained() -> None:
    source = (ROOT / "app/datamatic/migrations/versions/v0007_workflow.py").read_text(
        encoding="utf-8"
    )
    given = set(re.findall(r"(?:RETURN|verdict :=|reason :=|code :=) '([a-z_]+)'", source))
    given |= set(v7.FINAL_REFUSALS)
    states = {"queued", "leased", "sending", "unknown", "accepted", "delivered", "failed"}
    words = states | {"usable_local", "rejected", "blocked", "cancelled", "dead", "stale"}
    missing = sorted(c for c in given - words if reasons.explain(c)[0] == reasons.explain("?")[0])
    assert missing == []


# ── the exports ──────────────────────────────────────────────────────────────────────


@pytest.fixture
def exports(tmp_path: Path) -> Path:
    shutil.copytree(flow.exports_dir(ROOT), flow.exports_dir(tmp_path))
    return tmp_path


def problems(root: Path) -> str:
    try:
        flow.load_exports(root)
    except SystemExit as exc:
        return str(exc)
    return ""


def test_the_exports_match_their_manifest_and_hold_nothing_private() -> None:
    found = flow.load_exports(ROOT)
    assert set(found) == {"intake", "dispatch", "receipts"}
    assert all(w["active"] is False for w in found.values())
    text = json.dumps(found)
    for word in ("pinData", "staticData", "instanceId", "versionId", "shared", '"data"'):
        assert word not in text


@pytest.mark.parametrize(
    ("change", "says"),
    [
        (lambda w: w.update(active=True), "must be exported inactive"),
        (lambda w: w.update(pinData={"Receive": [{"json": {}}]}), "field pinData is not allowed"),
        (lambda w: w["settings"].update(saveDataErrorExecution="all"), "settings differ"),
        (lambda w: w["nodes"][2]["parameters"].update(url="http://postgres:5432"), "destination"),
        (lambda w: w["nodes"][2]["parameters"].update(url="={{ $json.url }}"), "destination"),
        (lambda w: w["nodes"][2].update(retryOnFail=True), "retries belong to the worker"),
        (lambda w: w["nodes"][0]["parameters"].update(authentication="none"), "unauthenticated"),
        (lambda w: w["nodes"][0]["credentials"]["httpHeaderAuth"].update(data={}), "credential"),
        (
            lambda w: w["nodes"].append(
                {"name": "x", "type": "n8n-nodes-base.executeCommand", "typeVersion": 1}
            ),
            "not approved",
        ),
        (lambda w: w["nodes"][1]["parameters"].update(note="={{ $env.HOME }}"), "contains $env"),
    ],
)
def test_an_export_that_was_changed_is_not_imported(exports: Path, change: Any, says: str) -> None:
    path = flow.exports_dir(exports) / "datamatic-dispatch.v1.json"
    workflow = json.loads(path.read_text(encoding="utf-8"))
    change(workflow)
    path.write_text(json.dumps(workflow), encoding="utf-8")
    found = problems(exports)
    assert "checksum does not match" in found and says in found


def test_an_extra_file_beside_the_exports_is_refused(exports: Path) -> None:
    (flow.exports_dir(exports) / "another.json").write_text("{}", encoding="utf-8")
    assert "list different files" in problems(exports)


# ── the graph and the run's keys ─────────────────────────────────────────────────────


def graph() -> dict[str, Any]:
    pinned = flow.N8N_IMAGE
    services: dict[str, Any] = {}
    for name, networks in flow.NETWORKS.items():
        services[name] = {
            "image": pinned if name in ("n8n", "n8n-cli", "n8n-db") else "datamatic-api:x",
            "networks": dict.fromkeys(networks),
            "secrets": [{"source": s} for s in flow.SECRETS[name]],
            "read_only": True,
            "cap_drop": ["ALL"],
            "environment": {},
        }
    services["n8n-db"]["volumes"] = [{"type": "volume", "source": "n8ndata"}]
    for name in ("n8n", "n8n-cli"):
        services[name]["environment"] = {
            **flow.REQUIRED,
            **{
                f"{k}_FILE": "/run/secrets/x"
                for k in ("N8N_ENCRYPTION_KEY", "DB_POSTGRESDB_PASSWORD", "N8N_RUNNERS_AUTH_TOKEN")
            },
        }
    networks = {n: {"internal": True} for n in ("wf_engine", "wf_engine_db", "wf_provider")}
    return {"services": services, "networks": networks}


@pytest.mark.parametrize(
    ("change", "says"),
    [
        (lambda g: None, None),
        (lambda g: g["services"]["n8n"]["networks"].update(data=None), "other networks"),
        (lambda g: g["services"]["n8n"].update(ports=[{"target": 5678}]), "publishes a port"),
        (
            lambda g: g["services"]["n8n"].update(
                volumes=[{"type": "bind", "source": "/src", "target": "/src"}]
            ),
            "unexpected mount",
        ),
        (lambda g: g["services"]["n8n"].update(image="n8nio/n8n:latest"), "not pinned"),
        (
            lambda g: g["services"]["n8n"]["environment"].update(EXECUTIONS_MODE="queue"),
            "EXECUTIONS_MODE is not regular",
        ),
        (
            lambda g: g["services"]["n8n"]["environment"].update(QUEUE_BULL_REDIS_HOST="r"),
            "queue settings",
        ),
        (
            lambda g: g["services"]["n8n"]["environment"].update(N8N_ENCRYPTION_KEY="value"),
            "not read from the run's secrets",
        ),
        (
            lambda g: g["services"]["n8n"]["secrets"].append({"source": "workflow_db_password"}),
            "other secrets",
        ),
        (
            lambda g: g["services"]["workflow-gateway"]["environment"].update(
                DATAMATIC_WF_DB_HOST="postgres"
            ),
            "database address",
        ),
        (lambda g: g["networks"]["wf_engine"].update(internal=False), "not internal"),
        (lambda g: g["services"].pop("workflow-worker"), "missing from the workflow graph"),
    ],
)
def test_the_effective_workflow_graph_is_checked(change: Any, says: str | None) -> None:
    changed = copy.deepcopy(graph())
    change(changed)
    found = "; ".join(flow.graph_problems(changed))
    assert found == "" if says is None else says in found


def test_the_run_keys_are_fresh_listed_by_hash_and_never_printed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assets = script("dm05a_workflow_assets")
    for run in ("one", "two"):
        (tmp_path / run).mkdir()
        assert assets.main(["--secrets", str(tmp_path / run)]) == 0
    printed = capsys.readouterr().out
    listed = json.loads(printed.splitlines()[0])["files"]
    one = {p.name: p.read_text() for p in (tmp_path / "one").iterdir()}
    two = {p.name: p.read_text() for p in (tmp_path / "two").iterdir()}
    assert set(listed) == set(one) == flow.SECRET_NAMES
    assert not set(one.values()) & set(two.values())
    assert not any(value in printed for value in one.values())
    assert re.fullmatch(r"\$2b\$12\$[./A-Za-z0-9]{53}", one["n8n_owner_hash"])
    signer = env.Signer(env.INTAKE, env.load_key(one["wf_intake_key"], env.INTAKE))
    token = signer.sign("event.intake", event(), provider="whatsapp", account="wa-1")
    public = env.load_key(one["wf_intake_public"], env.INTAKE)
    assert env.Verifier(env.SERVICE, {env.INTAKE: public}).open(token, "event.intake")
    other = env.load_key(two["wf_intake_public"], env.INTAKE)
    with pytest.raises(env.EnvelopeRefused):
        env.Verifier(env.SERVICE, {env.INTAKE: other}).open(token, "event.intake")
    # An existing file is never replaced.
    assert assets.main(["--secrets", str(tmp_path / "one")]) == 2


def test_a_part_that_could_not_be_checked_is_not_called_down() -> None:
    """Only the engine sees its own database: with the engine gone, nobody knows how it is."""
    at = datetime(2026, 12, 24, 6, 0, tzinfo=UTC)

    def row(key: str, code: str | None = None, stale: bool = False) -> Any:
        state = "down" if code else "up"
        return SimpleNamespace(
            key=key,
            state=state,
            code=code,
            stale=stale,
            checked_at=at,
            changed_at=at,
            last_up_at=at,
        )

    healthy = [row(k) for k in ("worker", "service", "gateway")]
    gone = runtime(
        [
            *healthy,
            row("engine", "unreachable"),
            row("engine_database", "engine_down"),
            row("round_trip", "runtime_down"),
        ]
    )
    parts = {c.key: c for c in gone.components}
    assert (gone.state, parts["engine"].state) == ("outage", "down")
    database = parts["engine_database"]
    assert database.state == "stale"
    assert database.reason is not None and database.reason.code == "engine_down"
    # An engine that answers and says its database is not ready is a real failure.
    failing = runtime(
        [*healthy, row("engine"), row("engine_database", "part_not_ready"), row("round_trip")]
    )
    assert failing.state == "outage"
    assert {c.key: c.state for c in failing.components}["engine_database"] == "down"
