"""The carrier's MCP server: a shipment's tracking and proof of delivery, at /mcp.

Streamable HTTP, stateless. Each tool calls the carrier's own REST handlers in-process. A
refusal is a tool error whose text is JSON with a code: {"code": "not_found", "message":
"..."}; "unavailable" when the carrier couldn't answer.

Each merchant calls with its own account's bearer token.
"""

import hmac
import json
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Annotated, Any

import httpx2
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp_types import ToolAnnotations
from pydantic import BaseModel, Field
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

Json = dict[str, Any]

READ = ToolAnnotations(read_only_hint=True, open_world_hint=False)
TrackingNumber = Annotated[
    str, Field(description="The shipment's tracking number, as the order shows it.")
]


class TrackingEvent(BaseModel):
    event_id: str  # <shipment_id>:<seq>
    date: str
    status: str  # label_created, in_transit, out_for_delivery, delivered
    location: str | None
    description: str


class TrackingView(BaseModel):
    tracking_number: str
    shipment_id: str
    service: str
    ship_to: str  # the city and state on the label
    status: str
    checked_on: str
    events: list[TrackingEvent]  # every event, oldest first


class ProofOfDelivery(BaseModel):
    pod_id: str  # the shipment's id: its proof of delivery is cited as pod:<pod_id>
    tracking_number: str
    delivered_at: str
    location: str
    signed_by: str | None  # none when left without a signature
    signature_url: str | None
    photo_url: str  # the doorstep photo
    document_url: str  # the carrier's proof-of-delivery document


def create_mcp_app(rest: ASGIApp, tokens: Mapping[str, str]) -> Starlette:
    """The MCP server as an ASGI app, served at its root. `rest` is the carrier's REST app;
    `tokens` maps each merchant to its account's bearer token."""
    client = httpx2.AsyncClient(transport=httpx2.ASGITransport(app=rest), base_url="http://carrier")
    server = MCPServer("carrier", instructions="A shipping carrier's tracking service.")

    async def call(path: str) -> Json:
        response = await client.get(path)
        if response.status_code == 200:
            result: Json = response.json()
            return result
        if response.status_code == 404:
            raise _refused("not_found", response.json().get("detail", "Not found."))
        raise _refused("unavailable", f"The carrier couldn't answer ({response.status_code}).")

    @server.tool(
        description=(
            "A shipment's tracking: the service, the city it was addressed to, its status, and "
            "every tracking event with its time, status, and place."
        ),
        annotations=READ,
    )
    async def get_tracking(tracking_number: TrackingNumber) -> TrackingView:
        data = await call(f"/tracking/{tracking_number}")
        return TrackingView(
            tracking_number=data["tracking_number"],
            shipment_id=data["shipment_id"],
            service=data["service"],
            ship_to=data["ship_to_city"],
            status=data["status"],
            checked_on=datetime.now(UTC).date().isoformat(),
            events=[
                TrackingEvent(
                    event_id=e["event_id"],
                    date=e["occurred_at"][:16],
                    status=e["status"],
                    location=e["location"],
                    description=e["description"],
                )
                for e in data["events"]
            ],
        )

    @server.tool(
        description=(
            "A delivered shipment's proof of delivery: when and where it was delivered, who "
            "signed for it if anyone, and links to the signature image, the doorstep photo, "
            "and the carrier's proof-of-delivery document. Not every delivery has one."
        ),
        annotations=READ,
    )
    async def get_proof_of_delivery(tracking_number: TrackingNumber) -> ProofOfDelivery:
        data = await call(f"/tracking/{tracking_number}/proof-of-delivery")
        return ProofOfDelivery(
            pod_id=data["shipment_id"],
            tracking_number=data["tracking_number"],
            delivered_at=data["delivered_at"][:16],
            location=data["location"],
            signed_by=data["signed_by"],
            signature_url=data["signature_url"],
            photo_url=data["photo_url"],
            document_url=data["document_url"],
        )

    app = server.streamable_http_app(
        streamable_http_path="/",
        stateless_http=True,
        json_response=True,
        # Not reachable from browsers, and every request needs a token, so the Host check
        # against DNS rebinding isn't needed (it would refuse the services' names).
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    app.add_middleware(BearerToken, tokens=frozenset(tokens.values()))
    return app


class BearerToken:
    """Refuses a request without one of the merchants' tokens (401)."""

    def __init__(self, app: ASGIApp, tokens: frozenset[str]):
        self.app = app
        self.tokens = [token.encode() for token in tokens]

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            given = dict(scope["headers"]).get(b"authorization", b"")
            if not any(hmac.compare_digest(given, b"Bearer " + token) for token in self.tokens):
                response = JSONResponse({"error": "a merchant's bearer token is required"}, 401)
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


def _refused(code: str, message: str) -> ToolError:
    return ToolError(json.dumps({"code": code, "message": message}))
