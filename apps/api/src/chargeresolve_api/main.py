"""The console's API (DESIGN.md sections 2.2, 6.5, 10.8): the analysts' dispute queue, a
run's review, their decisions, and the supervisors' dashboard (routes.py), for the users
Keycloak signs in (auth.py). It serves every merchant in config/merchants, each through its
own wiring, as the worker does.

make run-api (port 8107)
"""

import logging
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

import httpx2
import yaml
from fastapi import FastAPI

import chargeresolve_telemetry as telemetry
from chargeresolve_agents.settings import Settings as AgentSettings
from chargeresolve_agents.wiring import MERCHANTS_DIR, wired
from chargeresolve_api.auth import IssuerKeys, TokenVerifier
from chargeresolve_api.routes import Console, Merchant, router
from chargeresolve_api.settings import Settings

log = logging.getLogger(__name__)


def merchants(merchants_dir: Path = MERCHANTS_DIR) -> dict[str, str]:
    """The merchants in config/merchants (each directory with a merchant.yaml): id -> name."""
    found = {}
    for path in sorted(merchants_dir.glob("*/merchant.yaml")):
        config = yaml.safe_load(path.read_text())
        found[path.parent.name] = config.get("name", path.parent.name)
    return found


def create_app(settings: Settings | None = None, console: Console | None = None) -> FastAPI:
    """Pass `console` to use a ready-made one (tests)."""
    settings = settings or Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if console is not None:
            yield
            return
        async with AsyncExitStack() as stack:
            served: dict[str, Merchant] = {}
            for merchant, name in merchants().items():
                try:
                    w = await stack.enter_async_context(wired(AgentSettings(merchant=merchant)))
                except RuntimeError as exc:
                    log.warning("Skipping %s: %s", merchant, exc)
                    continue
                served[merchant] = Merchant(merchant, name, w)
            issuer_http = await stack.enter_async_context(httpx2.AsyncClient(timeout=10))
            app.state.console = Console(
                TokenVerifier(
                    IssuerKeys(issuer_http, settings.console_issuer),
                    settings.console_issuer,
                    settings.console_audience,
                ),
                served,
                settings.temporal_address,
            )
            yield

    app = FastAPI(title="ChargeResolve console API", lifespan=lifespan)
    telemetry.instrument_app(app)
    if console is not None:
        app.state.console = console

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok", "version": telemetry.VERSION}

    app.include_router(router)
    return app


telemetry.setup("chargeresolve-api")
app = create_app()
