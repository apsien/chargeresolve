"""Seeds the simulated systems (`make seed`): the store's orders, the processor's charges,
and disputes whose deciding facts are planted in the store's data.

uv run python -m chargeresolve_processor.seed [--seed 42] [--customers 500] [--orders 2000]
    [--merchant larkfield-outdoor]

Each run replaces both systems' data, for the sample merchant, and only when its merchant.yaml
marks its store and processor as simulated: otherwise it is skipped, or refused when named
with --merchant. The same seed and sizes always give the same orders,
charges, disputes, and facts; dates are relative to the day's midnight (UTC), so a seed run at
any hour of a day gives the same data, and on another day the same data shifted by whole days.
(With the clock's time, which orders were 19 or 20 days old changed with the hour, and so did
which orders were disputed.)

A few recently delivered orders are reserved for the Stripe merchant (larkfield-outdoor-stripe):
the simulated processor gets no charge for them and the planter never picks them, and they go
to its `reserved_orders` table for `make stripe-seed`. They are delivered more recently than
any order the planter picks from, so reserving them changes nothing else in the seed.

Each dispute is one scenario. Its facts name their sources as the tools return them
(order:, tracking:, refund:, return:, charge:), and its hidden rule says what evidence wins
it (issuer.py); both go to the processor's `planted` table, which its API never returns.
"""

import argparse
import random
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml
from sqlalchemy import Engine, create_engine

from chargeresolve_carrier import seed as carrier_seed
from chargeresolve_carrier.settings import Settings as CarrierSettings
from chargeresolve_processor import schema
from chargeresolve_processor.settings import Settings
from chargeresolve_store import seed as store_seed
from chargeresolve_store.generator import HUBS, Dataset, generate
from chargeresolve_store.settings import Settings as StoreSettings
from chargeresolve_support import seed as support_seed
from chargeresolve_support.seed import SupportData
from chargeresolve_support.settings import Settings as SupportSettings

Row = dict[str, Any]

MERCHANT = "larkfield-outdoor"
STRIPE_MERCHANT = "larkfield-outdoor-stripe"
RESERVED = 6  # orders reserved for the Stripe merchant
RESERVED_DAYS = (1, 9)  # delivered this many days ago: before the planter's youngest pool
STORE = "outdoor"
EVIDENCE_DAYS = 21
RETURN_WINDOW_DAYS = 30
CARD_BRANDS = ("visa", "mastercard", "amex", "discover")

# Scenario -> (reason code, number of disputes). Winnable ones first in each code.
SCENARIOS = {
    "delivered": ("product_not_received", 4),
    "delivered_signed": ("product_not_received", 1),
    "refunded_before_dispute": ("product_not_received", 2),
    "delivered_elsewhere": ("product_not_received", 2),
    "not_delivered": ("product_not_received", 2),
    "credit_already_given": ("credit_not_processed", 3),
    "return_not_received": ("credit_not_processed", 3),
    "return_received": ("credit_not_processed", 2),
    "said_it_was_fine": ("product_unacceptable", 2),
    "no_complaint_no_return": ("product_unacceptable", 1),
    "reported_damaged": ("product_unacceptable", 1),
    "same_card_history": ("fraudulent", 2),
    "checks_failed_elsewhere": ("fraudulent", 2),
    "two_orders": ("duplicate", 2),
    "charged_twice": ("duplicate", 1),
}
# Disputes whose charge's billing address check failed: a fact, not decisive here.
ADDRESS_MISMATCHES = 3


@dataclass
class Seeded:
    charges: list[Row]
    disputes: list[Row]
    planted: list[Row]
    reserved: list[str] = field(default_factory=list)  # order ids, for the Stripe merchant
    signed: dict[str, str] = field(default_factory=dict)  # shipment id -> who signed
    support: SupportData = field(default_factory=SupportData)


@dataclass
class _Planting:
    """What planting works on: the store's data, the charges, and the support desk's and
    carrier's planted facts."""

    data: Dataset
    rng: random.Random
    now: datetime
    charges: list[Row]
    support: SupportData
    signed: dict[str, str] = field(default_factory=dict)
    disputed_charge: dict[str, Row] = field(default_factory=dict)  # order id -> charge

    def charge_of(self, order_id: str) -> Row:
        return next(c for c in self.charges if c["order_id"] == order_id)


