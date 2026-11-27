"""The Stripe bridge, with Stripe faked: the processor's tools with the same schemas, Stripe's
disputes and charges in the processor's shapes, and answering a dispute: evidence as text
and PDFs, submitted once under our key, the text limit, and accepting."""

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from chargeresolve_adapters.mcp import differences, load_pins
from chargeresolve_processor.mcp_server import Refusal
from chargeresolve_stripe import pdf
from chargeresolve_stripe.backend import TEXT_LIMIT, StripeBackend
from chargeresolve_stripe.main import create_app
from chargeresolve_stripe.settings import Settings
from chargeresolve_stripe.stripe_api import LiveStripe, NotFound

Json = dict[str, Any]
PINS = Path(__file__).parents[3] / "config" / "mcp"
MERCHANT = "larkfield-outdoor-stripe"
TOKEN = "t-stripe"
NOW = int(datetime.now(UTC).timestamp())
DAY = 86_400


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _charge(charge_id: str, order_id: str, *, created: int = NOW - DAY, **more: Any) -> Json:
    return {
        "id": charge_id,
        "amount": 8400,
        "amount_refunded": 0,
        "created": created,
        "disputed": False,
        "metadata": {"order_id": order_id},
        "payment_method_details": {
            "card": {
                "brand": "visa",
                "last4": "0259",
                "fingerprint": "fp_1",
                "checks": {"address_line1_check": None, "cvc_check": "pass"},
            }
        },
        **more,
    }


def _dispute(dispute_id: str, *, status: str = "needs_response", **more: Any) -> Json:
    return {
        "id": dispute_id,
        "amount": 8400,
        "currency": "usd",
        "created": NOW - 3600,
        "reason": "product_not_received",
        "status": status,
        "charge": _charge("ch_1", "LO-100123"),
        "evidence_details": {"due_by": NOW + 7 * DAY, "submission_count": 0},
        "metadata": {},
        **more,
    }


class FakeStripe:
    def __init__(self) -> None:
        self.disputes = {"du_1": _dispute("du_1")}
        self.charges = {
            "ch_1": _charge("ch_1", "LO-100123"),
            "ch_2": _charge("ch_2", "LO-100124", disputed=True),
        }
        self.uploads: list[tuple[str, bytes]] = []
        self.updates: list[tuple[str, Json, str]] = []
        self.closed: list[str] = []

    async def list_disputes(self, created_gte: int | None) -> list[Json]:
        return [
            d for d in self.disputes.values() if created_gte is None or d["created"] >= created_gte
        ]

    async def get_dispute(self, dispute_id: str) -> Json:
        if dispute_id not in self.disputes:
            raise NotFound(f"No such dispute: '{dispute_id}'")
        return self.disputes[dispute_id]

    async def update_dispute(self, dispute_id: str, params: Json, idempotency_key: str) -> Json:
        self.updates.append((dispute_id, params, idempotency_key))
        d = self.disputes[dispute_id]
        d["metadata"] = {**d["metadata"], **params.get("metadata", {})}
        if params.get("submit"):
            d["status"] = "under_review"
            d["evidence_details"]["submission_count"] += 1
        return d

    async def close_dispute(self, dispute_id: str) -> Json:
        self.closed.append(dispute_id)
        self.disputes[dispute_id]["status"] = "lost"
        return self.disputes[dispute_id]

    async def get_charge(self, charge_id: str) -> Json:
        return self.charges[charge_id]

    async def charges_by_card(self, fingerprint: str) -> list[Json]:
        return list(self.charges.values())

    async def upload(self, name: str, document: bytes) -> str:
        self.uploads.append((name, document))
        return f"file_{len(self.uploads)}"


def _evidence() -> Json:
    return {
        "shipping_carrier": {"text": "UPS", "sources": ["tracking:LO-100123-F1:6"]},
        "customer_communication": {
            "text": "The customer wrote that the parcel arrived.",
            "sources": ["message:cv_00001:2"],
        },
        "duplicate_charge_id": {"text": "The other charge", "sources": ["charge:ch_2"]},
    }


SOURCES = {
    "tracking:LO-100123-F1:6": {
        "label": "Tracking event 6: 2026-11-12, delivered, Portland, OR",
        "document_url": None,
    },
    "message:cv_00001:2": {"label": "Message from the customer, 2026-11-14: “Got it”"},
}


