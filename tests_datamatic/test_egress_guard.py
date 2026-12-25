"""The network guard itself, against controlled fixtures: it must refuse and record each path."""

from __future__ import annotations

import asyncio
import json
import socket
from pathlib import Path

import pytest

from tests_datamatic import egress_guard
from tests_datamatic.egress_guard import GuardRefused, allow_port

# TEST-NET-3: documentation-only, never routed. A refused attempt never leaves the process anyway.
EXTERNAL = ("203.0.113.7", 9)


def _new() -> list[dict]:
    return egress_guard.ATTEMPTS[_new.mark :]  # type: ignore[attr-defined]


@pytest.fixture(autouse=True)
def _mark() -> None:
    _new.mark = len(egress_guard.ATTEMPTS)  # type: ignore[attr-defined]


def _listener() -> socket.socket:
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen()
    return server


def test_external_tcp_connect_is_refused_and_recorded() -> None:
    with socket.socket() as s, pytest.raises(GuardRefused):
        s.connect(EXTERNAL)
    assert _new() == [{"kind": "connect", "target": "external", "port": None, "allowed": False}]


def test_connect_ex_and_udp_sendto_are_refused() -> None:
    with socket.socket() as s, pytest.raises(GuardRefused):
        s.connect_ex(EXTERNAL)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as u, pytest.raises(GuardRefused):
        u.sendto(b"x", EXTERNAL)
    assert [a["kind"] for a in _new()] == ["connect_ex", "sendto"]


def test_dns_for_a_non_loopback_name_is_refused() -> None:
    with pytest.raises(socket.gaierror):
        socket.getaddrinfo("datamatic-guard.invalid", 443)
    assert _new()[0]["kind"] == "dns"


def test_loopback_is_refused_unless_a_test_owns_the_port() -> None:
    server = _listener()
    port = server.getsockname()[1]
    try:
        with socket.socket() as s, pytest.raises(GuardRefused):
            s.connect(("127.0.0.1", port))
        with allow_port(port), socket.socket() as s:
            s.connect(("127.0.0.1", port))
    finally:
        server.close()
    assert [a["allowed"] for a in _new()] == [False, True]


def test_the_async_loop_connect_path_is_guarded() -> None:
    """On Windows asyncio connects with overlapped ConnectEx, not socket.connect."""
    server = _listener()
    port = server.getsockname()[1]

    async def attempt() -> None:
        await asyncio.open_connection("127.0.0.1", port)

    try:
        with pytest.raises((GuardRefused, ConnectionRefusedError, OSError)):
            asyncio.run(attempt())
    finally:
        server.close()
    kinds = {a["kind"] for a in _new()}
    assert kinds & {"proactor_connect", "connect"}
    assert all(not a["allowed"] for a in _new())


def test_the_event_loop_self_pipe_is_not_counted() -> None:
    asyncio.run(asyncio.sleep(0))
    assert _new() == []


def test_an_attempt_log_records_the_guard_and_each_attempt(tmp_path: Path) -> None:
    log = tmp_path / "attempts.jsonl"
    egress_guard.install(log_path=str(log))
    try:
        with socket.socket() as s, pytest.raises(GuardRefused):
            s.connect(EXTERNAL)
        with pytest.raises(socket.gaierror):
            socket.getaddrinfo("datamatic-guard.invalid", 443)
    finally:
        egress_guard._log_path = None  # later tests must not write to this file

    lines = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert [(e["kind"], e["target"], e["verdict"]) for e in lines] == [
        ("loaded", "process", "guarded"),
        ("connect", "external", "refused"),
        ("dns", "external", "refused"),
    ]
    assert all(set(e) == {"pid", "kind", "target", "port", "verdict"} for e in lines)
