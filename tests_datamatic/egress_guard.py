"""Network guard for the active test session.

Every outbound connection attempt is recorded, and every one is refused unless
it goes to a loopback port a test registered for a server it owns. Covered:
``socket.connect``, ``connect_ex``, ``sendto``, DNS for non-loopback names and
the Windows Proactor loop's overlapped connect, which bypasses
``socket.connect``. The interpreter's own ``socket.socketpair`` (used by every
asyncio loop on Windows) is the only exemption.

A refused attempt still counts as an attempt. ``install(log_path=...)`` also writes
each attempt as one JSON line (with a first line marking that the guard is loaded),
so a separate process such as a smoke-tested API server can be audited.

DM-02: ``allow_host(name)`` admits one run-owned service name (the database tests'
PostgreSQL container, inside the run's internal network): its DNS lookup and
connections to the addresses it resolves to. libpq (psycopg's C driver) opens its
own sockets, which no Python guard can see; container-level checks cover those.
"""

from __future__ import annotations

import contextlib
import json
import os
import socket
import threading
from collections.abc import Iterator
from typing import Any

ATTEMPTS: list[dict[str, Any]] = []
_ALLOWED_PORTS: set[int] = set()
_ALLOWED_HOSTS: set[str] = set()
_ALLOWED_ADDRESSES: set[str] = set()
_local = threading.local()
_UNSPECIFIED = {"", "0.0.0.0"}  # noqa: S104 - a bind-any lookup, not an outbound target
_installed = False
_log_path: str | None = None

_real_connect = socket.socket.connect
_real_connect_ex = socket.socket.connect_ex
_real_sendto = socket.socket.sendto
_real_getaddrinfo = socket.getaddrinfo
_real_socketpair = socket.socketpair


class GuardRefused(ConnectionRefusedError):
    pass


def _is_loopback(host: object) -> bool:
    text = host.decode() if isinstance(host, bytes) else str(host)
    return text in {"localhost", "::1"} or text.startswith("127.")


def _record(entry: dict[str, Any]) -> None:
    ATTEMPTS.append(entry)
    if _log_path is None:
        return
    line = {
        "pid": os.getpid(),
        "kind": entry["kind"],
        "target": entry["target"],
        "port": entry["port"],
        "verdict": "allowed" if entry["allowed"] else "refused",
    }
    try:
        with open(_log_path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(line) + "\n")
    except OSError:  # recording must never change behaviour
        pass


def _check(address: object, kind: str) -> None:
    if getattr(_local, "socketpair", False):
        return
    if not (isinstance(address, tuple) and len(address) >= 2):
        return
    host, port = address[0], int(address[1])
    loopback = _is_loopback(host)
    run_owned = str(host) in _ALLOWED_ADDRESSES
    allowed = (loopback and port in _ALLOWED_PORTS) or run_owned
    _record(
        {
            "kind": kind,
            "target": "loopback" if loopback else "run-owned" if run_owned else "external",
            "port": port if loopback or run_owned else None,
            "allowed": allowed,
        }
    )
    if not allowed:
        raise GuardRefused(f"test guard refused a {kind} attempt")


def _connect(self: socket.socket, address: Any) -> None:
    if self.family in (socket.AF_INET, socket.AF_INET6):
        _check(address, "connect")
    _real_connect(self, address)


def _connect_ex(self: socket.socket, address: Any) -> int:
    if self.family in (socket.AF_INET, socket.AF_INET6):
        _check(address, "connect_ex")
    return _real_connect_ex(self, address)


def _sendto(self: socket.socket, data: Any, *args: Any) -> int:
    if self.family in (socket.AF_INET, socket.AF_INET6) and args:
        _check(args[-1], "sendto")
    return _real_sendto(self, data, *args)  # type: ignore[arg-type]


def _getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
    name = host.decode() if isinstance(host, bytes) else str(host)
    if host is not None and name in _ALLOWED_HOSTS:
        result = _real_getaddrinfo(host, *args, **kwargs)
        _ALLOWED_ADDRESSES.update(str(info[4][0]) for info in result)
        _record({"kind": "dns", "target": "run-owned", "port": None, "allowed": True})
        return result
    if host is not None and not _is_loopback(host) and name not in _UNSPECIFIED:
        _record({"kind": "dns", "target": "external", "port": None, "allowed": False})
        raise socket.gaierror(socket.EAI_NONAME, "test guard refused a DNS lookup")
    return _real_getaddrinfo(host, *args, **kwargs)


def _socketpair(*args: Any, **kwargs: Any) -> tuple[socket.socket, socket.socket]:
    _local.socketpair = True
    try:
        return _real_socketpair(*args, **kwargs)
    finally:
        _local.socketpair = False


def install(log_path: str | None = None) -> None:
    global _installed, _log_path
    if log_path is not None:
        _log_path = log_path
        with open(log_path, "a", encoding="utf-8") as handle:
            loaded = {"kind": "loaded", "target": "process", "port": None, "verdict": "guarded"}
            handle.write(json.dumps({"pid": os.getpid(), **loaded}) + "\n")
    if _installed:
        return
    socket.socket.connect = _connect  # type: ignore[method-assign]
    socket.socket.connect_ex = _connect_ex  # type: ignore[method-assign]
    socket.socket.sendto = _sendto  # type: ignore[assignment]
    socket.getaddrinfo = _getaddrinfo
    socket.socketpair = _socketpair
    try:
        import asyncio.windows_events as windows_events

        real_iocp_connect = windows_events.IocpProactor.connect

        def iocp_connect(self: Any, conn: socket.socket, address: Any) -> Any:
            if conn.family in (socket.AF_INET, socket.AF_INET6):
                _check(address, "proactor_connect")
            return real_iocp_connect(self, conn, address)

        windows_events.IocpProactor.connect = iocp_connect  # type: ignore[method-assign]
    except ImportError:  # selector loops call socket.connect, already guarded
        pass
    _installed = True


@contextlib.contextmanager
def allow_port(port: int) -> Iterator[None]:
    """Permit loopback connections to a server the calling test owns."""
    _ALLOWED_PORTS.add(port)
    try:
        yield
    finally:
        _ALLOWED_PORTS.discard(port)


def allow_host(name: str) -> None:
    """Admit one run-owned service name for the rest of the session (DM-02 database tests)."""
    _ALLOWED_HOSTS.add(name)


def summary() -> dict[str, Any]:
    return {
        "attempts": len(ATTEMPTS),
        "refused": sum(1 for a in ATTEMPTS if not a["allowed"]),
        "allowed_test_owned": sum(1 for a in ATTEMPTS if a["allowed"]),
        "by_kind": {
            k: sum(1 for a in ATTEMPTS if a["kind"] == k)
            for k in sorted({a["kind"] for a in ATTEMPTS})
        },
    }
