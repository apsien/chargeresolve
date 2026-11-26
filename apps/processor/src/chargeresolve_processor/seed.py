"""Seeds the simulated systems (`make seed`): the store's orders, the processor's charges,
and disputes whose deciding facts are planted in the store's data.

uv run python -m chargeresolve_processor.seed [--seed 42] [--customers 500] [--orders 2000]
    [--merchant larkfield-outdoor]

Each run replaces both systems' data, for the sample merchant, and only when its merchant.yaml
marks its store and processor as simulated: otherwise it is skipped, or refused when named
with --merchant. The same seed and sizes always give the same orders,
charges, disputes, and facts; dates are relative to now, so they move with the day.

Each dispute is one scenario. Its facts name their sources as the tools return them
(order:, tracking:, refund:, return:, charge:), and its hidden rule says what evidence wins
it (issuer.py); both go to the processor's `planted` table, which its API never returns.
"""

import argparse
import random
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml
from sqlalchemy import Engine, create_engine

from chargeresolve_processor import schema
from chargeresolve_processor.settings import Settings
from chargeresolve_store import seed as store_seed
from chargeresolve_store.generator import HUBS, Dataset, generate
from chargeresolve_store.settings import Settings as StoreSettings

Row = dict[str, Any]

MERCHANT = "larkfield-outdoor"
STORE = "outdoor"
EVIDENCE_DAYS = 21
RETURN_WINDOW_DAYS = 30
CARD_BRANDS = ("visa", "mastercard", "amex", "discover")

# Scenario -> (reason code, number of disputes). Winnable ones first in each code.
SCENARIOS = {
    "delivered": ("product_not_received", 4),
    "refunded_before_dispute": ("product_not_received", 2),
    "delivered_elsewhere": ("product_not_received", 2),
    "not_delivered": ("product_not_received", 2),
    "credit_already_given": ("credit_not_processed", 3),
    "return_not_received": ("credit_not_processed", 3),
    "return_received": ("credit_not_processed", 2),
}
# Disputes whose charge's billing address check failed: a fact, not decisive here.
ADDRESS_MISMATCHES = 3


@dataclass
class Seeded:
    charges: list[Row]
    disputes: list[Row]
    planted: list[Row]


def plant(data: Dataset, rng: random.Random, now: datetime) -> Seeded:
    """Charges for the store's orders, then disputes on chosen orders, changing `data` to
    plant each dispute's facts."""
    charges = _charges(data, rng)
    charge_of = {c["order_id"]: c for c in charges}
    picker = _Picker(data, rng, now)
    cases: list[tuple[str, str, Row, list[Row], Row]] = []
    for scenario, (reason_code, count) in SCENARIOS.items():
        for _ in range(count):
            order = picker.take(scenario)
            facts, rule = _plant(scenario, order, data, rng, now)
            cases.append((scenario, reason_code, order, facts, rule))
    rng.shuffle(cases)  # so a dispute's id says nothing of its scenario

    disputes, planted = [], []
    mismatched = set(rng.sample(range(len(cases)), ADDRESS_MISMATCHES))
    for n, (scenario, reason_code, order, facts, rule) in enumerate(cases):
        dispute_id = f"dp_{n + 1:04d}"
        charge = charge_of[order["id"]]
        charge["refunded_cents"] = sum(
            r["amount_cents"] for r in data.refunds if r["order_id"] == order["id"]
        )
        facts = facts + _history(order, charge, charges, data)
        if n in mismatched:
            charge["address_check"] = "fail"
            facts.append(_fact(f"charge:{charge['id']}", "billing address check failed", False))
        created_at = now - timedelta(days=rng.uniform(1, 6))
        disputes.append(
            {
                "id": dispute_id,
                "merchant": MERCHANT,
                "charge_id": charge["id"],
                "order_id": order["id"],
                "amount_cents": charge["amount_cents"],
                "currency": "usd",
                "reason_code": reason_code,
                "status": "needs_response",
                "closed_by": None,
                "created_at": created_at,
                "evidence_due_by": created_at + timedelta(days=EVIDENCE_DAYS),
                "decided_at": None,
            }
        )
        planted.append(
            {"dispute_id": dispute_id, "scenario": scenario, "rule": rule, "facts": facts}
        )
    return Seeded(charges, disputes, planted)


