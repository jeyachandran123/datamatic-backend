"""A synthetic provider for DM-05A: a local sink, a sender and a set of faults.

Test image only: never packaged, never in the runtime image, no real provider anywhere near.
It accepts messages on the run's private provider network, remembers each operation key once
(like a provider with idempotent sending), and can be told to refuse, stall, hold an answer
back after accepting, or keep silent about what happened.

    python -m tests_datamatic.provider_sim serve
    python -m tests_datamatic.provider_sim control '{"mode": "transient", "count": 2}'
    python -m tests_datamatic.provider_sim update  '{"account": "...", "external_id": "..."}'
    python -m tests_datamatic.provider_sim receipt '{"operation_key": "op_...", ...}'
    python -m tests_datamatic.provider_sim facts

The last four are run with ``docker exec`` inside this container and talk to the server on
loopback. Every message is signed with the provider's per-run key, as a provider would.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import sys
import time
import urllib.request
import uuid
from collections import Counter
from datetime import UTC, datetime
from typing import Any

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.datamatic.workflow import envelope as env
from app.datamatic.workflow.settings import load_settings

PORT = 8092
MODES = (
    "accept",
    "reject",
    "transient",
    #: Accept, then keep the answer back for ``hold_seconds``.
    "hold",
    #: Accept, never answer usefully and say nothing about it when asked.
    "silent",
    #: Accept, drop the answer, but answer truthfully when asked.
    "drop",
)


class Sink:
    def __init__(self) -> None:
        self.mode = "accept"
        self.count = 0
        self.hold_seconds = 8.0
        self.lookup = "truthful"
        self.received: list[dict[str, Any]] = []
        #: What a recipient would see: one entry per operation, however often it was sent.
        self.effects: dict[str, dict[str, Any]] = {}

    def next_mode(self) -> str:
        """The fault for this request; ``count`` limits how many requests it lasts."""
        mode = self.mode
        if self.count:
            self.count -= 1
            if not self.count:
                self.mode = "accept"
        return mode

    def facts(self) -> dict[str, Any]:
        per_key = Counter(r["operation_key"] for r in self.received)
        return {
            "mode": self.mode,
            "requests": len(self.received),
            "effects": len(self.effects),
            "requests_per_operation": dict(per_key),
            "operations": self.effects,
        }


def create_app(token: str, sink: Sink | None = None) -> FastAPI:
    sink = sink or Sink()
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.state.sink = sink

    def known(request: Request) -> bool:
        given = request.headers.get("authorization", "")
        return hmac.compare_digest(given.encode(), f"Bearer {token}".encode())

    def local(request: Request) -> bool:
        return request.client is not None and request.client.host == "127.0.0.1"

    @app.post("/v1/messages")
    async def send(request: Request) -> JSONResponse:
        if not known(request):
            return JSONResponse({"accepted": False}, status_code=403)
        body = await request.json()
        key = str(body["operation_key"])
        mode = sink.next_mode()
        sink.received.append(
            {"operation_key": key, "attempt": body["attempt"], "mode": mode, "at": time.time()}
        )
        if mode == "transient":
            return JSONResponse({"accepted": False}, status_code=503)
        if mode == "reject":
            return JSONResponse({"accepted": False}, status_code=422)
        first = key not in sink.effects
        effect = sink.effects.setdefault(
            key,
            {
                "account": body["account"],
                "recipient": body["recipient"],
                "payload": body["payload"],
                "attempt": body["attempt"],
                "at": datetime.now(UTC).isoformat(),
            },
        )
        effect["repeats"] = effect.get("repeats", -1) + 1
        if mode in ("hold", "silent"):
            await asyncio.sleep(sink.hold_seconds)
        if mode in ("silent", "drop"):
            return JSONResponse({}, status_code=502)
        return JSONResponse({"operation_key": key, "first": first}, status_code=202)

    @app.get("/v1/messages/{key}")
    async def look_up(key: str, request: Request) -> JSONResponse:
        if not known(request):
            return JSONResponse({}, status_code=403)
        if sink.lookup != "truthful":
            return JSONResponse({}, status_code=503)
        if key in sink.effects:
            return JSONResponse({"operation_key": key})
        return JSONResponse({"known": False}, status_code=404)

    @app.post("/control")
    async def control(request: Request) -> JSONResponse:
        if not local(request):
            return JSONResponse({}, status_code=404)
        body = await request.json()
        if body.get("mode", "accept") not in MODES:
            return JSONResponse({"error": "unknown mode"}, status_code=400)
        sink.mode = body.get("mode", sink.mode)
        sink.count = int(body.get("count", 0))
        sink.hold_seconds = float(body.get("hold_seconds", sink.hold_seconds))
        sink.lookup = str(body.get("lookup", sink.lookup))
        return JSONResponse({"mode": sink.mode, "count": sink.count, "lookup": sink.lookup})

    @app.get("/facts")
    async def facts(request: Request) -> JSONResponse:
        if not local(request):
            return JSONResponse({}, status_code=404)
        return JSONResponse(sink.facts())

    return app


# ── the sending side: signed provider updates and receipts ──────────────────────


def _signer() -> env.Signer:
    from app.datamatic.workflow.http import key_text

    settings = load_settings()
    key = env.load_key(key_text(settings, "wf_provider_key"), env.PROVIDER)
    return env.Signer(env.PROVIDER, key)


def update_body(spec: dict[str, Any]) -> env.ProviderUpdate:
    return env.ProviderUpdate.model_validate(
        {
            "kind": "supplier_update",
            "external_id": spec.get("external_id", f"evt-{uuid.uuid4().hex[:16]}"),
            "revision": spec.get("revision", 1),
            "order_ref": spec.get("order_ref", "PO-1182"),
            "sender_ref": spec.get("sender_ref", "supplier-contact-01"),
            "fields": spec.get("fields", {"status": "delayed", "expected_on": "2026-12-28"}),
            "text": spec.get("text", "PO-1182 will arrive one day late."),
            "occurred_at": spec.get("occurred_at", "2026-12-24T09:00:00+00:00"),
        }
    )


def receipt_body(spec: dict[str, Any]) -> env.ReceiptBody:
    return env.ReceiptBody.model_validate(
        {
            "receipt_id": spec.get("receipt_id", f"rcp-{uuid.uuid4().hex[:16]}"),
            "operation_key": spec["operation_key"],
            "attempt": spec.get("attempt", 1),
            "kind": spec["kind"],
            "occurred_at": spec.get("occurred_at", datetime.now(UTC).isoformat()),
        }
    )


async def deliver(path: str, purpose: str, body: Any, spec: dict[str, Any]) -> dict[str, Any]:
    """Send one signed message ``copies`` times at once; ``spoil`` damages it on purpose."""
    settings = load_settings()
    signer = _signer()
    spoil = spec.get("spoil")
    if spoil == "expired":
        signer = env.Signer(env.PROVIDER, signer._key, clock=lambda: time.time() - 600)
    sealed = signer.sign(
        purpose, body, provider="whatsapp", account=str(spec.get("account", "wa-alpha-01"))
    )
    if spoil == "signature":
        head, claims, signature = sealed.split(".")
        sealed = ".".join((head, claims, signature[::-1]))
    elif spoil == "garbage":
        sealed = "not-an-envelope"
    elif spoil == "oversized":
        sealed = "A" * (env.MAX_CONTENT_ENVELOPE_BYTES + 500)
    async with httpx.AsyncClient(timeout=30, trust_env=False) as http:

        async def once() -> dict[str, Any]:
            response = await http.post(
                settings.gateway_url.rstrip("/") + path, json={"envelope": sealed}
            )
            return {"status": response.status_code, "code": response.json().get("code")}

        answers = await asyncio.gather(*(once() for _ in range(int(spec.get("copies", 1)))))
    return {"answers": list(answers)}


def _loopback(path: str, body: str | None = None) -> str:
    request = urllib.request.Request(  # noqa: S310 - this container's own loopback server
        f"http://127.0.0.1:{PORT}{path}",
        data=body.encode() if body is not None else None,
        headers={"content-type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310
        text: str = response.read().decode()
        return text


async def act(command: str, spec: Any) -> Any:
    """One command of the sending side or the control of the sink."""
    if command in ("control", "facts"):
        body = json.dumps(spec) if command == "control" else None
        return json.loads(await asyncio.to_thread(_loopback, f"/{command}", body))
    if command == "receipt":
        return await deliver("/provider/v1/receipts", "provider.receipt", receipt_body(spec), spec)
    if command == "update":
        # A list sends different messages at the same moment.
        many = spec if isinstance(spec, list) else [spec]
        found = await asyncio.gather(
            *(deliver("/provider/v1/updates", "provider.update", update_body(s), s) for s in many)
        )
        return found if isinstance(spec, list) else found[0]
    raise ValueError("no such command")


def main(argv: list[str]) -> int:
    command = argv[0] if argv else ""
    spec = json.loads(argv[1]) if len(argv) > 1 else {}
    if command == "serve":
        import uvicorn

        from app.datamatic.workflow.http import key_text

        token = key_text(load_settings(), "wf_provider_token")
        uvicorn.run(
            create_app(token),
            host="0.0.0.0",  # noqa: S104 - reachable on the run's private network only
            port=PORT,
            access_log=False,
            server_header=False,
            log_level="warning",
        )
        return 0
    if command == "console":  # one line {"command", "spec"} in, one line of answer out
        for line in sys.stdin:
            asked = json.loads(line)
            try:
                said = {"output": asyncio.run(act(asked["command"], asked.get("spec") or {}))}
            except Exception as error:  # noqa: BLE001 - named to the caller, who decides
                said = {"error": type(error).__name__}
            print(json.dumps(said), flush=True)
        return 0
    if command not in ("control", "facts", "update", "receipt"):
        print(__doc__)
        return 2
    print(json.dumps(asyncio.run(act(command, spec))))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