def plant(data: Dataset, rng: random.Random, now: datetime) -> Seeded:
    """Charges for the store's orders, then disputes on chosen orders, changing `data` (and
    planting conversations and signatures) to plant each dispute's facts."""
    reserved = reserve(data, now)
    charges = _charges(data, rng, skip=set(reserved))
    ctx = _Planting(data, rng, now, charges, SupportData())
    picker = _Picker(data, rng, now)
    cases: list[tuple[str, str, Row, list[Row], Row]] = []
    for scenario, (reason_code, count) in SCENARIOS.items():
        for _ in range(count):
            order = picker.take(scenario)
            facts, rule = _plant(scenario, order, ctx)
            cases.append((scenario, reason_code, order, facts, rule))
    rng.shuffle(cases)  # so a dispute's id says nothing of its scenario

    disputes, planted = [], []
    mismatched = set(rng.sample(range(len(cases)), ADDRESS_MISMATCHES))
    for n, (scenario, reason_code, order, facts, rule) in enumerate(cases):
        dispute_id = f"dp_{n + 1:04d}"
        charge = ctx.disputed_charge.get(order["id"]) or ctx.charge_of(order["id"])
        if charge["id"] == f"ch_{order['id']}":
            charge["refunded_cents"] = sum(
                r["amount_cents"] for r in data.refunds if r["order_id"] == order["id"]
            )
        facts = facts + _history(order, charge, charges, data)
        if n in mismatched and charge["address_check"] == "pass":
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
    return Seeded(charges, disputes, planted, reserved, ctx.signed, ctx.support)


def reserve(data: Dataset, now: datetime) -> list[str]:
    """The orders reserved for the Stripe merchant: delivered RESERVED_DAYS ago (more
    recently than the planter's pools), never refunded, not a planted scenario's, and not a
    frequent refunder's; the first RESERVED by id. Draws nothing from the seed's random
    numbers, so the rest of the seed is the same with or without them."""
    refunded = {r["order_id"] for r in data.refunds}
    scenario = {i for ids in data.scenarios.values() for i in ids}
    shipped = {f["order_id"]: f for f in data.fulfillments}
    low, high = RESERVED_DAYS
    fits = [
        o["id"]
        for o in data.orders
        if o["status"] == "delivered"
        and o["id"] not in refunded
        and o["id"] not in scenario
        and o["customer_id"] not in scenario
        and shipped.get(o["id"], {}).get("delivered_at") is not None
        and low <= (now - shipped[o["id"]]["delivered_at"]).days <= high
    ]
    return sorted(fits)[:RESERVED]


class _Picker:
    """Orders that fit each scenario, each used once. The pools' delivery ages don't
    overlap, so no order is picked twice."""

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
            "recent": rng.sample(delivered(10, 19), 14),
            "settled": rng.sample(delivered(20, 44), 6),  # time for a conversation before
            "older": rng.sample(delivered(45, 120), 8),
            "lost": rng.sample(lost, 4),
        }
        self._pool_of = {
            "delivered": "recent",
            "delivered_signed": "recent",
            "delivered_elsewhere": "recent",
            "refunded_before_dispute": "lost",
            "not_delivered": "lost",
            "credit_already_given": "older",
            "return_not_received": "older",
            "return_received": "older",
            "said_it_was_fine": "settled",
            "no_complaint_no_return": "recent",
            "reported_damaged": "settled",
            "same_card_history": "settled",
            "checks_failed_elsewhere": "recent",
            "two_orders": "recent",
            "charged_twice": "recent",
        }

    def take(self, scenario: str) -> Row:
        return self._pools[self._pool_of[scenario]].pop()


