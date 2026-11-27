"""The store's MCP server: the read-only order, product, and policy tools an AI agent may
use, at /mcp.

Streamable HTTP, stateless, so any of the store's tasks can answer any request. Each tool
calls the store's own REST handlers in-process, so its data, refusals, and injected faults
are the REST API's. The tools return views made for an agent: no name, email, phone, or
street address, and the day counts that time limits need. A refusal is a tool error whose
text is JSON with the store's code: {"code": "order_not_found", "message": "..."};
"unavailable" when the store couldn't answer.

Each store has its own bearer token, which also says which store the caller is.
"""

import hmac
import json
from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Any

import httpx2
from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp_types import ToolAnnotations
from pydantic import BaseModel, Field
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

Json = dict[str, Any]

TRACKING_EVENTS_SHOWN = 5
RECENT_ORDERS = 10

READ = ToolAnnotations(read_only_hint=True, open_world_hint=False)
OrderId = Annotated[str, Field(description="The order number, e.g. LO-101734.")]


# What the read tools return.


class Item(BaseModel):
    sku: str
    name: str
    quantity: int
    unit_price: str
    final_sale: bool


class ShipmentSummary(BaseModel):
    shipment_id: str
    carrier: str
    tracking_number: str
    status: str
    items: list[str]
    shipped_at: str | None
    estimated_delivery: str | None
    delivered_at: str | None
    days_since_delivery: int | None


class RefundSummary(BaseModel):
    refund_id: str
    amount: str
    reason: str
    date: str | None


class ReturnSummary(BaseModel):
    return_id: str
    items: list[str]
    reason: str
    status: str
    return_shipping: str
    started_on: str | None
    received_on: str | None


class AcceptedPolicy(BaseModel):
    policy_id: str  # the policy's name: returns, refunds, shipping
    version: str
    accepted_on: str | None


class OrderView(BaseModel):
    order_id: str
    customer_id: str
    checked_on: str
    status: str
    placed_at: str | None
    cancelled_at: str | None
    items: list[Item]
    subtotal: str
    shipping: str
    tax: str
    total: str
    ships_to: str
    shipments: list[ShipmentSummary]
    items_not_yet_shipped: list[str]
    refunds: list[RefundSummary]
    returns: list[ReturnSummary]
    accepted_policies: list[AcceptedPolicy]  # accepted by the customer at checkout


class ProductView(BaseModel):
    sku: str
    name: str
    category: str
    description: str  # as the product page showed it
    price: str
    final_sale: bool
    warranty_months: int


class PolicyView(BaseModel):
    policy_id: str  # the policy's name
    version: str
    effective_from: str
    text: str


class TrackingEvent(BaseModel):
    event_id: str
    date: str
    status: str
    location: str | None
    description: str


class ShipmentTracking(BaseModel):
    shipment_id: str
    carrier: str
    tracking_number: str | None
    status: str
    items: list[str]
    shipped_at: str | None
    estimated_delivery: str | None
    delivered_at: str | None
    days_since_delivery: int | None
    days_since_last_update: int | None
    recent_events: list[TrackingEvent]


class TrackingView(BaseModel):
    order_id: str
    order_status: str
    checked_on: str
    shipments: list[ShipmentTracking]
    items_not_yet_shipped: list[str]


class OrderSummary(BaseModel):
    order_id: str
    placed_at: str | None
    status: str
    items: list[str]
    total: str


class RecentOrders(BaseModel):
    checked_on: str
    orders: list[OrderSummary]