class _Picker:
    """Orders that fit each scenario, each used once."""

    def __init__(self, data: Dataset, rng: random.Random, now: datetime):
        refunded = {r["order_id"] for r in data.refunds}
        regulars = set(data.scenarios.get("frequent_refunder", []))
        shipped = {f["order_id"]: f for f in data.fulfillments}

        def delivered(low: float, high: float) -> list[Row]:
            return [
                o
                for o in data.orders
                if o["status"] == "delivered"
                and o["id"] not in refunded
                and o["customer_id"] not in regulars
                and low <= (now - shipped[o["id"]]["delivered_at"]).days <= high
            ]

        lost = [
            o
            for o in data.orders
            if o["id"] in data.scenarios["lost_shipment"] and o["id"] not in refunded
        ]
        self._pools = {
            "recent": rng.sample(delivered(5, 60), 8),
            "older": rng.sample(delivered(45, 120), 8),
            "lost": rng.sample(lost, 4),
        }
        self._pool_of = {
            "delivered": "recent",
            "delivered_elsewhere": "recent",
            "refunded_before_dispute": "lost",
            "not_delivered": "lost",
            "credit_already_given": "older",
            "return_not_received": "older",
            "return_received": "older",
        }

    def take(self, scenario: str) -> Row:
        return self._pools[self._pool_of[scenario]].pop()


def _plant(
    scenario: str, order: Row, data: Dataset, rng: random.Random, now: datetime
) -> tuple[list[Row], Row]:
    """Plants the scenario's facts in the store's data; returns them and the hidden rule."""
    order_id = order["id"]
    fulfillment = next(f for f in data.fulfillments if f["order_id"] == order_id)
    events = [e for e in data.tracking_events if e["fulfillment_id"] == fulfillment["id"]]
    last = events[-1]
    last_source = f"tracking:{fulfillment['id']}:{last['seq']}"
    lost = _rule(False)

    if scenario == "delivered":
        facts = [_fact(last_source, f"delivered to {last['location']}, the order's city", True)]
        return facts, _rule(
            True, [last_source], "shipping_tracking_number", fulfillment["tracking_number"]
        )

    if scenario == "delivered_elsewhere":
        address = order["shipping_address"]
        home = f"{address['city']}, {address['region']}"
        elsewhere = rng.choice([hub for hub in HUBS if hub != home])
        for event in events:
            if event["status"] in ("out_for_delivery", "delivered"):
                event["location"] = elsewhere
        return [_fact(last_source, f"delivered to {elsewhere}, not {home}", True)], lost

    if scenario == "not_delivered":
        facts = [
            _fact(last_source, f"tracking stopped at {last['location']}: never delivered", True)
        ]
        return facts, lost

    if scenario in ("refunded_before_dispute", "credit_already_given"):
        if scenario == "credit_already_given":
            base = fulfillment["delivered_at"] + timedelta(days=rng.uniform(5, 15))
        else:
            base = now - timedelta(days=rng.uniform(8, 12))
        refund = {
            "id": f"{order_id}-R1",
            "order_id": order_id,
            "amount_cents": order["total_cents"],
            "reason": "lost" if scenario == "refunded_before_dispute" else "returned",
            "created_at": min(base, now - timedelta(days=7)),
        }
        data.refunds.append(refund)
        source = f"refund:{refund['id']}"
        return [_fact(source, "refunded in full before the dispute", True)], _rule(True, [source])

    # Returns: started after delivery; received within the window or never.
    started = fulfillment["delivered_at"] + timedelta(days=rng.uniform(3, 10))
    received = scenario == "return_received"
    item = {
        "id": f"{order_id}-RT1",
        "order_id": order_id,
        "skus": fulfillment["skus"],
        "reason": "changed_mind",
        "status": "received" if received else "label_created",
        "return_shipping_cents": 0,
        "label_url": f"https://labels.example/{order_id}-RT1.pdf",
        "created_at": started,
        "received_at": started + timedelta(days=rng.uniform(4, 9)) if received else None,
    }
    data.returns.append(item)
    source = f"return:{item['id']}"
    if received:
        return [_fact(source, "return received, no refund given", True)], lost
    facts = [_fact(source, "return label created, items never received", True)]
    return facts, _rule(True, [source], "refund_refusal_explanation")


def _history(order: Row, charge: Row, charges: list[Row], data: Dataset) -> list[Row]:
    """The customer's most recent earlier delivered order on the same card, if any."""
    placed = {o["id"]: o for o in data.orders}
    earlier = [
        c
        for c in charges
        if c["card_fingerprint"] == charge["card_fingerprint"]
        and c["created_at"] < charge["created_at"]
        and placed[c["order_id"]]["status"] == "delivered"
    ]
    if not earlier:
        return []
    latest = max(earlier, key=lambda c: c["created_at"])
    return [
        _fact(f"order:{latest['order_id']}", "earlier undisputed order on the same card", False)
    ]


