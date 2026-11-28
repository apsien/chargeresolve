"""A processor's MCP server: a merchant's disputes and charges, and answering a dispute, at
/mcp.

Streamable HTTP, stateless. The tools are the same for every processor, so the agents and
the graph don't change with it: each tool asks a Backend, which returns the processor's
records in one shape (the simulated processor's REST API's; the Stripe bridge maps Stripe's
to it). Amounts are shown as "12.34 USD", with the days left before a dispute's deadline. A
refusal is a tool error whose text is JSON with the processor's code: {"code":
"already_submitted", "message": "..."}; "unavailable" when the processor couldn't answer.

Each merchant has its own bearer token, which also says which merchant the caller is.
"""

import hmac
import json
from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Any, Protocol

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

from chargeresolve_processor.models import Evidence

Json = dict[str, Any]

READ = ToolAnnotations(read_only_hint=True, open_world_hint=False)
ANSWER = ToolAnnotations(
    read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=False
)

DisputeId = Annotated[str, Field(description="The dispute's id, e.g. dp_0001.")]
ChargeId = Annotated[
    str, Field(description="The charge's id, e.g. ch_LO-100123 (the charge for order LO-100123).")
]


class Refusal(Exception):
    """The processor refuses, with a code; nothing was changed."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


class Backend(Protocol):
    """A processor's records for one merchant, in the simulated processor's REST shapes:
    a dispute {id, status, closed_by, submission, reason_code, reason, amount_cents,
    charge_id, order_id, created_at, evidence_due_by, decided_at}, a charge {id, order_id,
    amount_cents, refunded_cents, created_at, card_brand, card_last4, card_fingerprint,
    address_check, cvc_check, ip_address, other_charges_same_card}. Raises Refusal."""

    async def list_disputes(self, merchant: str, created_since: str | None) -> list[Json]: ...

    async def get_dispute(self, merchant: str, dispute_id: str) -> Json: ...

    async def get_charge(self, merchant: str, charge_id: str) -> Json: ...

    async def submit_evidence(
        self, merchant: str, dispute_id: str, evidence: Json, key: str, sources: Json
    ) -> Json: ...

    async def accept_dispute(self, merchant: str, dispute_id: str) -> Json: ...


class SourceLabel(BaseModel):
    label: str = Field(
        max_length=300,
        description="What the source is, for a reader: e.g. 'Tracking event 4: 12 Nov, "
        "delivered, Portland OR'.",
    )
    document_url: str | None = Field(
        default=None, max_length=500, description="A document the source links to, if any."
    )


class SubmissionView(BaseModel):
    idempotency_key: str | None  # none when submitted outside ChargeResolve
    submitted_at: str | None


class DisputeView(BaseModel):
    dispute_id: str
    status: str  # needs_response, under_review, won, lost (Stripe's)
    closed_by: str | None  # merchant (accepted), issuer (decided), deadline; none while open
    submission: SubmissionView | None  # the evidence submitted, if any
    reason_code: str
    reason: str
    amount: str
    charge_id: str
    order_id: str
    opened_on: str
    opened_at: str  # an ISO date-time
    evidence_due_by: str  # an ISO date-time
    days_left: int | None  # none once closed
    decided_on: str | None
    # 2 when the processor reopened a lost first round for another response; the submission
    # and deadline are the round's.
    round: int = 1


class DisputeList(BaseModel):
    checked_on: str
    disputes: list[DisputeView]


class ChargeSummary(BaseModel):
    charge_id: str
    order_id: str
    amount: str
    refunded: str
    charged_on: str
    ip_address: str | None  # none when the processor doesn't record it
    disputed: bool


class ChargeView(BaseModel):
    charge_id: str
    order_id: str
    amount: str
    refunded: str
    charged_on: str
    card_brand: str
    card_last4: str
    card_fingerprint: str
    address_check: str  # pass, fail, unavailable, unchecked: the billing address check
    cvc_check: str  # pass, fail, unavailable, unchecked
    ip_address: str | None  # where the order was placed from; none when not recorded
    other_charges_same_card: list[ChargeSummary]  # the 25 most recent


class RestBackend:
    """The simulated processor's REST API, called in-process."""

    def __init__(self, rest: ASGIApp):
        self._client = httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=rest), base_url="http://processor"
        )

    async def list_disputes(self, merchant: str, created_since: str | None) -> list[Json]:
        params = {"created_since": created_since} if created_since else {}
        data = await self._call("GET", f"/merchants/{merchant}/disputes", params=params)
        disputes: list[Json] = data["disputes"]
        return disputes

    async def get_dispute(self, merchant: str, dispute_id: str) -> Json:
        return await self._call("GET", f"/merchants/{merchant}/disputes/{dispute_id}")

    async def get_charge(self, merchant: str, charge_id: str) -> Json:
        return await self._call("GET", f"/merchants/{merchant}/charges/{charge_id}")

    async def submit_evidence(
        self, merchant: str, dispute_id: str, evidence: Json, key: str, sources: Json
    ) -> Json:
        # The simulated processor takes text for every field: the sources' labels are for
        # processors that render documents.
        return await self._call(
            "POST",
            f"/merchants/{merchant}/disputes/{dispute_id}/evidence",
            json={"evidence": evidence},
            headers={"Idempotency-Key": key},
        )

    async def accept_dispute(self, merchant: str, dispute_id: str) -> Json:
        return await self._call("POST", f"/merchants/{merchant}/disputes/{dispute_id}/accept")

    async def _call(self, method: str, path: str, **kwargs: Any) -> Json:
        response = await self._client.request(method, path, **kwargs)
        if response.status_code in (200, 201):
            result: Json = response.json()
            return result
        if response.status_code == 404:
            raise Refusal("not_found", response.json().get("detail", "Not found."))
        if response.status_code == 409:
            error = response.json()["error"]
            raise Refusal(error["code"], error["message"])
        if response.status_code == 422:
            raise Refusal("invalid_request", "The request isn't valid.")
        raise Refusal("unavailable", f"The processor couldn't answer ({response.status_code}).")


