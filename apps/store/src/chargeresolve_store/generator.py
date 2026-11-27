"""Deterministic synthetic data for the simulated store, Larkfield Outdoor.

The same seed, store, sizes, and `now` always produce identical data. Dates are relative
to `now`, so freshly seeded data always has recent orders and shipments in flight.

Besides randomly generated orders, the generator plants specific scenarios that later
phases depend on (lost and delayed shipments, partial shipments, frequent refunders)
and reports them in `Dataset.scenarios`.
"""

import random
import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from faker import Faker

from chargeresolve_store.catalog import CATALOGS

Row = dict[str, Any]


@dataclass(frozen=True)
class Store:
    code: str
    prefix: str
    warehouse: str


STORES = {
    "outdoor": Store("outdoor", "LO", "Reno, NV"),
}

CARRIERS = ("UPS", "FedEx", "USPS")
HUBS = (
    "Salt Lake City, UT",
    "Denver, CO",
    "Chicago, IL",
    "Memphis, TN",
    "Louisville, KY",
    "Dallas, TX",
    "Atlanta, GA",
)
REFUND_REASONS = ("damaged in transit", "defective", "wrong size", "no longer needed")

FREE_SHIPPING_THRESHOLD_CENTS = 7500
STANDARD_SHIPPING_CENTS = 795
TAX_RATE = 0.08
CANCEL_RATE = 0.03
REFUND_RATE = 0.04

# Planted scenarios: name -> number of instances per store.
SCENARIO_COUNTS = {
    "lost_shipment": 6,
    "delayed_shipment": 8,
    "partial_shipment": 10,
    "processing": 6,  # placed in the last few hours, not shipped: can be cancelled or changed
    "frequent_refunder": 4,  # customers, each with 3 refunds in the last 90 days
}
FREQUENT_REFUNDER_REFUNDS = 3

POLICY_VERSION = "2026-03"
POLICY_EFFECTIVE = date(2026, 3, 1)
POLICIES = {
    "returns": (
        "Returns: unused items in their original packaging can be returned within 30 days of "
        "delivery. Start a return from your order page to get a prepaid label. Final-sale "
        "items can't be returned. Items that are used, damaged after delivery, or returned "
        "after 30 days are not accepted."
    ),
    "refunds": (
        "Refunds: we refund a return to the original card within 5 business days of receiving "
        "the items at our warehouse. A return that is started but never received is not "
        "refunded. Shipping costs are refunded only when the item arrived damaged or wrong. "
        "Damaged items must be reported within 7 days of delivery, with a photo."
    ),
    "shipping": (
        "Shipping: orders ship from Reno, NV within 2 business days, by UPS, FedEx, or USPS, "
        "with tracking. A package is delivered once the carrier records its delivery at the "
        "shipping address; we may require a signature for valuable orders. Report a missing "
        "package within 14 days of its delivery date."
    ),
}


@dataclass
class Dataset:
    products: list[Row] = field(default_factory=list)
    customers: list[Row] = field(default_factory=list)
    orders: list[Row] = field(default_factory=list)
    order_lines: list[Row] = field(default_factory=list)
    policies: list[Row] = field(default_factory=list)
    order_policies: list[Row] = field(default_factory=list)
    fulfillments: list[Row] = field(default_factory=list)
    tracking_events: list[Row] = field(default_factory=list)
    refunds: list[Row] = field(default_factory=list)
    returns: list[Row] = field(default_factory=list)
    # Scenario name -> order ids (customer ids for frequent_refunder).
    scenarios: dict[str, list[str]] = field(default_factory=dict)


@dataclass(frozen=True)
class _OrderSpec:
    placed_at: datetime
    customer: Row
    scenario: str | None


def generate(
    store: str,
    *,
    seed: int = 42,
    now: datetime,
    customers: int = 500,
    orders: int = 2000,
) -> Dataset:
    return _Generator(STORES[store], seed, now.replace(microsecond=0), customers, orders).run()


