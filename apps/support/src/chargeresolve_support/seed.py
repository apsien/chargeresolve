"""The support desk's conversations, generated from templates by `make seed`
(chargeresolve_processor.seed), with no model: a share of the store's orders get an ordinary
conversation ("where is my order", "it arrived, thanks", "can I return this"), and the
disputes' scenarios plant the ones that decide them. Texts hold first names, never emails or
phone numbers. The desk knows the name of each customer who wrote in.
"""

import random
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import Engine

from chargeresolve_store.generator import Dataset
from chargeresolve_support import schema

Row = dict[str, Any]
SHARE = 0.08  # delivered orders with an ordinary conversation
STAFF = "Maya at Larkfield Support"

# Kind -> subject, then (sender, text) in order. {first}, {item}, {order}, {carrier}.
TEMPLATES: dict[str, tuple[str, list[tuple[str, str]]]] = {
    "where_is_my_order": (
        "Where is my order?",
        [
            ("customer", "Hi, my order {order} hasn't arrived yet. Can you check where it is?"),
            ("staff", "Hi {first}, it's on its way with {carrier}. It should be with you soon."),
        ],
    ),
    "arrived_thanks": (
        "Order arrived",
        [
            ("customer", "The {item} arrived today, thanks!"),
            ("staff", "Glad it got there, {first}. Enjoy it!"),
        ],
    ),
    "can_i_return": (
        "Returning an item",
        [
            ("customer", "Can I return the {item}? It isn't quite what I need."),
            (
                "staff",
                "Yes, {first}: unused items can be returned within 30 days of delivery. Start "
                "the return from your order page for a prepaid label.",
            ),
        ],
    ),
    # Planted: the customer says it was fine, and that they've been using it.
    "using_it": (
        "Question about my {item}",
        [
            (
                "customer",
                "Quick question about the {item}: how should I clean it? We've used it on two "
                "trips already and it's been great.",
            ),
            ("staff", "Thanks, {first}! Warm water and a mild soap, then let it dry fully."),
        ],
    ),
    # Planted: damage reported before the dispute, and no help given.
    "damaged": (
        "Item arrived damaged",
        [
            (
                "customer",
                "The {item} arrived damaged: the box was crushed and it's split along one "
                "side. Can you replace it?",
            ),
            ("staff", "Sorry to hear that, {first}. Could you send us a photo?"),
            ("customer", "I sent the photos the same day. A week later I still have no reply."),
        ],
    ),
}
ORDINARY = ("where_is_my_order", "arrived_thanks", "can_i_return")


@dataclass
class SupportData:
    customers: list[Row] = field(default_factory=list)
    conversations: list[Row] = field(default_factory=list)
    messages: list[Row] = field(default_factory=list)

    def add(self, kind: str, order: Row, data: Dataset, opened_at: datetime) -> str:
        """Adds a conversation of this kind about the order; returns the source id of its
        first customer message, the one that decides a planted scenario."""
        conversation_id = f"cv_{len(self.conversations) + 1:05d}"
        subject, lines = TEMPLATES[kind]
        values = _values(order, data)
        if all(c["id"] != order["customer_id"] for c in self.customers):
            customer = next(c for c in data.customers if c["id"] == order["customer_id"])
            self.customers.append({k: customer[k] for k in ("id", "first_name", "last_name")})
        self.conversations.append(
            {
                "id": conversation_id,
                "order_id": order["id"],
                "customer_id": order["customer_id"],
                "subject": subject.format(**values),
                "opened_at": opened_at,
                "closed_at": opened_at + timedelta(days=1) if kind != "damaged" else None,
            }
        )
        for seq, (sender, text) in enumerate(lines, start=1):
            self.messages.append(
                {
                    "conversation_id": conversation_id,
                    "seq": seq,
                    "sender": sender,
                    "sent_at": opened_at
                    + timedelta(hours=3 * (seq - 1) + (24 * 7 if seq == 3 else 0)),
                    "text": text.format(**values),
                }
            )
        return f"message:{conversation_id}:1"


def generate(data: Dataset, rng: random.Random, skip: set[str]) -> SupportData:
    """Ordinary conversations for a share of the delivered orders not in `skip` (the
    disputed ones, whose conversations are planted)."""
    support = SupportData()
    shipped = {f["order_id"]: f for f in data.fulfillments}
    for order in data.orders:
        if order["id"] in skip or order["status"] != "delivered" or rng.random() >= SHARE:
            continue
        delivered = shipped[order["id"]]["delivered_at"]
        kind = rng.choice(ORDINARY)
        opened = delivered - timedelta(days=1) if kind == "where_is_my_order" else delivered
        support.add(kind, order, data, opened + timedelta(hours=rng.uniform(2, 30)))
    return support


def load(engine: Engine, support: SupportData) -> None:
    schema.metadata.drop_all(engine)
    schema.metadata.create_all(engine)
    with engine.begin() as conn:
        if support.customers:
            conn.execute(schema.customers.insert(), support.customers)
        if support.conversations:
            conn.execute(schema.conversations.insert(), support.conversations)
        if support.messages:
            conn.execute(schema.messages.insert(), support.messages)


def _values(order: Row, data: Dataset) -> dict[str, str]:
    customer = next(c for c in data.customers if c["id"] == order["customer_id"])
    line = next(line for line in data.order_lines if line["order_id"] == order["id"])
    product = next(p for p in data.products if p["sku"] == line["sku"])
    shipment = next((f for f in data.fulfillments if f["order_id"] == order["id"]), None)
    return {
        "first": customer["first_name"],
        "item": product["name"],
        "order": order["id"],
        "carrier": shipment["carrier"] if shipment else "the carrier",
    }
