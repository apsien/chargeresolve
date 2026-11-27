"""Test disputes in Stripe for the Stripe merchant (`make stripe-seed`): test-mode payments
for orders the seed reserved for it, with Stripe's dispute test payment methods, so Stripe
opens real test disputes on them a few seconds later. No card numbers are handled.

Each payment is for an order's total, with its order id in the payment's metadata, which
the bridge reads. An order already paid in Stripe is skipped, so running it again pays the
next reserved orders.

uv run python -m chargeresolve_stripe.seed [--count 3]
"""

import argparse
import hashlib
import json
import sys
from typing import Any

import stripe
from sqlalchemy import create_engine, select

from chargeresolve_processor import schema as processor_schema
from chargeresolve_processor.settings import Settings as ProcessorSettings
from chargeresolve_store import schema as store_schema
from chargeresolve_store.settings import Settings as StoreSettings
from chargeresolve_stripe.settings import Settings

# Stripe's test payment methods that open a dispute, by the reason Stripe gives it, in turn.
DISPUTING = (
    ("pm_card_createDisputeProductNotReceived", "product_not_received"),
    ("pm_card_createDispute", "fraudulent"),
)


def reserved_orders(merchant: str) -> list[dict[str, Any]]:
    """The orders reserved for the merchant by `make seed`, with their totals."""
    processor = create_engine(ProcessorSettings().database_url)
    store = create_engine(StoreSettings().database_url)
    try:
        with processor.connect() as conn:
            r = processor_schema.reserved_orders
            ids = conn.scalars(select(r.c.order_id).where(r.c.merchant == merchant)).all()
        with store.connect() as conn:
            o = store_schema.orders
            rows = conn.execute(
                select(o.c.id, o.c.total_cents).where(o.c.id.in_(ids)).order_by(o.c.id)
            )
            return [dict(row._mapping) for row in rows]
    finally:
        processor.dispose()
        store.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--count", type=int, default=3)
    args = parser.parse_args()
    settings = Settings()
    if settings.test_secret_key is None:
        sys.exit("STRIPE_TEST_SECRET_KEY isn't set: add your Stripe test-mode secret key to .env")
    key = settings.test_secret_key.get_secret_value()
    if not key.startswith("sk_test_"):
        sys.exit("STRIPE_TEST_SECRET_KEY must be a test-mode key (sk_test_...)")
    client = stripe.StripeClient(key, max_network_retries=2)
    orders = reserved_orders(settings.merchant)
    if not orders:
        sys.exit(f"No orders are reserved for {settings.merchant}: run make seed first")
    made = 0
    for order in orders:
        if made == args.count:
            break
        query = f"metadata['order_id']:'{order['id']}'"
        if client.v1.charges.search({"query": query, "limit": 1}).data:
            continue  # already paid in Stripe
        method, reason = DISPUTING[made % len(DISPUTING)]
        params: Any = {
            "amount": order["total_cents"],
            "currency": "usd",
            "payment_method": method,
            # Stripe chooses the payment methods now; no redirects, so a card confirms at once.
            "automatic_payment_methods": {"enabled": True, "allow_redirects": "never"},
            "confirm": True,
            "description": f"Order {order['id']}",
            "metadata": {"order_id": order["id"], "merchant": settings.merchant},
        }
        # Keyed by the request too: Stripe refuses a key reused with other parameters.
        digest = hashlib.sha256(json.dumps(params, sort_keys=True).encode()).hexdigest()[:12]
        intent = client.v1.payment_intents.create(
            params, {"idempotency_key": f"stripe-seed:{order['id']}:{digest}"}
        )
        print(
            f"Paid order {order['id']} ({order['total_cents'] / 100:.2f} USD): {intent.id}, "
            f"{intent.status}; Stripe opens a {reason} dispute on it"
        )
        made += 1
    print(
        f"Stripe: {made} test payments for {settings.merchant}"
        + ("" if made else " (every reserved order is already paid; make seed reserves new ones)")
    )


if __name__ == "__main__":
    main()
