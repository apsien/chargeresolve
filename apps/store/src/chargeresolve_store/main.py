"""The simulated store's API: Larkfield Outdoor's customers, orders, and products, read-only.

Its JSON shape is deliberately the store's own (integer cents, `line_items`,
`fulfillments`), as a real store's would be; its MCP server (mcp_server.py) is what
ChargeResolve's agents call.
"""

import asyncio
import contextlib
import logging
import random
from collections import defaultdict
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy import Engine, create_engine, func, select
from starlette.applications import Starlette

import chargeresolve_telemetry as telemetry
from chargeresolve_store import schema
from chargeresolve_store.mcp_server import create_mcp_app
from chargeresolve_store.settings import Settings

logger = logging.getLogger(__name__)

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

    app = FastAPI(title="Larkfield Commerce API (mock)", lifespan=lifespan)
    telemetry.instrument_app(app)

    @app.middleware("http")
    async def inject_faults(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        # An MCP call's faults come from the REST call it makes.
        if request.url.path != "/healthz" and not request.url.path.startswith("/mcp"):
            if settings.fault_latency_ms:
                await asyncio.sleep(settings.fault_latency_ms / 1000)
            if random.random() < settings.fault_error_rate:
                return JSONResponse({"error": "injected fault"}, status_code=503)
        return await call_next(request)

    # The order tools for AI agents, over the same handlers.
    if settings.mcp_tokens:
        mcp_app = create_mcp_app(app, settings.mcp_tokens)
        app.mount("/mcp", mcp_app)

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok", "version": telemetry.VERSION}

    @app.get("/stores/{store}/customers")
    def search_customers(store: str, email: str) -> Json:
        query = select(schema.customers).where(
            schema.customers.c.store == store,
            func.lower(schema.customers.c.email) == email.lower(),
        )
        with engine.connect() as conn:
            rows = conn.execute(query).mappings().all()
        return {"customers": [_customer(row) for row in rows]}

    @app.get("/stores/{store}/customers/{customer_id}")
    def get_customer(store: str, customer_id: str) -> Json:
        query = select(schema.customers).where(
            schema.customers.c.store == store, schema.customers.c.id == customer_id
        )
        with engine.connect() as conn:
            row = conn.execute(query).mappings().first()
        if row is None:
            raise HTTPException(404, "customer not found")
        return _customer(row)

    @app.get("/stores/{store}/customers/{customer_id}/orders")
    def list_customer_orders(store: str, customer_id: str, limit: int = 10) -> Json:
        query = (
            select(schema.orders.c.id)
            .where(schema.orders.c.store == store, schema.orders.c.customer_id == customer_id)
            .order_by(schema.orders.c.placed_at.desc())
            .limit(min(limit, 50))
        )
        with engine.connect() as conn:
            order_ids = list(conn.execute(query).scalars())
            orders = _load_orders(conn, order_ids)
        return {"orders": [orders[order_id] for order_id in order_ids]}

    @app.get("/stores/{store}/orders/{order_id}")
    def get_order(store: str, order_id: str) -> Json:
        query = select(schema.orders.c.id).where(
            schema.orders.c.store == store, schema.orders.c.id == order_id
        )
        with engine.connect() as conn:
            if conn.execute(query).first() is None:
                raise HTTPException(404, "order not found")
            return _load_orders(conn, [order_id])[order_id]

    @app.get("/stores/{store}/products/{sku}")
    def get_product(store: str, sku: str) -> Json:
        query = select(schema.products).where(
            schema.products.c.store == store, schema.products.c.sku == sku
        )
        with engine.connect() as conn:
            row = conn.execute(query).mappings().first()
        if row is None:
            raise HTTPException(404, "product not found")
        return {
            "sku": row["sku"],
            "name": row["name"],
            "description": row["description"],
            "category": row["category"],
            "price_cents": row["price_cents"],
            "currency": "USD",
            "final_sale": row["final_sale"],
            "warranty_months": row["warranty_months"],
        }

    @app.get("/stores/{store}/policies/{name}")
    def get_policy(store: str, name: str) -> Json:
        query = select(schema.policies).where(
            schema.policies.c.store == store, schema.policies.c.name == name
        )
        with engine.connect() as conn:
            row = conn.execute(query).mappings().first()
        if row is None:
            raise HTTPException(404, "policy not found")
        return {
            "name": row["name"],
            "version": row["version"],
            "text": row["text"],
            "effective_from": row["effective_from"].isoformat(),
        }

    return app


def _customer(row: Any) -> Json:
    return {
        "id": row["id"],
        "email": row["email"],
        "first_name": row["first_name"],
        "last_name": row["last_name"],
        "phone": row["phone"],
        "default_address": row["address"],
        "created_at": row["created_at"].isoformat(),
    }


def _load_orders(conn: Any, order_ids: list[str]) -> dict[str, Json]:
    """Load full orders (line items, fulfillments with tracking, refunds) in a few queries."""
    if not order_ids:
        return {}
    o, ol, p = schema.orders, schema.order_lines, schema.products
    f, te, r, rt = schema.fulfillments, schema.tracking_events, schema.refunds, schema.returns

    lines: dict[str, list[Json]] = defaultdict(list)
    line_query = (
        select(ol, p.c.name, p.c.final_sale)
        .join(p, p.c.sku == ol.c.sku)
        .where(ol.c.order_id.in_(order_ids))
        .order_by(ol.c.order_id, ol.c.line_no)
    )
    for row in conn.execute(line_query).mappings():
        lines[row["order_id"]].append(
            {
                "line_no": row["line_no"],
                "sku": row["sku"],
                "name": row["name"],
                "quantity": row["quantity"],
                "unit_price_cents": row["unit_price_cents"],
                "final_sale": row["final_sale"],
            }
        )

    events: dict[str, list[Json]] = defaultdict(list)
    event_query = (
        select(te)
        .join(f, f.c.id == te.c.fulfillment_id)
        .where(f.c.order_id.in_(order_ids))
        .order_by(te.c.fulfillment_id, te.c.seq)
    )
    for row in conn.execute(event_query).mappings():
        events[row["fulfillment_id"]].append(
            {
                "seq": row["seq"],
                "occurred_at": row["occurred_at"].isoformat(),
                "status": row["status"],
                "location": row["location"],
                "description": row["description"],
            }
        )

    fulfillments: dict[str, list[Json]] = defaultdict(list)
    for row in conn.execute(select(f).where(f.c.order_id.in_(order_ids))).mappings():
        fulfillments[row["order_id"]].append(
            {
                "id": row["id"],
                "carrier": row["carrier"],
                "tracking_number": row["tracking_number"],
                "status": row["status"],
                "skus": row["skus"],
                "shipped_at": _iso(row["shipped_at"]),
                "estimated_delivery": _iso(row["estimated_delivery"]),
                "delivered_at": _iso(row["delivered_at"]),
                "tracking_events": events[row["id"]],
            }
        )

    refunds: dict[str, list[Json]] = defaultdict(list)
    for row in conn.execute(select(r).where(r.c.order_id.in_(order_ids))).mappings():
        refunds[row["order_id"]].append(
            {
                "id": row["id"],
                "amount_cents": row["amount_cents"],
                "reason": row["reason"],
                "created_at": row["created_at"].isoformat(),
            }
        )

    accepted: dict[str, list[Json]] = defaultdict(list)
    op = schema.order_policies
    policy_query = select(op).where(op.c.order_id.in_(order_ids)).order_by(op.c.policy)
    for row in conn.execute(policy_query).mappings():
        accepted[row["order_id"]].append(
            {
                "policy": row["policy"],
                "version": row["version"],
                "accepted_at": row["accepted_at"].isoformat(),
            }
        )
    returns: dict[str, list[Json]] = defaultdict(list)
    for row in conn.execute(select(rt).where(rt.c.order_id.in_(order_ids)).order_by(rt.c.id)):
        returns[row.order_id].append(
            {
                "id": row.id,
                "skus": row.skus,
                "reason": row.reason,
                "status": row.status,
                "return_shipping_cents": row.return_shipping_cents,
                "label_url": row.label_url,
                "created_at": row.created_at.isoformat(),
                "received_at": _iso(row.received_at),
            }
        )

    result = {}
    for row in conn.execute(select(o).where(o.c.id.in_(order_ids))).mappings():
        result[row["id"]] = {
            "id": row["id"],
            "customer_id": row["customer_id"],
            "status": row["status"],
            "placed_at": row["placed_at"].isoformat(),
            "currency": "USD",
            "subtotal_cents": row["subtotal_cents"],
            "shipping_cents": row["shipping_cents"],
            "tax_cents": row["tax_cents"],
            "total_cents": row["total_cents"],
            "shipping_address": row["shipping_address"],
            "cancelled_at": _iso(row["cancelled_at"]),
            "line_items": lines[row["id"]],
            "fulfillments": fulfillments[row["id"]],
            "refunds": refunds[row["id"]],
            "returns": returns[row["id"]],
            "accepted_policies": accepted[row["id"]],
        }
    return result


def _iso(value: Any) -> str | None:
    return value.isoformat() if value is not None else None


telemetry.setup("chargeresolve-store")
app = create_app()
