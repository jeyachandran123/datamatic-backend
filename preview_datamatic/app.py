"""The preview harness factory: the supported Datamatic app plus the synthetic routes.

    python scripts\\datamatic.py preview-serve --port N        (loopback only)

It is built with the same :func:`app.datamatic.factory.create_app` (request IDs,
typed errors, exact validation, logging) in standalone mode, so it connects to
nothing. The synthetic routes arrive through the optional-module mechanism using a
registry that exists only here: the normal application's registry is empty, so
``DATAMATIC_MODULES=preview`` stops a normal process at startup instead.
"""

from __future__ import annotations

from fastapi import FastAPI

from app.datamatic.factory import create_app
from app.datamatic.modules import ModuleParts, OptionalModule
from app.datamatic.settings import RuntimeSettings
from preview_datamatic.routes import Harness, harness_router, router

MODULE = "preview"
PREVIEW_TITLE = "Datamatic API · preview harness"
#: Version of the preview contract (contracts/openapi/datamatic-preview-api.json).
PREVIEW_VERSION = "1.0.0"


def module_parts() -> ModuleParts:
    return ModuleParts(routers=(router, harness_router))


def create_preview_app() -> FastAPI:
    # Every setting is explicit, so neither a dotenv file nor a DATAMATIC_* variable
    # can turn the harness into data mode, open a metrics listener or enable tracing.
    settings = RuntimeSettings(  # type: ignore[call-arg]
        _env_file=None,
        env="development",
        log_level="INFO",
        modules=MODULE,
        mode="standalone",
        metrics_port=0,
        tracing=False,
    )
    registry = {
        MODULE: OptionalModule(
            MODULE, "preview_datamatic.app:module_parts", "DM-03 synthetic preview"
        )
    }
    app = create_app(settings, registry=registry)
    app.title = PREVIEW_TITLE
    app.version = PREVIEW_VERSION
    app.description = (
        "Isolated DM-03 preview harness. Synthetic sample data only, frozen at "
        "Tuesday 19 January 2027, 08:00 Asia/Singapore. Never shipped."
    )
    app.state.harness = Harness()
    return app