class _Generator:
    def __init__(self, store: Store, seed: int, now: datetime, n_customers: int, n_orders: int):
        self.store = store
        self.now = now
        self.n_customers = n_customers
        self.n_orders = n_orders
        self.rng = random.Random(f"{seed}:{store.code}")
        self.fake = Faker("en_US")
        self.fake.seed_instance(f"{seed}:{store.code}")
        self.data = Dataset(scenarios={name: [] for name in SCENARIO_COUNTS})

    def run(self) -> Dataset:
        self._products()
        self._policies()
        self._customers()
        specs = self._order_specs()
        # Build in chronological order so order ids increase with time, as in a real store.
        for seq, spec in enumerate(sorted(specs, key=lambda s: s.placed_at), start=1):
            self._order(seq, spec)
        return self.data

    # Catalog and customers

    def _products(self) -> None:
        for category in CATALOGS[self.store.code]:
            for n_model, model in enumerate(category.models, start=1):
                low, high = category.price_range
                price_cents = self.rng.randrange(low, high + 1, 5) * 100 - 5
                for n_variant, variant in enumerate(category.variants(), start=1):
                    name = f"{model} - {variant}" if variant else model
                    final_sale = self.rng.random() < 0.05
                    row: Row = {
                        "sku": f"{self.store.prefix}-{category.code}-{n_model:02d}{n_variant:02d}",
                        "store": self.store.code,
                        "name": name,
                        "description": _description(name, category.name, final_sale),
                        "category": category.name,
                        "price_cents": price_cents,
                        "final_sale": final_sale,
                        "warranty_months": category.warranty_months,
                    }
                    self.data.products.append(row)

    def _policies(self) -> None:
        for name, text in POLICIES.items():
            self.data.policies.append(
                {
                    "store": self.store.code,
                    "name": name,
                    "version": POLICY_VERSION,
                    "text": text,
                    "effective_from": POLICY_EFFECTIVE,
                }
            )

    def _customers(self) -> None:
        for i in range(1, self.n_customers + 1):
            first, last = self.fake.first_name(), self.fake.last_name()
            address = {
                "line1": self.fake.street_address(),
                "line2": self.fake.secondary_address() if self.rng.random() < 0.2 else None,
                "city": self.fake.city(),
                "region": self.fake.state_abbr(include_territories=False),
                "postal_code": self.fake.zipcode(),
                "country": "US",
            }
            self.data.customers.append(
                {
                    "id": f"{self.store.prefix}-C{100000 + i}",
                    "store": self.store.code,
                    # example.com is reserved for documentation; never a real mailbox.
                    "email": re.sub(r"[^a-z0-9.@]", "", f"{first}.{last}.{i}@example.com".lower()),
                    "first_name": first,
                    "last_name": last,
                    # 555-0100 to 555-0199 are reserved for fictional use.
                    "phone": f"+1-{self.rng.randint(201, 989)}-555-01{i % 100:02d}",
                    "address": address,
                    "created_at": self.now - timedelta(days=self.rng.uniform(200, 900)),
                }
            )

    # Orders

    def _order_specs(self) -> list[_OrderSpec]:
        days_ago = self._days_ago
        customers = self.data.customers
        specs: list[_OrderSpec] = []

        refunders = self.rng.sample(customers, SCENARIO_COUNTS["frequent_refunder"])
        for customer in refunders:
            self.data.scenarios["frequent_refunder"].append(customer["id"])
            for _ in range(FREQUENT_REFUNDER_REFUNDS):
                specs.append(_OrderSpec(days_ago(20, 80), customer, "refund_full"))

        windows = {
            "lost_shipment": (14, 25),
            "delayed_shipment": (7, 9),
            "partial_shipment": (4, 10),
            "processing": (0.02, 0.3),
        }
        for scenario, (low, high) in windows.items():
            for _ in range(SCENARIO_COUNTS[scenario]):
                specs.append(_OrderSpec(days_ago(low, high), self.rng.choice(customers), scenario))

        weights = [self.rng.choice((1, 1, 1, 2, 3, 5)) for _ in customers]
        for customer in self.rng.choices(customers, weights, k=self.n_orders - len(specs)):
            specs.append(_OrderSpec(days_ago(0, 180), customer, None))
        return specs

    def _order(self, seq: int, spec: _OrderSpec) -> None:
        order_id = f"{self.store.prefix}-{100000 + seq}"
        n_lines = self.rng.choices((1, 2, 3), (0.6, 0.3, 0.1))[0]
        if spec.scenario == "partial_shipment":
            n_lines = self.rng.choice((2, 3))
        products = self.rng.sample(self.data.products, n_lines)

        subtotal = 0
        skus = []
        for line_no, product in enumerate(products, start=1):
            quantity = self.rng.choices((1, 2), (0.85, 0.15))[0]
            subtotal += quantity * product["price_cents"]
            skus.append(product["sku"])
            self.data.order_lines.append(
                {
                    "order_id": order_id,
                    "line_no": line_no,
                    "sku": product["sku"],
                    "quantity": quantity,
                    "unit_price_cents": product["price_cents"],
                }
            )
        shipping = 0 if subtotal >= FREE_SHIPPING_THRESHOLD_CENTS else STANDARD_SHIPPING_CENTS
        tax = round(subtotal * TAX_RATE)
        order: Row = {
            "id": order_id,
            "store": self.store.code,
            "customer_id": spec.customer["id"],
            "status": "processing",
            "placed_at": spec.placed_at,
            "subtotal_cents": subtotal,
            "shipping_cents": shipping,
            "tax_cents": tax,
            "total_cents": subtotal + shipping + tax,
            "shipping_address": spec.customer["address"],
            "cancelled_at": None,
        }
        self.data.orders.append(order)
        for policy in POLICIES:  # accepted at checkout
            self.data.order_policies.append(
                {
                    "order_id": order_id,
                    "policy": policy,
                    "version": POLICY_VERSION,
                    "accepted_at": spec.placed_at,
                }
            )
        if spec.scenario in self.data.scenarios:
            self.data.scenarios[spec.scenario].append(order_id)

        shipped_at = spec.placed_at + timedelta(hours=self.rng.uniform(12, 36))
        match spec.scenario:
            case "lost_shipment":
                self._ship(order, skus, shipped_at, transit_days=4, stall=True)
                order["status"] = "shipped"
            case "delayed_shipment":
                self._ship(order, skus, shipped_at, transit_days=3, delay=True)
                order["status"] = "shipped"
            case "partial_shipment":
                self._ship(order, skus[:1], shipped_at, transit_days=2)
                order["status"] = "partially_shipped"
            case "processing":
                pass  # not shipped yet
            case "refund_full":
                fulfillment = self._ship(order, skus, shipped_at, self.rng.randint(2, 6))
                order["status"] = "delivered"
                self._refund(order, fulfillment["delivered_at"], order["total_cents"])
            case _:
                self._normal_lifecycle(order, skus, shipped_at)

    def _normal_lifecycle(self, order: Row, skus: list[str], shipped_at: datetime) -> None:
        if self.rng.random() < CANCEL_RATE:
            cancelled_at = order["placed_at"] + timedelta(hours=self.rng.uniform(1, 10))
            if cancelled_at <= self.now:
                order["status"] = "cancelled"
                order["cancelled_at"] = cancelled_at
                return
        if shipped_at > self.now:
            return
        fulfillment = self._ship(order, skus, shipped_at, self.rng.randint(2, 6))
        if fulfillment["status"] != "delivered":
            order["status"] = "shipped"
            return
        order["status"] = "delivered"
        if self.rng.random() < REFUND_RATE:
            line_total = order["subtotal_cents"] // len(skus)
            amount = self.rng.choice((order["total_cents"], line_total))
            self._refund(order, fulfillment["delivered_at"], amount)

    # Shipments and refunds

    def _ship(
        self,
        order: Row,
        skus: list[str],
        shipped_at: datetime,
        transit_days: int,
        *,
        stall: bool = False,
        delay: bool = False,
    ) -> Row:
        """Create a fulfillment with tracking events up to `now`.

        stall: tracking stops after the first carrier facility scan (a lost package).
        delay: the estimated delivery passes with a weather delay; delivery is still ahead.
        """
        address = order["shipping_address"]
        destination = f"{address['city']}, {address['region']}"
        warehouse = self.store.warehouse
        hub = self.rng.choice(HUBS)
        estimated = (shipped_at + timedelta(days=transit_days)).date()
        out_at = datetime.combine(estimated, time(7, self.rng.randint(0, 59)), tzinfo=UTC)
        delivered_at = out_at.replace(hour=self.rng.randint(10, 18))
        if delay:
            out_at = delivered_at = self.now + timedelta(days=self.rng.uniform(1, 3))
        leg = datetime.combine(estimated, time(7), tzinfo=UTC) - shipped_at

        planned = [
            (shipped_at - timedelta(hours=3), "label_created", warehouse, "Shipping label created"),
            (shipped_at, "in_transit", warehouse, "Picked up by carrier"),
            (shipped_at + leg * 0.4, "in_transit", hub, "Arrived at carrier facility"),
        ]
        if not stall:
            planned.append((shipped_at + leg * 0.7, "in_transit", hub, "Departed carrier facility"))
        if delay:
            delay_at = datetime.combine(estimated, time(9), tzinfo=UTC)
            planned.append((delay_at, "in_transit", hub, "Delayed: severe weather in the area"))
        if not stall:
            planned.append((out_at, "out_for_delivery", destination, "Out for delivery"))
            planned.append(
                (delivered_at, "delivered", destination, "Delivered, left at front door")
            )

        # Orders ship at most once in this dataset (partial shipments leave the rest unshipped).
        fulfillment_id = f"{order['id']}-F1"
        events = [event for event in planned if event[0] <= self.now]
        for seq, (occurred_at, status, location, description) in enumerate(events, start=1):
            self.data.tracking_events.append(
                {
                    "fulfillment_id": fulfillment_id,
                    "seq": seq,
                    "occurred_at": occurred_at,
                    "status": status,
                    "location": location,
                    "description": description,
                }
            )
        status = events[-1][1]
        carrier = self.rng.choice(CARRIERS)
        fulfillment = {
            "id": fulfillment_id,
            "order_id": order["id"],
            "carrier": carrier,
            "tracking_number": self._tracking_number(carrier),
            "status": status,
            "skus": skus,
            "shipped_at": shipped_at,
            "estimated_delivery": estimated,
            "delivered_at": delivered_at if status == "delivered" else None,
        }
        self.data.fulfillments.append(fulfillment)
        return fulfillment

    def _refund(self, order: Row, delivered_at: datetime, amount_cents: int) -> None:
        created_at = delivered_at + timedelta(days=self.rng.uniform(1, 10))
        if created_at > self.now:
            return
        self.data.refunds.append(
            {
                "id": f"{order['id']}-R1",
                "order_id": order["id"],
                "amount_cents": amount_cents,
                "reason": self.rng.choice(REFUND_REASONS),
                "created_at": created_at,
            }
        )

    # Helpers

    def _days_ago(self, low: float, high: float) -> datetime:
        return self.now - timedelta(days=self.rng.uniform(low, high))

    def _tracking_number(self, carrier: str) -> str:
        digits = "0123456789"
        if carrier == "UPS":
            alphabet = "0123456789ABCDEFGHJKLMNPQRSTUVWXYZ"
            return "1Z" + "".join(self.rng.choices(alphabet, k=16))
        if carrier == "FedEx":
            return "".join(self.rng.choices(digits, k=12))
        return "9400" + "".join(self.rng.choices(digits, k=18))


def _description(name: str, category: str, final_sale: bool) -> str:
    """The product page's description, as the customer saw it."""
    text = f"{name}, from our {category.lower()} range: as pictured, new, in its original box."
    return text + (" Final sale: not returnable." if final_sale else "")