def _charges(data: Dataset, rng: random.Random) -> list[Row]:
    """One charge per order that wasn't cancelled; one card per customer."""
    cards = {}
    for customer in data.customers:
        cards[customer["id"]] = (
            rng.choice(CARD_BRANDS),
            f"{rng.randrange(10_000):04d}",
            f"fp_{rng.getrandbits(48):012x}",
        )
    charges = []
    for order in data.orders:
        if order["status"] == "cancelled":
            continue
        brand, last4, fingerprint = cards[order["customer_id"]]
        charges.append(
            {
                "id": f"ch_{order['id']}",
                "merchant": MERCHANT,
                "order_id": order["id"],
                "amount_cents": order["total_cents"],
                "refunded_cents": sum(
                    r["amount_cents"] for r in data.refunds if r["order_id"] == order["id"]
                ),
                "currency": "usd",
                "card_brand": brand,
                "card_last4": last4,
                "card_fingerprint": fingerprint,
                "address_check": "pass",
                "cvc_check": "pass",
                "created_at": order["placed_at"],
            }
        )
    return charges


def _fact(source: str, what: str, decisive: bool) -> Row:
    return {"source": source, "what": what, "decisive": decisive}


def _rule(
    winnable: bool,
    any_of_sources: list[str] | None = None,
    field: str | None = None,
    value: str | None = None,
) -> Row:
    return {
        "winnable": winnable,
        "any_of_sources": any_of_sources or [],
        "field": field,
        "value": value,
    }


def load(engine: Engine, seeded: Seeded) -> None:
    schema.metadata.drop_all(engine)
    schema.metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(schema.charges.insert(), seeded.charges)
        conn.execute(schema.disputes.insert(), seeded.disputes)
        conn.execute(schema.planted.insert(), seeded.planted)


def seed_all(seed: int = 42, customers: int = 500, orders: int = 2000) -> tuple[Dataset, Seeded]:
    """Replaces the store's and the processor's data with a fresh seed (also for the evals,
    which read the planted facts it returns)."""
    now = datetime.now(UTC)
    data = generate(STORE, seed=seed, now=now, customers=customers, orders=orders)
    seeded = plant(data, random.Random(seed), now)

    store_url = StoreSettings().database_url
    store_seed.ensure_database(store_url)
    store_engine = create_engine(store_url)
    store_seed.load(store_engine, [data])
    store_engine.dispose()

    processor_url = Settings().database_url
    store_seed.ensure_database(processor_url)
    engine = create_engine(processor_url)
    load(engine, seeded)
    engine.dispose()
    return data, seeded


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--customers", type=int, default=500)
    parser.add_argument("--orders", type=int, default=2000)
    parser.add_argument("--merchant", help="refuse, rather than skip, if it isn't simulated")
    args = parser.parse_args()

    why = _not_simulated(args.merchant or MERCHANT)
    if why is not None:
        if args.merchant:
            sys.exit(f"Not seeded: {why}")
        print(f"Skipped: {why}")
        return
    data, seeded = seed_all(args.seed, args.customers, args.orders)
    counts: dict[str, int] = {}
    for dispute in seeded.disputes:
        counts[dispute["reason_code"]] = counts.get(dispute["reason_code"], 0) + 1
    print(
        f"Store: {len(data.orders)} orders, {len(data.refunds)} refunds, "
        f"{len(data.returns)} returns. Processor: {len(seeded.charges)} charges, "
        f"{len(seeded.disputes)} disputes ({', '.join(f'{k} {v}' for k, v in counts.items())})."
    )


def _not_simulated(merchant: str, merchants_dir: Path = Path("config/merchants")) -> str | None:
    """Why the merchant's systems can't be seeded, or None: the seed's data is the sample
    merchant's, and only systems marked simulated in its merchant.yaml are replaced."""
    if merchant != MERCHANT:
        return f"the seed's data is for {MERCHANT}, not {merchant}"
    path = merchants_dir / merchant / "merchant.yaml"
    simulated = (yaml.safe_load(path.read_text()) or {}).get("simulated", {})
    if not (simulated.get("store") and simulated.get("processor")):
        return f"{path} doesn't mark its store and processor as simulated"
    return None


if __name__ == "__main__":
    main()
