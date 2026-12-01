"""The simulated support desk's API: an order's conversations, and a conversation's messages
and its customer's name; and a customer's new message about an order, for the console's
sample disputes (reached only by ChargeResolve's services, never from outside).
Its MCP server (mcp_server.py) is what ChargeResolve's agents call.
"""

import contextlib
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
from sqlalchemy import Engine, create_engine, select
from starlette.applications import Starlette

import chargeresolve_telemetry as telemetry
from chargeresolve_support import schema
from chargeresolve_support.conversations import add_conversation
from chargeresolve_support.mcp_server import create_mcp_app
from chargeresolve_support.settings import Settings

Json = dict[str, Any]


class Customer(BaseModel):
    id: str
    first_name: str
    last_name: str


class NewConversation(BaseModel):
    customer: Customer
    opened_at: datetime
    text: str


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

    app = FastAPI(title="Support desk API (simulated)", lifespan=lifespan)
    telemetry.instrument_app(app)
    if settings.mcp_tokens:
        mcp_app = create_mcp_app(app, settings.mcp_tokens)
        app.mount("/mcp", mcp_app)

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok", "version": telemetry.VERSION}

    @app.get("/orders/{order_id}/conversations")
    def list_conversations(order_id: str) -> Json:
        c = schema.conversations
        with engine.connect() as conn:
            rows = conn.execute(
                select(c).where(c.c.order_id == order_id).order_by(c.c.opened_at)
            ).mappings()
            return {"order_id": order_id, "conversations": [_conversation(r) for r in rows]}

    @app.post("/orders/{order_id}/conversations", status_code=201)
    def new_conversation(order_id: str, body: NewConversation) -> Json:
        with engine.begin() as conn:
            conversation_id = add_conversation(
                conn, order_id, body.customer.model_dump(), body.opened_at, body.text
            )
        return {"conversation_id": conversation_id}

    @app.get("/conversations/{conversation_id}")
    def get_conversation(conversation_id: str) -> Json:
        c, m, k = schema.conversations, schema.messages, schema.customers
        with engine.connect() as conn:
            row = (
                conn.execute(
                    select(c, k.c.first_name, k.c.last_name)
                    .join(k, k.c.id == c.c.customer_id)
                    .where(c.c.id == conversation_id)
                )
                .mappings()
                .first()
            )
            if row is None:
                raise HTTPException(404, "conversation not found")
            messages = conn.execute(
                select(m).where(m.c.conversation_id == conversation_id).order_by(m.c.seq)
            ).mappings()
            return {
                **_conversation(row),
                "customer": {"first_name": row["first_name"], "last_name": row["last_name"]},
                "messages": [
                    {
                        "seq": message["seq"],
                        "sender": message["sender"],
                        "sent_at": message["sent_at"].isoformat(),
                        "text": message["text"],
                    }
                    for message in messages
                ],
            }

    return app


def _conversation(row: Any) -> Json:
    return {
        "id": row["id"],
        "order_id": row["order_id"],
        "customer_id": row["customer_id"],
        "subject": row["subject"],
        "opened_at": row["opened_at"].isoformat(),
        "closed_at": row["closed_at"].isoformat() if row["closed_at"] else None,
    }


telemetry.setup("chargeresolve-support")
app = create_app()