def _plant(scenario: str, order: Row, ctx: _Planting) -> tuple[list[Row], Row]:
    """Plants the scenario's facts; returns them and the hidden rule."""
    data, rng, now = ctx.data, ctx.rng, ctx.now
    order_id = order["id"]
    fulfillment = next(f for f in data.fulfillments if f["order_id"] == order_id)
    events = [e for e in data.tracking_events if e["fulfillment_id"] == fulfillment["id"]]
    last = events[-1]
    last_source = f"tracking:{fulfillment['id']}:{last['seq']}"
    pod_source = f"pod:{fulfillment['id']}"
    lost = _rule(False)

    if scenario == "delivered":
        facts = [_fact(last_source, f"delivered to {last['location']}, the order's city", True)]
        return facts, _rule(
            True, [last_source], "shipping_tracking_number", fulfillment["tracking_number"]
        )

    if scenario == "delivered_signed":
        customer = next(c for c in data.customers if c["id"] == order["customer_id"])
        signer = f"{customer['first_name'][0]}. {customer['last_name']}"
        ctx.signed[fulfillment["id"]] = signer
        facts = [_fact(pod_source, f"signed for by {signer} at {last['location']}", True)]
        return facts, _rule(True, [pod_source], value=signer)

    if scenario in ("delivered_elsewhere", "checks_failed_elsewhere"):
        address = order["shipping_address"]
        home = f"{address['city']}, {address['region']}"
        elsewhere = rng.choice([hub for hub in HUBS if hub != home])
        for event in events:
            if event["status"] in ("out_for_delivery", "delivered"):
                event["location"] = elsewhere
        moved = _fact(last_source, f"delivered to {elsewhere}, not {home}", True)
        if scenario == "delivered_elsewhere":
            return [moved], lost
        charge = ctx.charge_of(order_id)
        charge["address_check"] = "fail"
        moved["decisive"] = False
        failed = _fact(f"charge:{charge['id']}", "billing address check failed", True)
        return [failed, moved], lost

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

    if scenario in ("said_it_was_fine", "reported_damaged"):
        kind = "using_it" if scenario == "said_it_was_fine" else "damaged"
        at = fulfillment["delivered_at"] + timedelta(days=rng.uniform(1, 3))
        source = ctx.support.add(kind, order, data, at)
        if scenario == "said_it_was_fine":
            facts = [_fact(source, "the customer said it was great and they'd used it", True)]
            return facts, _rule(True, [source])
        return [_fact(source, "damage reported before the dispute, no reply", True)], lost

    if scenario == "no_complaint_no_return":
        facts = [_fact(last_source, "delivered; no return or complaint since", True)]
        return facts, _rule(True, [last_source, pod_source])

    if scenario in ("return_not_received", "return_received"):
        # Started after delivery; received within the window or never.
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

    charge = ctx.charge_of(order_id)
    if scenario == "same_card_history":
        sources = []
        for n, days in enumerate(sorted(rng.uniform(120, 365) for _ in range(2)), start=1):
            placed = charge["created_at"] - timedelta(days=days)
            earlier = _copy_order(order, ctx, placed, f"{order_id}-H{n}")
            sources.append(f"charge:{_copy_charge(charge, earlier, ctx)['id']}")
        facts = [
            _fact(sources[0], "earlier undisputed charge on the same card, same IP", True),
            _fact(sources[1], "another earlier undisputed charge on the same card", False),
        ]
        return facts, _rule(True, sources, min_sources=2)

    if scenario == "two_orders":
        placed = order["placed_at"] - timedelta(days=rng.uniform(1, 3))
        other = _copy_order(order, ctx, placed, f"{order_id}-B")
        other_charge = _copy_charge(charge, other, ctx)
        source = f"charge:{other_charge['id']}"
        facts = [_fact(source, f"a separate charge for a different order, {other['id']}", True)]
        rule = _rule(
            True, [source, f"order:{other['id']}"], "duplicate_charge_id", other_charge["id"]
        )
        return facts, rule

    if scenario != "charged_twice":
        raise ValueError(f"unknown scenario {scenario}")
    # The same order charged again minutes later, never refunded.
    second = {**charge, "id": f"{charge['id']}-2", "refunded_cents": 0}
    second["created_at"] = charge["created_at"] + timedelta(minutes=rng.uniform(1, 5))
    ctx.charges.append(second)
    ctx.disputed_charge[order_id] = second
    facts = [_fact(f"charge:{second['id']}", "the same order charged twice, not refunded", True)]
    return facts, lost


def _copy_order(order: Row, ctx: _Planting, placed_at: datetime, order_id: str) -> Row:
    """Another delivered order like `order`, by the same customer, placed at `placed_at`."""
    data, shift = ctx.data, placed_at - order["placed_at"]
    copy = {**order, "id": order_id, "placed_at": placed_at}
    data.orders.append(copy)
    data.order_lines += [
        {**line, "order_id": order_id}
        for line in data.order_lines
        if line["order_id"] == order["id"]
    ]
    data.order_policies += [
        {**p, "order_id": order_id, "accepted_at": placed_at}
        for p in data.order_policies
        if p["order_id"] == order["id"]
    ]
    for f in [f for f in data.fulfillments if f["order_id"] == order["id"]]:
        shipment_id = f"{order_id}-F1"
        data.fulfillments.append(
            {
                **f,
                "id": shipment_id,
                "order_id": order_id,
                "tracking_number": f"{f['tracking_number'][:-4]}{ctx.rng.randrange(10_000):04d}",
                "shipped_at": f["shipped_at"] + shift,
                "estimated_delivery": f["estimated_delivery"] + shift,
                "delivered_at": f["delivered_at"] + shift if f["delivered_at"] else None,
            }
        )
        data.tracking_events += [
            {**e, "fulfillment_id": shipment_id, "occurred_at": e["occurred_at"] + shift}
            for e in data.tracking_events
            if e["fulfillment_id"] == f["id"]
        ]
    return copy