@pytest.mark.anyio
async def test_disputes_are_shown_in_the_processors_shape() -> None:
    stripe = FakeStripe()
    stripe.disputes["du_0"] = _dispute("du_0", status="warning_needs_response", created=NOW - 7200)

    listed = await StripeBackend(stripe, MERCHANT).list_disputes(MERCHANT, None)

    assert [d["id"] for d in listed] == ["du_0", "du_1"]  # oldest first
    d = listed[1]
    assert (d["status"], d["closed_by"], d["submission"]) == ("needs_response", None, None)
    assert (d["charge_id"], d["order_id"], d["amount_cents"]) == ("ch_1", "LO-100123", 8400)
    assert d["reason"] == "The customer says they didn't receive the order."
    assert d["evidence_due_by"] == datetime.fromtimestamp(NOW + 7 * DAY, UTC).isoformat()


@pytest.mark.anyio
async def test_listing_since_a_time_asks_stripe_from_that_second() -> None:
    stripe = FakeStripe()
    since = datetime.fromtimestamp(NOW - 3600, UTC).isoformat()

    listed = await StripeBackend(stripe, MERCHANT).list_disputes(MERCHANT, since)
    later = await StripeBackend(stripe, MERCHANT).list_disputes(
        MERCHANT, (datetime.fromtimestamp(NOW, UTC)).isoformat()
    )

    assert [d["id"] for d in listed] == ["du_1"] and later == []


@pytest.mark.anyio
async def test_a_charge_has_no_ip_address_and_its_cards_other_charges() -> None:
    charge = await StripeBackend(FakeStripe(), MERCHANT).get_charge(MERCHANT, "ch_1")

    assert charge["ip_address"] is None
    assert (charge["address_check"], charge["cvc_check"]) == ("unchecked", "pass")
    assert [(o["id"], o["disputed"]) for o in charge["other_charges_same_card"]] == [("ch_2", True)]


@pytest.mark.anyio
async def test_evidence_goes_as_text_and_pdfs_under_our_key() -> None:
    stripe = FakeStripe()

    answer = await StripeBackend(stripe, MERCHANT).submit_evidence(
        MERCHANT, "du_1", _evidence(), "du_1:round-1", SOURCES
    )

    [(dispute_id, params, key)] = stripe.updates
    assert (dispute_id, key, params["submit"]) == ("du_1", "du_1:round-1", True)
    fields = params["evidence"]
    assert fields["shipping_carrier"] == "UPS"
    assert fields["duplicate_charge_id"] == "ch_2"  # the charge it cites
    names = [name for name, _ in stripe.uploads]
    assert names == ["customer_communication.pdf", "shipping.pdf", "records.pdf"]
    assert fields["customer_communication"] == "file_1"
    assert fields["shipping_documentation"] == "file_2"
    assert fields["uncategorized_file"] == "file_3"
    assert all(document.startswith(b"%PDF") for _, document in stripe.uploads)
    assert params["metadata"]["idempotency_key"] == "du_1:round-1"
    assert answer["status"] == "under_review"
    assert answer["submission"]["idempotency_key"] == "du_1:round-1"


@pytest.mark.anyio
async def test_evidence_is_submitted_once() -> None:
    stripe = FakeStripe()
    bridge = StripeBackend(stripe, MERCHANT)
    first = await bridge.submit_evidence(MERCHANT, "du_1", _evidence(), "du_1:round-1", {})

    again = await bridge.submit_evidence(MERCHANT, "du_1", _evidence(), "du_1:round-1", {})
    with pytest.raises(Refusal) as changed:
        await bridge.submit_evidence(
            MERCHANT, "du_1", {"uncategorized_text": {"text": "x"}}, "du_1:round-1", {}
        )
    with pytest.raises(Refusal) as other_key:
        await bridge.submit_evidence(MERCHANT, "du_1", _evidence(), "du_1:round-2", {})

    assert again == first and len(stripe.updates) == 1
    assert changed.value.code == "idempotency_key_reused"
    assert other_key.value.code == "already_submitted"


@pytest.mark.anyio
async def test_a_submission_made_in_stripes_dashboard_counts() -> None:
    stripe = FakeStripe()
    stripe.disputes["du_1"].update(
        status="under_review", evidence_details={"due_by": NOW + DAY, "submission_count": 1}
    )
    bridge = StripeBackend(stripe, MERCHANT)

    shown = await bridge.get_dispute(MERCHANT, "du_1")
    with pytest.raises(Refusal) as refused:
        await bridge.submit_evidence(MERCHANT, "du_1", _evidence(), "du_1:round-1", {})

    assert shown["submission"] == {"idempotency_key": None, "submitted_at": None}
    assert refused.value.code == "already_submitted"


