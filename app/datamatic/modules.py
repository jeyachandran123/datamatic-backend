"""Optional modules: separated at the import, router and lifespan boundaries.

A module is imported only when ``DATAMATIC_MODULES`` names it, its routers are
mounted only then, and its startup and shutdown hooks run only then. Nothing
else in the process imports it. DM-01 registers no module, so the default
process connects to nothing: no database, cache, vector store, model, identity
provider, telemetry collector or repository tool.

Naming a module this build does not register stops startup with a fixed
diagnostic. It never falls back to running without the module.
"""

from __future__ import annotations

import importlib
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field

from fastapi import APIRouter

Hook = Callable[[], Awaitable[None]]


@dataclass(frozen=True)
class ModuleParts:
    """What an enabled module contributes."""

    routers: tuple[APIRouter, ...] = ()
    on_startup: tuple[Hook, ...] = ()
    on_shutdown: tuple[Hook, ...] = ()


@dataclass(frozen=True)
class OptionalModule:
    name: str
    #: ``package.module:function`` returning ModuleParts. Imported only when enabled.
    loader: str
    description: str = field(default="", compare=False)


class ModuleConfigurationError(RuntimeError):
    """Enabled configuration that cannot be honoured. The message holds no settings values."""


#: Modules this build can enable. DM-01 registers none; later phases add their own.
REGISTRY: Mapping[str, OptionalModule] = {}


def resolve(names: Sequence[str], registry: Mapping[str, OptionalModule]) -> list[OptionalModule]:
    unknown = [name for name in names if name not in registry]
    if unknown:
        raise ModuleConfigurationError(
            f"DATAMATIC_MODULES names {len(unknown)} module(s) this build does not provide. "
            "Startup stopped; no optional module was loaded."
        )
    seen: dict[str, OptionalModule] = {}
    for name in names:
        seen.setdefault(name, registry[name])
    return list(seen.values())


def load(module: OptionalModule) -> ModuleParts:
    """Import an enabled module and collect its parts. Failure stops startup."""
    target, _, attribute = module.loader.partition(":")
    try:
        factory = getattr(importlib.import_module(target), attribute)
        parts = factory()
    except Exception:  # noqa: BLE001 - the cause's text may hold configuration values
        raise ModuleConfigurationError(
            f"Optional module '{module.name}' could not be loaded. Startup stopped."
        ) from None
    if not isinstance(parts, ModuleParts):
        raise ModuleConfigurationError(
            f"Optional module '{module.name}' did not describe itself. Startup stopped."
        )
    return parts
