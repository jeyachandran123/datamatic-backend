"""The supported Datamatic application factory.

Start it with ``uvicorn app.datamatic.factory:create_app --factory`` or, with a
scrubbed environment, ``scripts/datamatic.py start``.

The default (standalone) process registers an explicit allowlist of public
routes, makes no outbound connection, opens no listener of its own and starts
no background task. Optional modules are added only through
:mod:`app.datamatic.modules`.

Data mode (DM-02) adds ``/health/ready``, a runtime-role connection pool
created at startup (no connection is opened until a check runs), a bounded
background readiness probe, and, when configured, a private metrics listener
and local tracing. Startup never migrates and never waits for the database:
with the database offline the process still starts and serves liveness.

``app/main.py`` is the inherited assistant assembly. It is not started, built
or tested as part of Datamatic's active runtime and is kept as source only.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

from fastapi import FastAPI
from fastapi.routing import APIRoute

from app.datamatic import health
from app.datamatic.errors import install_error_handlers
from app.datamatic.modules import REGISTRY, ModuleParts, OptionalModule, load, resolve
from app.datamatic.request_context import RequestContextMiddleware, configure_logging
from app.datamatic.settings import RuntimeSettings, load_settings

if TYPE_CHECKING:  # data-mode and telemetry imports stay lazy at runtime
    from opentelemetry.sdk.trace import TracerProvider

    from app.datamatic.db.readiness import DatabaseReadiness
    from app.datamatic.identity.routes import Identity
    from app.datamatic.observability import ApiMetrics

SERVICE_TITLE = "Datamatic API"
SERVICE_DESCRIPTION = "Datamatic API, for Datamatic, the company's internal operations assistant."
#: Version of the HTTP contract in contracts/openapi. See contracts/README.md for the rule.
API_VERSION = "2.1.0"

#: Every route the standalone process serves. Anything else is an optional module's.
CORE_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        ("GET", "/health/live"),
        ("GET", "/api/v1/admin/health"),
    }
)
#: Data mode serves exactly these.
DATA_ROUTES: frozenset[tuple[str, str]] = CORE_ROUTES | {("GET", "/health/ready")}


def expected_routes(settings: RuntimeSettings) -> frozenset[tuple[str, str]]:
    """The exact route table for this configuration."""
    if not settings.data_mode:
        return CORE_ROUTES
    if settings.identity_enabled:
        from app.datamatic.identity.routes import IDENTITY_ROUTES
        from app.datamatic.onboarding.routes import ONBOARDING_ROUTES
        from app.datamatic.workflow.routes import WORKFLOW_ROUTES

        return DATA_ROUTES | IDENTITY_ROUTES | ONBOARDING_ROUTES | WORKFLOW_ROUTES
    return DATA_ROUTES


ReadinessFactory = Callable[
    [RuntimeSettings, "ApiMetrics | None", "TracerProvider | None"], "DatabaseReadiness"
]


def _default_readiness(
    settings: RuntimeSettings, metrics: ApiMetrics | None, provider: TracerProvider | None
) -> DatabaseReadiness:
    from app.datamatic.db.engine import create_runtime_engine
    from app.datamatic.db.readiness import DatabaseReadiness
    from app.datamatic.observability import tracer_from

    return DatabaseReadiness(
        create_runtime_engine(settings),
        collector=metrics.readiness if metrics is not None else None,
        tracer=tracer_from(provider) if provider is not None else None,
    )


def _default_identity(settings: RuntimeSettings, readiness: DatabaseReadiness) -> Identity:
    from app.datamatic.identity.service import build_identity

    return build_identity(settings, readiness.engine)


def route_table(app: FastAPI) -> set[tuple[str, str]]:
    return {
        (method, route.path)
        for route in app.routes
        if isinstance(route, APIRoute)
        for method in route.methods
    }


def create_app(
    settings: RuntimeSettings | None = None,
    *,
    registry: Mapping[str, OptionalModule] | None = None,
    metrics: ApiMetrics | None = None,
    tracer_provider: TracerProvider | None = None,
    readiness_factory: ReadinessFactory | None = None,
    identity_factory: Callable[[RuntimeSettings, DatabaseReadiness], Identity] | None = None,
) -> FastAPI:
    """Build the app. Every keyword argument is for tests and the contract export."""
    settings = settings or load_settings()
    configure_logging(settings.log_level)
    modules = resolve(settings.module_names, REGISTRY if registry is None else registry)
    parts: list[tuple[OptionalModule, ModuleParts]] = [(m, load(m)) for m in modules]

    if metrics is None and (settings.data_mode or settings.metrics_port):
        from app.datamatic.observability import ApiMetrics

        metrics = ApiMetrics(readiness=settings.data_mode)
    if tracer_provider is None and settings.tracing:
        from app.datamatic.observability import tracer_provider as local_provider

        tracer_provider = local_provider()
    tracer = None
    if tracer_provider is not None:
        from app.datamatic.observability import tracer_from

        tracer = tracer_from(tracer_provider)
    # Built now, so the password file is checked before serving; it opens no connection.
    readiness = (
        (readiness_factory or _default_readiness)(settings, metrics, tracer_provider)
        if settings.data_mode
        else None
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        started: list[ModuleParts] = []
        stop_listener: Callable[[], None] | None = None
        try:
            if metrics is not None and settings.metrics_port:
                from app.datamatic.observability import start_private_listener

                stop_listener = start_private_listener(
                    metrics, settings.metrics_host, settings.metrics_port
                )
            if readiness is not None:
                readiness.start_monitor(settings.readiness_interval_seconds)
            for _module, module_parts in parts:
                for hook in module_parts.on_startup:
                    await hook()
                started.append(module_parts)
            yield
        finally:
            for module_parts in reversed(started):
                for hook in module_parts.on_shutdown:
                    await hook()
            if readiness is not None:
                await readiness.close()
            if stop_listener is not None:
                stop_listener()
            if tracer_provider is not None:
                tracer_provider.shutdown()

    app = FastAPI(
        title=SERVICE_TITLE,
        description=SERVICE_DESCRIPTION,
        version=API_VERSION,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    identity = None
    if readiness is not None and settings.identity_enabled:
        # Company sign-in (DM-04). Secrets are read now; nothing connects until a request.
        from app.datamatic.identity.routes import router as identity_router
        from app.datamatic.identity.service import PrivateResponses
        from app.datamatic.onboarding.routes import router as onboarding_router
        from app.datamatic.workflow.routes import router as workflow_router

        identity = (identity_factory or _default_identity)(settings, readiness)
        app.add_middleware(PrivateResponses)
    app.add_middleware(RequestContextMiddleware, metrics=metrics, tracer=tracer)
    install_error_handlers(app)
    app.include_router(health.router)
    if readiness is not None:
        app.include_router(health.ready_router)
    if identity is not None:
        app.include_router(identity_router)
        # DM-05: onboarding (claim, organisation, people, mappings, connections).
        app.include_router(onboarding_router)
        # DM-05A: Workflow health and replay. Reads the database only, never the engine.
        app.include_router(workflow_router)

    core = route_table(app)
    if core != expected_routes(settings):
        raise RuntimeError("The core route table differs from the allowlist for this mode.")

    for _module, module_parts in parts:
        for router in module_parts.routers:
            app.include_router(router)

    app.state.enabled_modules = tuple(module.name for module in modules)
    app.state.mode = settings.mode
    app.state.readiness = readiness
    app.state.metrics = metrics
    app.state.identity = identity
    return app
