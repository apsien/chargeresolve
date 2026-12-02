"""The seed: the same seed gives the same disputes, and each dispute's facts are planted in
the store's data where its tools will show them."""

import random
from dataclasses import asdict, is_dataclass
from datetime import UTC, date, datetime
from typing import Any

import pytest

from chargeresolve_processor.seed import SCENARIOS, Seeded, build_all, midnight, plant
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
        "product_unacceptable",
        "fraudulent",
        "duplicate",
    }


def test_each_fact_names_a_source_in_the_data(seeded: tuple[Dataset, Seeded]) -> None:
    data, s = seeded
    known = (
        {f"order:{o['id']}" for o in data.orders}
        | {f"refund:{r['id']}" for r in data.refunds}
        | {f"return:{r['id']}" for r in data.returns}
        | {f"charge:{c['id']}" for c in s.charges}
        | {f"tracking:{e['fulfillment_id']}:{e['seq']}" for e in data.tracking_events}
        | {f"pod:{shipment_id}" for shipment_id in s.signed}
        | {f"message:{m['conversation_id']}:{m['seq']}" for m in s.support.messages}
    )
    shipments = {f["id"] for f in data.fulfillments if f["delivered_at"]}

    for planted in s.planted:
        assert planted["facts"], planted["dispute_id"]
        for fact in planted["facts"]:
            assert fact["source"] in known, (planted["dispute_id"], fact)
        decisive = {f["source"] for f in planted["facts"] if f["decisive"]}
        assert len(decisive) == 1, planted["dispute_id"]  # one deciding fact per dispute
        rule_sources = set(planted["rule"]["any_of_sources"])
        if planted["rule"]["winnable"]:
            assert decisive <= rule_sources, planted["dispute_id"]  # citing it can win
        # A rule may also accept a delivery's proof, which the carrier gives for some.
        others = {x for x in rule_sources - known if x.startswith("pod:")}
        assert {x.removeprefix("pod:") for x in others} <= shipments


def test_the_new_codes_plant_their_facts_in_the_other_systems(
    seeded: tuple[Dataset, Seeded],
) -> None:
    data, s = seeded
    scenario = {p["dispute_id"]: p["scenario"] for p in s.planted}
    by_scenario = {name: [p for p in s.planted if p["scenario"] == name] for name in SCENARIOS}

    [signed] = by_scenario["delivered_signed"]
    assert signed["rule"]["value"] in s.signed.values()  # the signer's name must be given
    talked = {c["order_id"] for c in s.support.conversations}
    for name in ("said_it_was_fine", "reported_damaged"):
        for p in by_scenario[name]:
            order_id = next(d["order_id"] for d in s.disputes if d["id"] == p["dispute_id"])
            assert order_id in talked
    for p in by_scenario["same_card_history"]:
        assert p["rule"]["min_sources"] == 2
    [twice] = by_scenario["charged_twice"]
    dispute = next(d for d in s.disputes if d["id"] == twice["dispute_id"])
    assert dispute["charge_id"].endswith("-2")
    assert scenario[dispute["id"]] == "charged_twice"
    assert len({o["id"] for o in data.orders}) == len(data.orders)


def test_the_support_desk_knows_each_planted_conversations_customer(
    seeded: tuple[Dataset, Seeded],
) -> None:
    data, s = seeded
    known = {c["id"]: c for c in s.support.customers}
    names = {c["id"]: (c["first_name"], c["last_name"]) for c in data.customers}

    assert {c["customer_id"] for c in s.support.conversations} == set(known)
    assert all((c["first_name"], c["last_name"]) == names[i] for i, c in known.items())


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


def test_orders_reserved_for_the_stripe_merchant_are_left_alone(
    seeded: tuple[Dataset, Seeded],
) -> None:
    _, s = seeded
    reserved = set(s.reserved)

    assert len(reserved) == 6
    assert not reserved & {c["order_id"] for c in s.charges}
    assert not reserved & {d["order_id"] for d in s.disputes}
    assert not any(o in f["source"] for o in reserved for p in s.planted for f in p["facts"])


def test_reserving_orders_changes_nothing_else_in_the_seed(
    seeded: tuple[Dataset, Seeded], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, with_reserved = seeded
    monkeypatch.setattr("chargeresolve_processor.seed.RESERVED", 0)

    _, without = _seed()

    assert without.reserved == []
    assert without.disputes == with_reserved.disputes
    assert without.planted == with_reserved.planted
    reserved = set(with_reserved.reserved)
    assert [c for c in without.charges if c["order_id"] not in reserved] == with_reserved.charges


def _as_of(value: Any, now: datetime) -> Any:
    """The value with every date and time made relative to `now`, but the store's policies'
    `effective_from`: a fixed date (its version, 2026-03), not one relative to now."""
    if isinstance(value, datetime):
        return value - now
    if isinstance(value, date):
        return value - now.date()
    if is_dataclass(value) and not isinstance(value, type):
        return _as_of(asdict(value), now)
    if isinstance(value, dict):
        return {k: v if k == "effective_from" else _as_of(v, now) for k, v in value.items()}
    if isinstance(value, list | tuple | set):
        return [_as_of(v, now) for v in value]
    return value


def test_a_seed_is_the_same_at_any_hour_and_shifted_by_whole_days() -> None:
    """The seed runs as of the day's midnight: the same data at any hour of a day (the picker
    chooses orders by whole days since delivery, which the hour used to change), and on another
    day the same data with every date moved by whole days."""
    morning = datetime(2026, 11, 30, 3, 12, tzinfo=UTC)
    evening = datetime(2026, 11, 30, 21, 47, tzinfo=UTC)
    later = datetime(2027, 1, 13, 15, 5, tzinfo=UTC)  # another day, month, and year
    assert midnight(morning) == midnight(evening) == datetime(2026, 11, 30, tzinfo=UTC)

    built = [build_all(42, 500, 2000, midnight(at)) for at in (morning, later)]

    assert _as_of(built[0], midnight(morning)) == _as_of(built[1], midnight(later))
