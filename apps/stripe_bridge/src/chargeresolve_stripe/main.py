"""The Stripe bridge (port 8106): Stripe's test mode behind the processor's MCP tools, at
/mcp, so the agents and the graph work with a Stripe merchant as with the simulated
processor. The tools and their schemas are the simulated processor's
(chargeresolve_processor.mcp_server); StripeBackend maps Stripe's records to them.

Without STRIPE_TEST_SECRET_KEY the server still starts and lists its tools (for
`make mcp-pin`), and every call is answered "unavailable".
"""

import contextlib
from collections.abc import AsyncIterator
from typing import Any

from fastapi import FastAPI
from starlette.applications import Starlette

import chargeresolve_telemetry as telemetry
from chargeresolve_processor.mcp_server import Refusal, create_processor_mcp_app
from chargeresolve_stripe.backend import StripeBackend
from chargeresolve_stripe.settings import Settings
from chargeresolve_stripe.stripe_api import LiveStripe, StripeApi

Json = dict[str, Any]


class NoKey:
    """Stands in for Stripe when no key is set: every call is refused as unavailable."""

    def __getattr__(self, name: str) -> Any:
        async def refuse(*args: Any, **kwargs: Any) -> Any:
            raise Refusal("unavailable", "STRIPE_TEST_SECRET_KEY isn't set: add it to .env")

        return refuse


def create_app(settings: Settings | None = None, api: StripeApi | None = None) -> FastAPI:
    settings = settings or Settings()
    if api is None:
        key = settings.test_secret_key
        api = LiveStripe(key.get_secret_value()) if key is not None else NoKey()
    assert api is not None
    mcp_app: Starlette | None = None

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if mcp_app is None:
            yield
            return
        async with mcp_app.router.lifespan_context(mcp_app):
            yield

    app = FastAPI(title="Stripe bridge", lifespan=lifespan)
    telemetry.instrument_app(app)
    if settings.mcp_tokens:
        backend = StripeBackend(api, settings.merchant)
        mcp_app = create_processor_mcp_app(backend, settings.mcp_tokens, "stripe")
        app.mount("/mcp", mcp_app)

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok", "version": telemetry.VERSION}

    return app


telemetry.setup("chargeresolve-stripe")
app = create_app()