def _copy_charge(charge: Row, order: Row, ctx: _Planting) -> Row:
    """The same card's charge for `order`, from the same IP address."""
    copy = {
        **charge,
        "id": f"ch_{order['id']}",
        "order_id": order["id"],
        "refunded_cents": 0,
        "created_at": order["placed_at"],
    }
    ctx.charges.append(copy)
    return copy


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


def _charges(data: Dataset, rng: random.Random, skip: set[str]) -> list[Row]:
    """One charge per order that wasn't cancelled or reserved for another processor; one
    card per customer."""
    cards = {}
    for customer in data.customers:
        cards[customer["id"]] = (
            rng.choice(CARD_BRANDS),
            f"{rng.randrange(10_000):04d}",
            f"fp_{rng.getrandbits(48):012x}",
            f"203.0.113.{rng.randrange(1, 255)}",  # a documentation range, never a real one
        )
    charges = []
    for order in data.orders:
        if order["status"] == "cancelled" or order["id"] in skip:
            continue
        brand, last4, fingerprint, ip = cards[order["customer_id"]]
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
                "ip_address": ip,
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
    min_sources: int = 1,
) -> Row:
    return {
        "winnable": winnable,
        "any_of_sources": any_of_sources or [],
        "min_sources": min_sources,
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
        if seeded.reserved:
            conn.execute(
                schema.reserved_orders.insert(),
                [{"order_id": o, "merchant": STRIPE_MERCHANT} for o in seeded.reserved],
            )


def midnight(at: datetime) -> datetime:
    """The seed's now: the start of `at`'s day, UTC."""
    return at.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)


def build_all(
    seed: int, customers: int, orders: int, now: datetime
) -> tuple[Dataset, Seeded, carrier_seed.CarrierData]:
    """Every simulated system's data for the seed, as of `now`, without loading it."""
    data = generate(STORE, seed=seed, now=now, customers=customers, orders=orders)
    rng = random.Random(seed)
    seeded = plant(data, rng, now)
    disputed = {d["order_id"] for d in seeded.disputes}
    ordinary = support_seed.generate(data, rng, skip=disputed)
    seeded.support.conversations += _renumbered(ordinary, len(seeded.support.conversations))
    seeded.support.messages += ordinary.messages
    known = {c["id"] for c in seeded.support.customers}
    seeded.support.customers += [c for c in ordinary.customers if c["id"] not in known]
    return data, seeded, carrier_seed.build(data, seeded.signed, rng)


def seed_all(seed: int = 42, customers: int = 500, orders: int = 2000) -> tuple[Dataset, Seeded]:
    """Replaces the simulated systems' data (store, processor, carrier, support desk) with a
    fresh seed, as of today's midnight (also for the evals, which read the planted facts it
    returns)."""
    data, seeded, carrier = build_all(seed, customers, orders, midnight(datetime.now(UTC)))
    _load_into(CarrierSettings().database_url, lambda engine: carrier_seed.load(engine, carrier))
    _load_into(
        SupportSettings().database_url, lambda engine: support_seed.load(engine, seeded.support)
    )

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


def _load_into(database_url: str, loader: Callable[[Engine], None]) -> None:
    store_seed.ensure_database(database_url)
    engine = create_engine(database_url)
    try:
        loader(engine)
    finally:
        engine.dispose()


def _renumbered(support: SupportData, after: int) -> list[Row]:
    """The ordinary conversations, numbered after the planted ones (and their messages)."""
    ids = {c["id"]: f"cv_{after + n:05d}" for n, c in enumerate(support.conversations, start=1)}
    for message in support.messages:
        message["conversation_id"] = ids[message["conversation_id"]]
    return [{**c, "id": ids[c["id"]]} for c in support.conversations]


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
        f"{len(seeded.disputes)} disputes ({', '.join(f'{k} {v}' for k, v in counts.items())}). "
        f"Support: {len(seeded.support.conversations)} conversations. "
        f"Carrier: {len({f['tracking_number'] for f in data.fulfillments})} shipments. "
        f"Reserved for {STRIPE_MERCHANT}: {len(seeded.reserved)} orders."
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
