"""Opening one new dispute at the simulated processor: a copy of a seeded dispute of the
scenario, opened now, due when asked, with its planted rule."""

import argparse
import random
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, select, update

from chargeresolve_processor import schema
from chargeresolve_processor.main import create_app
from chargeresolve_processor.open import SAMPLE_LIMIT, TO_TRY, due_in, open_dispute
from chargeresolve_processor.seed import MERCHANT, SCENARIOS, load, plant
from chargeresolve_processor.settings import Settings
from chargeresolve_store.generator import generate

Json = dict[str, Any]


def test_a_new_dispute_copies_the_scenarios_first_seeded_one(
    make_database: Callable[[str], str],
) -> None:
    now = datetime.now(UTC)
    data = generate("outdoor", seed=42, now=now, customers=500, orders=2000)
    seeded = plant(data, random.Random(42), now)
    engine = create_engine(make_database("chargeresolve_processor_open_test"))
    load(engine, seeded)
    first = min(p["dispute_id"] for p in seeded.planted if p["scenario"] == "delivered")
    source = next(d for d in seeded.disputes if d["id"] == first)
    later = now + timedelta(minutes=1)

    with engine.begin() as conn:
        opened = open_dispute(conn, "delivered", timedelta(minutes=10), later)
        [rule] = conn.scalars(
            select(schema.planted.c.rule).where(schema.planted.c.dispute_id == opened)
        )

    assert opened == f"dp_{len(seeded.disputes) + 1:04d}"
    assert rule == next(p["rule"] for p in seeded.planted if p["dispute_id"] == first)
    client = TestClient(create_app(Settings(mcp_tokens={}), engine))
    listed = client.get(
        f"/merchants/{MERCHANT}/disputes", params={"created_since": now.isoformat()}
    ).json()["disputes"]
    assert [d["id"] for d in listed] == [opened]  # what intake would find
    [new] = listed
    assert (new["status"], new["reason_code"]) == ("needs_response", source["reason_code"])
    assert datetime.fromisoformat(new["evidence_due_by"]) == later + timedelta(minutes=10)
    engine.dispose()


def test_the_console_opens_sample_disputes_up_to_the_limit(
    make_database: Callable[[str], str],
) -> None:
    """The console's button (DESIGN.md 6.2): a copy opened now, on the same order; refused
    once SAMPLE_LIMIT of today's disputes still need a response."""
    now = datetime.now(UTC)
    data = generate("outdoor", seed=42, now=now, customers=500, orders=2000)
    seeded = plant(data, random.Random(42), now - timedelta(days=2))  # seeded before today
    engine = create_engine(make_database("chargeresolve_processor_sample_test"))
    load(engine, seeded)
    first = min(p["dispute_id"] for p in seeded.planted if p["scenario"] == "same_card_history")
    source = next(d for d in seeded.disputes if d["id"] == first)
    client = TestClient(create_app(Settings(mcp_tokens={}), engine))
    url = f"/merchants/{MERCHANT}/disputes"

    opened = [client.post(url, json={"scenario": "same_card_history"}) for _ in range(SAMPLE_LIMIT)]
    refused = client.post(url, json={"scenario": "same_card_history"})
    unknown = client.post(url, json={"scenario": "nonsense"})
    elsewhere = client.post(
        "/merchants/larkfield-outdoor-stripe/disputes", json={"scenario": "delivered"}
    )

    assert [r.status_code for r in opened] == [201] * SAMPLE_LIMIT
    assert opened[0].json()["order_id"] == source["order_id"]
    assert opened[0].json()["reason_code"] == "fraudulent"
    assert (refused.status_code, refused.json()["error"]["code"]) == (409, "too_many")
    assert (unknown.status_code, elsewhere.status_code) == (422, 404)
    engine.dispose()


def _amounts(engine: Engine, scenario: str, cents: list[int]) -> list[Json]:
    """Sets the scenario's seeded disputes' amounts, in id order; returns them."""
    d, p = schema.disputes, schema.planted
    with engine.begin() as conn:
        ids = conn.scalars(
            select(d.c.id)
            .join(p, p.c.dispute_id == d.c.id)
            .where(p.c.scenario == scenario)
            .order_by(d.c.id)
        ).all()
        for dispute_id, amount in zip(ids, cents, strict=False):
            conn.execute(update(d).where(d.c.id == dispute_id).values(amount_cents=amount))
        rows = conn.execute(select(d).where(d.c.id.in_(ids)).order_by(d.c.id)).mappings()
        return [dict(r) for r in rows]


def test_by_amount_copies_the_first_seeded_dispute_within_the_scenarios_range(
    make_database: Callable[[str], str],
) -> None:
    """The seed's amounts change with the time of day it ran: the disputes to try and the
    samples copy one the merchant's policy decides as they need."""
    now = datetime.now(UTC)
    data = generate("outdoor", seed=42, now=now, customers=500, orders=2000)
    seeded = plant(data, random.Random(42), now - timedelta(days=2))
    engine = create_engine(make_database("chargeresolve_processor_amounts_test"))
    load(engine, seeded)
    over, within = 45_000, 20_000  # $450 and $200
    delivered = _amounts(engine, "delivered", [over, within, within, within])
    returns = _amounts(engine, "return_not_received", [within, over, over])
    client = TestClient(create_app(Settings(mcp_tokens={}), engine))

    with engine.begin() as conn:
        first = open_dispute(conn, "delivered", timedelta(days=21), now)
        ranged = open_dispute(conn, "delivered", timedelta(days=21), now, by_amount=True)
        orders = dict(
            conn.execute(
                select(schema.disputes.c.id, schema.disputes.c.order_id).where(
                    schema.disputes.c.id.in_([first, ranged])
                )
            ).all()
        )
    sample = client.post(
        f"/merchants/{MERCHANT}/disputes", json={"scenario": "return_not_received"}
    ).json()

    assert orders[first] == delivered[0]["order_id"]  # make open-dispute: the first, as before
    assert orders[ranged] == delivered[1]["order_id"]
    assert sample["order_id"] == returns[1]["order_id"]
    _amounts(engine, "refunded_before_dispute", [within] * 10)
    with engine.begin() as conn, pytest.raises(LookupError, match=r"within \$300\.01 or more"):
        open_dispute(conn, "refunded_before_dispute", timedelta(days=21), now, by_amount=True)
    engine.dispose()


def test_the_disputes_to_try_are_one_per_reason_code() -> None:
    assert sorted(SCENARIOS[s][0] for s in TO_TRY) == sorted({c for c, _ in SCENARIOS.values()})
    assert len(TO_TRY) <= SAMPLE_LIMIT


@pytest.mark.parametrize(
    ("text", "due"),
    [("10m", timedelta(minutes=10)), ("2h", timedelta(hours=2)), ("3d", timedelta(days=3))],
)
def test_due_in_reads_minutes_hours_or_days(text: str, due: timedelta) -> None:
    assert due_in(text) == due


def test_due_in_refuses_anything_else() -> None:
    with pytest.raises(argparse.ArgumentTypeError):
        due_in("10 minutes")
