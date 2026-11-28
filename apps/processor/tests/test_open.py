"""Opening one new dispute at the simulated processor: a copy of a seeded dispute of the
scenario, opened now, due when asked, with its planted rule."""

import argparse
import random
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select

from chargeresolve_processor import schema
from chargeresolve_processor.main import create_app
from chargeresolve_processor.open import due_in, open_dispute
from chargeresolve_processor.seed import MERCHANT, load, plant
from chargeresolve_processor.settings import Settings
from chargeresolve_store.generator import generate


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


@pytest.mark.parametrize(
    ("text", "due"),
    [("10m", timedelta(minutes=10)), ("2h", timedelta(hours=2)), ("3d", timedelta(days=3))],
)
def test_due_in_reads_minutes_hours_or_days(text: str, due: timedelta) -> None:
    assert due_in(text) == due


def test_due_in_refuses_anything_else() -> None:
    with pytest.raises(argparse.ArgumentTypeError):
        due_in("10 minutes")