@pytest.mark.anyio
async def test_more_text_than_stripe_takes_is_refused_before_anything_is_sent() -> None:
    stripe = FakeStripe()
    long = {"uncategorized_text": {"text": "x" * (TEXT_LIMIT + 1), "sources": []}}

    with pytest.raises(Refusal) as refused:
        await StripeBackend(stripe, MERCHANT).submit_evidence(MERCHANT, "du_1", long, "k", {})

    assert refused.value.code == "too_long" and stripe.updates == [] and stripe.uploads == []


@pytest.mark.anyio
async def test_an_accepted_dispute_is_lost_closed_by_the_merchant() -> None:
    stripe = FakeStripe()
    bridge = StripeBackend(stripe, MERCHANT)

    accepted = await bridge.accept_dispute(MERCHANT, "du_1")
    again = await bridge.accept_dispute(MERCHANT, "du_1")

    assert (accepted["status"], accepted["closed_by"]) == ("lost", "merchant")
    assert again["closed_by"] == "merchant" and stripe.closed == ["du_1"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("count", "due", "closed_by"),
    [(1, NOW + DAY, "issuer"), (0, NOW - DAY, "deadline"), (0, NOW + DAY, "merchant")],
)
async def test_who_closed_a_lost_dispute(count: int, due: int, closed_by: str) -> None:
    stripe = FakeStripe()
    stripe.disputes["du_1"].update(
        status="lost", evidence_details={"due_by": due, "submission_count": count}
    )

    shown = await StripeBackend(stripe, MERCHANT).get_dispute(MERCHANT, "du_1")

    assert shown["closed_by"] == closed_by


@pytest.mark.anyio
async def test_another_merchant_and_an_unknown_dispute_are_not_found() -> None:
    bridge = StripeBackend(FakeStripe(), MERCHANT)

    with pytest.raises(Refusal) as other:
        await bridge.get_dispute("larkfield-outdoor", "du_1")
    with pytest.raises(Refusal) as unknown:
        await bridge.get_dispute(MERCHANT, "du_9")

    assert other.value.code == unknown.value.code == "not_found"


def test_only_a_test_mode_key_is_accepted() -> None:
    with pytest.raises(ValueError, match="test-mode"):
        LiveStripe("sk_live_" + "0" * 24)


def test_a_pdf_takes_any_text() -> None:
    section = pdf.Section("Delivery", "Delivered — “signed” … é 中", [("Proof", "https://x")])

    document = pdf.render("Shipping and delivery", "Dispute du_1", [section])

    assert document.startswith(b"%PDF") and len(document) > 500


@pytest.fixture
async def app() -> AsyncIterator[FastAPI]:
    app = create_app(Settings(mcp_tokens={MERCHANT: TOKEN}, test_secret_key=None), FakeStripe())
    async with app.router.lifespan_context(app):
        yield app


def _client(app: FastAPI) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app),
        base_url="http://stripe",
        headers={"Authorization": f"Bearer {TOKEN}"},
    )


@pytest.mark.anyio
async def test_the_tools_are_the_processors_and_as_reviewed(app: FastAPI) -> None:
    async with (
        _client(app) as http,
        Client(streamable_http_client("/mcp/", http_client=http)) as client,
    ):
        listed = (await client.list_tools()).tools

    assert differences(load_pins(PINS / "stripe.json"), listed) == {}
    processor = json.loads((PINS / "processor.json").read_text())["tools"]
    assert json.loads((PINS / "stripe.json").read_text())["tools"] == processor


@pytest.mark.anyio
async def test_a_dispute_through_mcp(app: FastAPI) -> None:
    async with (
        _client(app) as http,
        Client(streamable_http_client("/mcp/", http_client=http)) as client,
    ):
        result = await client.call_tool("get_dispute", {"dispute_id": "du_1"})
        missing = await client.call_tool("get_dispute", {"dispute_id": "du_9"})

    shown = result.structured_content
    assert shown is not None and shown["order_id"] == "LO-100123" and shown["days_left"] in (6, 7)
    assert missing.is_error and '"not_found"' in missing.content[0].text  # type: ignore[union-attr]
