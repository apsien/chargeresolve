"""The seed: the same seed gives the same disputes, and each dispute's facts are planted in
the store's data where its tools will show them."""

import random
from datetime import UTC, datetime

import pytest

from chargeresolve_processor.seed import SCENARIOS, Seeded, plant
from chargeresolve_store.generator import Dataset, generate

NOW = datetime(2026, 11, 16, 12, 0, tzinfo=UTC)


def _seed(seed: int = 42) -> tuple[Dataset, Seeded]:
    data = generate("outdoor", seed=seed, now=NOW, customers=500, orders=2000)
    return data, plant(data, random.Random(seed), NOW)


@pytest.fixture(scope="module")
def seeded() -> tuple[Dataset, Seeded]:
    return _seed()


def test_the_same_seed_gives_the_same_disputes(seeded: tuple[Dataset, Seeded]) -> None:
    _, first = seeded
    _, again = _seed()

    assert again.disputes == first.disputes
    assert again.planted == first.planted
    assert again.charges == first.charges


def test_a_dispute_per_scenario_count(seeded: tuple[Dataset, Seeded]) -> None:
    _, s = seeded
    scenarios = [p["scenario"] for p in s.planted]

    assert {name: scenarios.count(name) for name in SCENARIOS} == {
        name: count for name, (_, count) in SCENARIOS.items()
    }
    total = sum(count for _, count in SCENARIOS.values())
    assert [d["id"] for d in s.disputes] == [f"dp_{n:04d}" for n in range(1, total + 1)]
    assert {d["reason_code"] for d in s.disputes} == {
        "product_not_received",
        "credit_not_processed",
    }


def test_each_fact_names_a_source_in_the_data(seeded: tuple[Dataset, Seeded]) -> None:
    data, s = seeded
    known = (
        {f"order:{o['id']}" for o in data.orders}
        | {f"refund:{r['id']}" for r in data.refunds}
        | {f"return:{r['id']}" for r in data.returns}
        | {f"charge:{c['id']}" for c in s.charges}
        | {f"tracking:{e['fulfillment_id']}:{e['seq']}" for e in data.tracking_events}
    )

    for planted in s.planted:
        assert planted["facts"], planted["dispute_id"]
        for fact in planted["facts"]:
            assert fact["source"] in known, (planted["dispute_id"], fact)
        decisive = [f["source"] for f in planted["facts"] if f["decisive"]]
        assert set(planted["rule"]["any_of_sources"]) <= set(decisive)


def test_delivered_elsewhere_shows_another_city(seeded: tuple[Dataset, Seeded]) -> None:
    data, s = seeded
    orders = {o["id"]: o for o in data.orders}
    for dispute, planted in zip(s.disputes, s.planted, strict=True):
        if planted["scenario"] != "delivered_elsewhere":
            continue
        address = orders[dispute["order_id"]]["shipping_address"]
        events = [
            e for e in data.tracking_events if e["fulfillment_id"] == f"{dispute['order_id']}-F1"
        ]
        assert events[-1]["status"] == "delivered"
        assert events[-1]["location"] != f"{address['city']}, {address['region']}"


def test_disputed_charges_show_their_refunds(seeded: tuple[Dataset, Seeded]) -> None:
    data, s = seeded
    charges = {c["id"]: c for c in s.charges}
    for dispute, planted in zip(s.disputes, s.planted, strict=True):
        refunded = sum(
            r["amount_cents"] for r in data.refunds if r["order_id"] == dispute["order_id"]
        )
        assert charges[dispute["charge_id"]]["refunded_cents"] == refunded
        if planted["scenario"] in ("credit_already_given", "refunded_before_dispute"):
            assert refunded == dispute["amount_cents"]
