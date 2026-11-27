"""The simulated carrier's API: a shipment's tracking and its proof of delivery, by tracking
number, as a carrier's tracking service gives them. Its MCP server (mcp_server.py) is what
ChargeResolve's agents call.
"""

import contextlib
from collections.abc import AsyncIterator
from typing import Any

from fastapi import FastAPI, HTTPException
from sqlalchemy import Engine, create_engine, select
from starlette.applications import Starlette

import chargeresolve_telemetry as telemetry
from chargeresolve_carrier import schema
from chargeresolve_carrier.mcp_server import create_mcp_app
from chargeresolve_carrier.settings import Settings

Json = dict[str, Any]


def create_app(settings: Settings | None = None, engine: Engine | None = None) -> FastAPI:
    settings = settings or Settings()
    engine = engine or create_engine(settings.database_url, pool_pre_ping=True)
    telemetry.instrument_engine(engine)
    mcp_app: Starlette | None = None

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if mcp_app is None:
            yield
            return
        async with mcp_app.router.lifespan_context(mcp_app):
            yield

    app = FastAPI(title="Carrier tracking API (simulated)", lifespan=lifespan)
    telemetry.instrument_app(app)
    if settings.mcp_tokens:
        mcp_app = create_mcp_app(app, settings.mcp_tokens)
        app.mount("/mcp", mcp_app)

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok", "version": telemetry.VERSION}

    @app.get("/tracking/{tracking_number}")
    def get_tracking(tracking_number: str) -> Json:
        s, e = schema.shipments, schema.tracking_events
        with engine.connect() as conn:
            shipment = (
                conn.execute(select(s).where(s.c.tracking_number == tracking_number))
                .mappings()
                .first()
            )
            if shipment is None:
                raise HTTPException(404, "tracking number not found")
            events = conn.execute(
                select(e).where(e.c.tracking_number == tracking_number).order_by(e.c.seq)
            ).mappings()
            return {
                **dict(shipment),
                "events": [
                    {
                        "event_id": event["event_id"],
                        "occurred_at": event["occurred_at"].isoformat(),
                        "status": event["status"],
                        "location": event["location"],
                        "description": event["description"],
                    }
                    for event in events
                ],
            }

    @app.get("/tracking/{tracking_number}/proof-of-delivery")
    def get_proof_of_delivery(tracking_number: str) -> Json:
        s, p = schema.shipments, schema.proofs_of_delivery
        with engine.connect() as conn:
            row = (
                conn.execute(
                    select(p, s.c.shipment_id)
                    .join(s, s.c.tracking_number == p.c.tracking_number)
                    .where(p.c.tracking_number == tracking_number)
                )
                .mappings()
                .first()
            )
        if row is None:
            raise HTTPException(404, "proof of delivery not found")
        return {**dict(row), "delivered_at": row["delivered_at"].isoformat()}

    return app


telemetry.setup("chargeresolve-carrier")
app = create_app()
