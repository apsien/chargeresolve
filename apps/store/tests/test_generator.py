from datetime import UTC, datetime, timedelta

import pytest

from chargeresolve_store.generator import (
    FREQUENT_REFUNDER_REFUNDS,
    SCENARIO_COUNTS,
    STORES,
    Dataset,
    generate,
)

NOW = datetime(2026, 11, 16, 12, 0, tzinfo=UTC)


@pytest.fixture(scope="module", params=list(STORES))
def dataset(request: pytest.FixtureRequest) -> Dataset:
    return generate(request.param, seed=42, now=NOW)


def _by_order(rows: list[dict], key: str = "order_id") -> dict[str, list[dict]]:
    grouped: dict[str, list[dict]] = {}
    for row in rows:
        grouped.setdefault(row[key], []).append(row)
    return grouped


def test_same_inputs_produce_identical_data() -> None:
    first = generate("outdoor", seed=7, now=NOW, customers=50, orders=200)
    second = generate("outdoor", seed=7, now=NOW, customers=50, orders=200)
    assert first == second


def test_different_seeds_produce_different_data() -> None:
    first = generate("outdoor", seed=7, now=NOW, customers=50, orders=200)
    second = generate("outdoor", seed=8, now=NOW, customers=50, orders=200)
    assert first.orders != second.orders


def test_default_sizes(dataset: Dataset) -> None:
    assert len(dataset.customers) == 500
    assert len(dataset.orders) == 2000
    assert len(dataset.products) >= 80


def test_ids_are_unique_and_increase_with_order_time(dataset: Dataset) -> None:
    for rows, key in [
        (dataset.products, "sku"),
        (dataset.customers, "id"),
        (dataset.orders, "id"),
        (dataset.customers, "email"),
    ]:
        values = [row[key] for row in rows]
        assert len(values) == len(set(values)), key
    ordered = sorted(dataset.orders, key=lambda o: o["placed_at"])
    assert [o["id"] for o in ordered] == sorted(o["id"] for o in dataset.orders)


def test_contact_details_are_fictional(dataset: Dataset) -> None:
    for customer in dataset.customers:
        assert customer["email"].endswith("@example.com")
        assert "-555-01" in customer["phone"]


def test_order_totals_add_up(dataset: Dataset) -> None:
    lines = _by_order(dataset.order_lines)
    for order in dataset.orders:
        subtotal = sum(line["quantity"] * line["unit_price_cents"] for line in lines[order["id"]])
        assert order["subtotal_cents"] == subtotal
        assert order["total_cents"] == subtotal + order["shipping_cents"] + order["tax_cents"]


def test_tracking_events_are_chronological_and_not_in_the_future(dataset: Dataset) -> None:
    for events in _by_order(dataset.tracking_events, "fulfillment_id").values():
        times = [event["occurred_at"] for event in events]
        assert times == sorted(times)
        assert times[-1] <= NOW


def test_order_status_matches_fulfillments(dataset: Dataset) -> None:
    fulfillments = _by_order(dataset.fulfillments)
    for order in dataset.orders:
        shipped = fulfillments.get(order["id"], [])
        match order["status"]:
            case "processing" | "cancelled":
                assert not shipped
            case "delivered":
                assert [f["status"] for f in shipped] == ["delivered"]
            case "shipped" | "partially_shipped":
                assert len(shipped) == 1


def test_planted_scenarios(dataset: Dataset) -> None:
    for name, count in SCENARIO_COUNTS.items():
        assert len(dataset.scenarios[name]) == count, name

    orders = {o["id"]: o for o in dataset.orders}
    lines = _by_order(dataset.order_lines)
    fulfillments = {f["order_id"]: f for f in dataset.fulfillments}
    events = _by_order(dataset.tracking_events, "fulfillment_id")

    for order_id in dataset.scenarios["lost_shipment"]:
        fulfillment = fulfillments[order_id]
        last_event = events[fulfillment["id"]][-1]
        assert fulfillment["status"] == "in_transit"
        assert fulfillment["estimated_delivery"] < NOW.date()
        assert NOW - last_event["occurred_at"] > timedelta(days=7)

    for order_id in dataset.scenarios["delayed_shipment"]:
        fulfillment = fulfillments[order_id]
        assert fulfillment["status"] == "in_transit"
        assert fulfillment["estimated_delivery"] < NOW.date()
        assert events[fulfillment["id"]][-1]["description"].startswith("Delayed")

    for order_id in dataset.scenarios["processing"]:
        assert orders[order_id]["status"] == "processing"
        assert order_id not in fulfillments

    for order_id in dataset.scenarios["partial_shipment"]:
        assert orders[order_id]["status"] == "partially_shipped"
        assert len(fulfillments[order_id]["skus"]) < len(lines[order_id])

    refunds_by_customer: dict[str, int] = {}
    for refund in dataset.refunds:
        if NOW - refund["created_at"] <= timedelta(days=90):
            customer_id = orders[refund["order_id"]]["customer_id"]
            refunds_by_customer[customer_id] = refunds_by_customer.get(customer_id, 0) + 1
    for customer_id in dataset.scenarios["frequent_refunder"]:
        assert refunds_by_customer[customer_id] >= FREQUENT_REFUNDER_REFUNDS


def test_policy_edge_cases_are_present(dataset: Dataset) -> None:
    """Cases the refund and return policies (30-day window, $100 approval) need."""
    delivered_at = {
        f["order_id"]: f["delivered_at"] for f in dataset.fulfillments if f["delivered_at"]
    }
    final_sale_skus = {p["sku"] for p in dataset.products if p["final_sale"]}
    final_sale_orders = {
        line["order_id"] for line in dataset.order_lines if line["sku"] in final_sale_skus
    }
    window = timedelta(days=30)
    in_window = [
        o
        for o in dataset.orders
        if o["id"] in delivered_at and NOW - delivered_at[o["id"]] <= window
    ]
    statuses = {o["status"] for o in dataset.orders}

    assert any(NOW - when > window for when in delivered_at.values())
    assert any(o["total_cents"] > 100_00 for o in in_window)
    assert any(o["total_cents"] <= 100_00 for o in in_window)
    assert any(o["id"] in final_sale_orders for o in in_window)
    assert {"processing", "shipped", "delivered", "cancelled", "partially_shipped"} <= statuses