def create_mcp_app(rest: ASGIApp, tokens: Mapping[str, str]) -> Starlette:
    """The MCP server as an ASGI app, served at its root. `rest` is the store's REST app;
    `tokens` maps each store to its bearer token."""
    stores = {token: store for store, token in tokens.items()}
    client = httpx2.AsyncClient(transport=httpx2.ASGITransport(app=rest), base_url="http://store")
    server = MCPServer("store", instructions="The store's orders, for dispute agents.")

    def store_of(ctx: Context) -> str:
        # The token was checked before the request got here (BearerToken).
        header = (ctx.headers or {}).get("authorization", "")
        return stores[header.removeprefix("Bearer ")]

    async def call(method: str, path: str, **kwargs: Any) -> Json:
        response = await client.request(method, path, **kwargs)
        if response.status_code in (200, 201):
            result: Json = response.json()
            return result
        if response.status_code == 404:
            what = response.json().get("detail", "not found")
            code = "order_not_found" if what == "order not found" else "not_found"
            raise _refused(code, f"No such {what.removesuffix(' not found')}.")
        if response.status_code == 409:
            error = response.json()["error"]
            raise _refused(error["code"], error["message"])
        if response.status_code == 422:
            raise _refused("invalid_request", "The request isn't valid.")
        raise _refused("unavailable", f"The store couldn't answer ({response.status_code}).")

    @server.tool(
        description=(
            "An order's status, items, totals, shipments (carrier and tracking number), returns, "
            "refunds, and the policies the customer accepted at checkout, with the date it was "
            "checked and the days since each delivery. No customer contact details."
        ),
        annotations=READ,
    )
    async def get_order(order_id: OrderId, ctx: Context) -> OrderView:
        order = await call("GET", f"/stores/{store_of(ctx)}/orders/{order_id}")
        return _order_view(order, datetime.now(UTC))

    @server.tool(
        description=(
            "Carrier, tracking number, estimated delivery, and recent tracking events for an "
            "order's shipments, with the days since the last tracking update."
        ),
        annotations=READ,
    )
    async def get_shipment_tracking(order_id: OrderId, ctx: Context) -> TrackingView:
        order = await call("GET", f"/stores/{store_of(ctx)}/orders/{order_id}")
        return _tracking_view(order, datetime.now(UTC))

    @server.tool(
        description=(
            "A product as the store's product page described it: name, category, "
            "description, price, whether it was final sale, and its warranty."
        ),
        annotations=READ,
    )
    async def get_product(
        sku: Annotated[str, Field(description="The product's SKU, e.g. LO-TNT-0101.")],
        ctx: Context,
    ) -> ProductView:
        data = await call("GET", f"/stores/{store_of(ctx)}/products/{sku}")
        return ProductView(
            sku=data["sku"],
            name=data["name"],
            category=data["category"],
            description=data["description"],
            price=_money(data["price_cents"]),
            final_sale=data["final_sale"],
            warranty_months=data["warranty_months"],
        )

    @server.tool(
        description=(
            "One of the store's policies, as customers accept it at checkout: its text, "
            "version, and the date it took effect. An order shows which versions its "
            "customer accepted."
        ),
        annotations=READ,
    )
    async def get_policy(
        name: Annotated[str, Field(description="The policy: returns, refunds, or shipping.")],
        ctx: Context,
    ) -> PolicyView:
        data = await call("GET", f"/stores/{store_of(ctx)}/policies/{name}")
        return PolicyView(
            policy_id=data["name"],
            version=data["version"],
            effective_from=data["effective_from"],
            text=data["text"],
        )

    @server.tool(
        description="A customer's most recent orders: order number, date, status, items, total.",
        annotations=READ,
    )
    async def list_recent_orders(
        customer_id: Annotated[str, Field(description="The customer's id.")], ctx: Context
    ) -> RecentOrders:
        data = await call(
            "GET",
            f"/stores/{store_of(ctx)}/customers/{customer_id}/orders",
            params={"limit": RECENT_ORDERS},
        )
        now = datetime.now(UTC)
        return RecentOrders(
            checked_on=now.date().isoformat(),
            orders=[
                OrderSummary(
                    order_id=order["id"],
                    placed_at=_day(order["placed_at"]),
                    status=order["status"],
                    items=[line["name"] for line in order["line_items"]],
                    total=_money(order["total_cents"]),
                )
                for order in data["orders"]
            ],
        )

    app = server.streamable_http_app(
        streamable_http_path="/",
        stateless_http=True,
        json_response=True,
        # Not reachable from browsers, and every request needs a store's token, so the
        # Host check against DNS rebinding isn't needed (it would refuse the services' names).
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    app.add_middleware(BearerToken, tokens=frozenset(stores))
    return app


class BearerToken:
    """Refuses a request without one of the stores' tokens (401)."""

    def __init__(self, app: ASGIApp, tokens: frozenset[str]):
        self.app = app
        self.tokens = [token.encode() for token in tokens]

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            given = dict(scope["headers"]).get(b"authorization", b"")
            if not any(hmac.compare_digest(given, b"Bearer " + token) for token in self.tokens):
                response = JSONResponse({"error": "a store's bearer token is required"}, 401)
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


def _refused(code: str, message: str) -> ToolError:
    return ToolError(json.dumps({"code": code, "message": message}))


def _order_view(order: Json, now: datetime) -> OrderView:
    address = order["shipping_address"]
    return OrderView(
        order_id=order["id"],
        customer_id=order["customer_id"],
        checked_on=now.date().isoformat(),
        status=order["status"],
        placed_at=_day(order["placed_at"]),
        cancelled_at=_day(order["cancelled_at"]),
        items=[
            Item(
                sku=line["sku"],
                name=line["name"],
                quantity=line["quantity"],
                unit_price=_money(line["unit_price_cents"]),
                final_sale=line["final_sale"],
            )
            for line in order["line_items"]
        ],
        subtotal=_money(order["subtotal_cents"]),
        shipping=_money(order["shipping_cents"]),
        tax=_money(order["tax_cents"]),
        total=_money(order["total_cents"]),
        ships_to=f"{address['city']}, {address['region']}",
        shipments=[
            ShipmentSummary(
                shipment_id=f["id"],
                carrier=f["carrier"],
                tracking_number=f["tracking_number"],
                status=f["status"],
                items=_names(order, f["skus"]),
                shipped_at=_day(f["shipped_at"]),
                estimated_delivery=_day(f["estimated_delivery"]),
                delivered_at=_day(f["delivered_at"]),
                days_since_delivery=_days(now, f["delivered_at"]),
            )
            for f in order["fulfillments"]
        ],
        items_not_yet_shipped=_unshipped(order),
        refunds=[
            RefundSummary(
                refund_id=r["id"],
                amount=_money(r["amount_cents"]),
                reason=r["reason"],
                date=_day(r["created_at"]),
            )
            for r in order["refunds"]
        ],
        returns=[
            ReturnSummary(
                return_id=r["id"],
                items=_names(order, r["skus"]),
                reason=r["reason"],
                status=r["status"],
                return_shipping=_money(r["return_shipping_cents"]),
                started_on=_day(r["created_at"]),
                received_on=_day(r["received_at"]),
            )
            for r in order["returns"]
        ],
        accepted_policies=[
            AcceptedPolicy(
                policy_id=p["policy"], version=p["version"], accepted_on=_day(p["accepted_at"])
            )
            for p in order["accepted_policies"]
        ],
    )


def _tracking_view(order: Json, now: datetime) -> TrackingView:
    shipments = []
    for f in order["fulfillments"]:
        events = f["tracking_events"]
        shipments.append(
            ShipmentTracking(
                shipment_id=f["id"],
                carrier=f["carrier"],
                tracking_number=f["tracking_number"],
                status=f["status"],
                items=_names(order, f["skus"]),
                shipped_at=_day(f["shipped_at"]),
                estimated_delivery=_day(f["estimated_delivery"]),
                delivered_at=_day(f["delivered_at"]),
                days_since_delivery=_days(now, f["delivered_at"]),
                days_since_last_update=_days(now, events[-1]["occurred_at"] if events else None),
                recent_events=[
                    TrackingEvent(
                        event_id=f"{f['id']}:{e['seq']}",
                        date=_parse(e["occurred_at"]).isoformat(timespec="minutes"),
                        status=e["status"],
                        location=e["location"],
                        description=e["description"],
                    )
                    for e in events[-TRACKING_EVENTS_SHOWN:]
                ],
            )
        )
    return TrackingView(
        order_id=order["id"],
        order_status=order["status"],
        checked_on=now.date().isoformat(),
        shipments=shipments,
        items_not_yet_shipped=_unshipped(order),
    )


def _unshipped(order: Json) -> list[str]:
    shipped = {sku for f in order["fulfillments"] for sku in f["skus"]}
    return [line["name"] for line in order["line_items"] if line["sku"] not in shipped]


def _names(order: Json, skus: list[str]) -> list[str]:
    names = {line["sku"]: line["name"] for line in order["line_items"]}
    return [names.get(sku, sku) for sku in skus]


def _money(cents: int) -> str:
    return f"{Decimal(cents) / 100:.2f} USD"


def _parse(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _day(value: str | None) -> str | None:
    if value is None:
        return None
    return value[:10]


def _days(now: datetime, value: str | None) -> int | None:
    return (now - _parse(value)).days if value else None
