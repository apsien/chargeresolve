"""Polling intake against a fake processor: new disputes are recorded once, the cursor moves
to the newest opening time and is read from inclusively; the source labels; and the
merchant's processor server from its merchant.yaml."""

from collections.abc import AsyncIterator, Callable, Mapping
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from chargeresolve_agents import intake
from chargeresolve_agents.labels import labels
from chargeresolve_agents.wiring import processor_server

Json = dict[str, Any]
ALEMBIC_INI = Path(__file__).parents[3] / "libs" / "db" / "alembic.ini"
MERCHANTS = Path(__file__).parents[3] / "config" / "merchants"
MERCHANT = "larkfield-outdoor"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(scope="module")
def database_url(make_database: Callable[[str], str]) -> str:
    url = make_database("chargeresolve_intake_test")
    config = Config(ALEMBIC_INI)
    config.attributes["database_url"] = url
    command.upgrade(config, "head")
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO merchants (id, name) VALUES (:m, 'L')"), {"m": MERCHANT})
    engine.dispose()
    return url


@pytest.fixture
async def engine(database_url: str) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(database_url)
    async with engine.begin() as conn:
        await conn.execute(text("DELETE FROM disputes"))
        await conn.execute(text("DELETE FROM poll_cursors"))
    yield engine
    await engine.dispose()


def _dispute(dispute_id: str, opened_at: str) -> Json:
    return {
        "dispute_id": dispute_id,
        "reason_code": "fraudulent",
        "amount": "84.00 USD",
        "opened_on": opened_at[:10],
        "opened_at": opened_at,
        "evidence_due_by": "2026-12-20T00:00:00+00:00",
    }


class Lister:
    """A processor listing its disputes opened at or after created_since."""

    def __init__(self, *disputes: Json):
        self.disputes = list(disputes)
        self.asked: list[Json] = []

    @property
    def pins(self) -> Mapping[str, Json]:
        return {}

    async def call(self, name: str, arguments: Json) -> Json:
        assert name == "list_disputes"
        self.asked.append(arguments)
        since = arguments.get("created_since")
        return {"disputes": [d for d in self.disputes if since is None or d["opened_at"] >= since]}


pytestmark = pytest.mark.anyio


async def test_a_poll_records_new_disputes_once_and_moves_the_cursor(engine: AsyncEngine) -> None:
    lister = Lister(_dispute("du_1", "2026-11-20T10:00:00+00:00"))

    first = await intake.poll(engine, lister, MERCHANT, "stripe")
    second = await intake.poll(engine, lister, MERCHANT, "stripe")

    assert [d["dispute_id"] for d in first.new] == ["du_1"] and first.since is None
    assert second.new == [] and second.since is not None
    assert lister.asked == [{}, {"created_since": "2026-11-20T10:00:00+00:00"}]
    rows = await intake.recorded(engine, MERCHANT)
    assert [(r["dispute_id"], r["processor"], r["amount"]) for r in rows] == [
        ("du_1", "stripe", "84.00 USD")
    ]


async def test_a_dispute_opened_at_the_cursors_instant_isnt_missed(engine: AsyncEngine) -> None:
    lister = Lister(_dispute("du_1", "2026-11-20T10:00:00+00:00"))
    await intake.poll(engine, lister, MERCHANT, "stripe")
    lister.disputes += [
        _dispute("du_2", "2026-11-20T10:00:00+00:00"),
        _dispute("du_3", "2026-11-21T09:00:00+00:00"),
    ]

    polled = await intake.poll(engine, lister, MERCHANT, "stripe")
    after = await intake.poll(engine, lister, MERCHANT, "stripe")

    assert [d["dispute_id"] for d in polled.new] == ["du_2", "du_3"]
    assert after.new == [] and after.since is not None and after.since.day == 21
    assert [r["dispute_id"] for r in await intake.recorded(engine, MERCHANT)] == [
        "du_1",
        "du_2",
        "du_3",
    ]


def test_each_cited_source_is_labelled_from_its_record() -> None:
    records = {
        "tracking:LO-1-F1:4": {
            "record": {"date": "2026-11-12T15:00:00", "status": "delivered", "location": "Reno, NV"}
        },
        "pod:LO-1-F1": {
            "record": {
                "delivered_at": "2026-11-12T15:00:00",
                "location": "Reno, NV",
                "signed_by": "J. Rivera",
                "document_url": "https://carrier.example/pod.pdf",
            }
        },
        "message:cv_1:1": {
            "record": {"sender": "customer", "sent_at": "2026-11-14", "text": "x" * 300}
        },
    }

    found = labels(["tracking:LO-1-F1:4", "pod:LO-1-F1", "message:cv_1:1", "order:LO-9"], records)

    assert (
        found["tracking:LO-1-F1:4"]["label"] == "Tracking event 4: 2026-11-12, delivered, Reno, NV"
    )
    assert found["pod:LO-1-F1"] == {
        "label": "Proof of delivery: delivered 2026-11-12 at Reno, NV, signed by J. Rivera",
        "document_url": "https://carrier.example/pod.pdf",
    }
    assert (
        found["message:cv_1:1"]["label"].endswith('…"')
        and len(found["message:cv_1:1"]["label"]) < 220
    )
    assert found["order:LO-9"] == {"label": "order:LO-9", "document_url": None}  # no record


def test_a_merchants_processor_server_is_named_in_its_merchant_yaml(tmp_path: Path) -> None:
    (tmp_path / "bad").mkdir()
    (tmp_path / "bad" / "merchant.yaml").write_text("processor: adyen\n")

    assert processor_server("larkfield-outdoor", MERCHANTS) == "processor"
    assert processor_server("larkfield-outdoor-stripe", MERCHANTS) == "stripe"
    with pytest.raises(RuntimeError, match="must be processor or stripe"):
        processor_server("bad", tmp_path)
    with pytest.raises(RuntimeError, match="No merchant"):
        processor_server("nobody", tmp_path)