def create_mcp_app(rest: ASGIApp, tokens: Mapping[str, str]) -> Starlette:
    """The simulated processor's MCP server. `rest` is its REST app; `tokens` maps each
    merchant to its bearer token."""
    return create_processor_mcp_app(RestBackend(rest), tokens, "processor")


def create_processor_mcp_app(backend: Backend, tokens: Mapping[str, str], name: str) -> Starlette:
    """A processor's MCP server as an ASGI app, served at its root, over `backend`."""
    merchants = {token: merchant for merchant, token in tokens.items()}
    server = MCPServer(name, instructions="A merchant's card disputes and charges.")

    def merchant_of(ctx: Context) -> str:
        # The token was checked before the request got here (BearerToken).
        header = (ctx.headers or {}).get("authorization", "")
        return merchants[header.removeprefix("Bearer ")]

    async def answer(call: Any) -> Any:
        try:
            return await call
        except Refusal as exc:
            raise ToolError(json.dumps({"code": exc.code, "message": exc.message})) from None

    @server.tool(
        description=(
            "The merchant's disputes, oldest first: reason code, amount, status, and the "
            "deadline for evidence. Only those opened at or after created_since, when given."
        ),
        annotations=READ,
    )
    async def list_disputes(
        ctx: Context,
        created_since: Annotated[
            str | None, Field(description="An ISO date-time, e.g. 2026-11-20T00:00:00Z.")
        ] = None,
    ) -> DisputeList:
        data = await answer(backend.list_disputes(merchant_of(ctx), created_since))
        now = datetime.now(UTC)
        return DisputeList(
            checked_on=now.date().isoformat(), disputes=[_dispute_view(d, now) for d in data]
        )

    @server.tool(
        description=(
            "A dispute: why the customer disputed the charge (reason code), the amount, the "
            "charge and order it is for, its status and who closed it, the deadline and days "
            "left to submit evidence, and the submission, if evidence was submitted. Round 2 "
            "when a lost first decision was reopened for another response."
        ),
        annotations=READ,
    )
    async def get_dispute(dispute_id: DisputeId, ctx: Context) -> DisputeView:
        data = await answer(backend.get_dispute(merchant_of(ctx), dispute_id))
        return _dispute_view(data, datetime.now(UTC))

    @server.tool(
        description=(
            "A charge: amount and refunds, the card's brand, last four digits, and "
            "fingerprint, the billing address and CVC checks, the IP address the order was "
            "placed from (when the processor records it), and the other charges on the same "
            "card with whether each was disputed. Never a full card number."
        ),
        annotations=READ,
    )
    async def get_charge(charge_id: ChargeId, ctx: Context) -> ChargeView:
        data = await answer(backend.get_charge(merchant_of(ctx), charge_id))
        return ChargeView(
            charge_id=data["id"],
            order_id=data["order_id"],
            amount=_money(data["amount_cents"]),
            refunded=_money(data["refunded_cents"]),
            charged_on=data["created_at"][:10],
            card_brand=data["card_brand"],
            card_last4=data["card_last4"],
            card_fingerprint=data["card_fingerprint"],
            address_check=data["address_check"],
            cvc_check=data["cvc_check"],
            ip_address=data["ip_address"],
            other_charges_same_card=[
                ChargeSummary(
                    charge_id=o["id"],
                    order_id=o["order_id"],
                    amount=_money(o["amount_cents"]),
                    refunded=_money(o["refunded_cents"]),
                    charged_on=o["created_at"][:10],
                    ip_address=o["ip_address"],
                    disputed=o["disputed"],
                )
                for o in data["other_charges_same_card"]
            ],
        )

    @server.tool(
        description=(
            "Submits the evidence for a dispute, once; the dispute goes under review, and the "
            "issuer decides it won or lost. Each field is text with the sources it rests on; "
            "sources gives each cited source's label, for processors that take documents. "
            "Repeating the same key with the same evidence returns the first result; a "
            "different key or different evidence is refused."
        ),
        annotations=ANSWER,
    )
    async def submit_evidence(
        dispute_id: DisputeId,
        evidence: Evidence,
        idempotency_key: Annotated[
            str, Field(description="A key for this submission, e.g. dp_0001:round-1.")
        ],
        ctx: Context,
        sources: Annotated[
            dict[str, SourceLabel] | None,
            Field(description="Each cited source id's label, e.g. {'tracking:LO-1-F1:4': ...}."),
        ] = None,
    ) -> DisputeView:
        labels = {k: v.model_dump() for k, v in (sources or {}).items()}
        data = await answer(
            backend.submit_evidence(
                merchant_of(ctx),
                dispute_id,
                evidence.model_dump(exclude_none=True),
                idempotency_key,
                labels,
            )
        )
        return _dispute_view(data, datetime.now(UTC))

    @server.tool(
        description="Accepts a dispute: the merchant doesn't contest it, the customer keeps "
        "the money, and the dispute is lost, closed by the merchant. Accepting it again "
        "returns it unchanged.",
        annotations=ANSWER,
    )
    async def accept_dispute(dispute_id: DisputeId, ctx: Context) -> DisputeView:
        data = await answer(backend.accept_dispute(merchant_of(ctx), dispute_id))
        return _dispute_view(data, datetime.now(UTC))

    app = server.streamable_http_app(
        streamable_http_path="/",
        stateless_http=True,
        json_response=True,
        # Not reachable from browsers, and every request needs a merchant's token, so the
        # Host check against DNS rebinding isn't needed (it would refuse the services' names).
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    app.add_middleware(BearerToken, tokens=frozenset(merchants))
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


def _dispute_view(data: Json, now: datetime) -> DisputeView:
    due = datetime.fromisoformat(data["evidence_due_by"])
    open_ = data["status"] == "needs_response"
    submitted = data.get("submission")
    return DisputeView(
        dispute_id=data["id"],
        status=data["status"],
        closed_by=data.get("closed_by"),
        submission=SubmissionView(**submitted) if submitted else None,
        reason_code=data["reason_code"],
        reason=data["reason"],
        amount=_money(data["amount_cents"]),
        charge_id=data["charge_id"],
        order_id=data["order_id"],
        opened_on=data["created_at"][:10],
        opened_at=data["created_at"],
        evidence_due_by=data["evidence_due_by"],
        days_left=max((due - now).days, 0) if open_ else None,
        decided_on=data["decided_at"][:10] if data["decided_at"] else None,
        round=data.get("round", 1),
    )


def _money(cents: int) -> str:
    return f"{Decimal(cents) / 100:.2f} USD"
