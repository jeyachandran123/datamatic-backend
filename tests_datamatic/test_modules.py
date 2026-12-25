"""Optional modules stay out at the import, router and lifespan boundaries until enabled."""

from __future__ import annotations

import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from app.datamatic.factory import CORE_ROUTES, create_app, route_table
from app.datamatic.modules import REGISTRY, ModuleConfigurationError, OptionalModule
from app.datamatic.settings import RuntimeSettings

FAKE = """
from fastapi import APIRouter
from app.datamatic.modules import ModuleParts

EVENTS = []
router = APIRouter()


@router.get("/fake/ping")
async def ping():
    return {"pong": True}


async def started():
    EVENTS.append("startup")


async def stopped():
    EVENTS.append("shutdown")


def parts():
    EVENTS.append("loaded")
    return ModuleParts(routers=(router,), on_startup=(started,), on_shutdown=(stopped,))


def broken():
    raise ValueError("password=synthetic-secret-marker")
"""


@pytest.fixture
def fake_module(tmp_path: Path) -> Iterator[dict[str, OptionalModule]]:
    (tmp_path / "dm_fake_module.py").write_text(FAKE, encoding="utf-8")
    sys.path.insert(0, str(tmp_path))
    try:
        yield {
            "fake": OptionalModule("fake", "dm_fake_module:parts"),
            "broken": OptionalModule("broken", "dm_fake_module:broken"),
        }
    finally:
        sys.path.remove(str(tmp_path))
        sys.modules.pop("dm_fake_module", None)


def settings(modules: str = "") -> RuntimeSettings:
    return RuntimeSettings(_env_file=None, modules=modules)  # type: ignore[call-arg]


def test_this_build_registers_no_optional_module() -> None:
    assert dict(REGISTRY) == {}


async def test_a_registered_but_disabled_module_is_never_imported(fake_module: dict) -> None:
    app = create_app(settings(), registry=fake_module)
    async with app.router.lifespan_context(app):
        pass
    assert "dm_fake_module" not in sys.modules
    assert route_table(app) == CORE_ROUTES


async def test_an_enabled_module_is_imported_routed_and_started_and_stopped(
    fake_module: dict,
) -> None:
    app = create_app(settings("fake"), registry=fake_module)
    events = sys.modules["dm_fake_module"].EVENTS
    assert events == ["loaded"]
    async with app.router.lifespan_context(app):
        assert events == ["loaded", "startup"]
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            assert (await c.get("/fake/ping")).json() == {"pong": True}
    assert events == ["loaded", "startup", "shutdown"]
    assert app.state.enabled_modules == ("fake",)


def test_an_unknown_module_stops_startup_without_echoing_settings() -> None:
    with pytest.raises(ModuleConfigurationError) as caught:
        create_app(settings("database,synthetic-unknown-marker"))
    assert "2 module(s)" in str(caught.value)
    assert "synthetic-unknown-marker" not in str(caught.value)


def test_a_failing_module_stops_startup_and_hides_the_cause(fake_module: dict) -> None:
    with pytest.raises(ModuleConfigurationError) as caught:
        create_app(settings("broken"), registry=fake_module)
    assert "synthetic-secret-marker" not in str(caught.value)
    assert caught.value.__cause__ is None and caught.value.__suppress_context__
