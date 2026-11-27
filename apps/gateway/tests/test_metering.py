"""Metering records are written to Postgres; a failed write never fails the call."""

import logging
import uuid
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, select, text
from sqlalchemy.ext.asyncio import create_async_engine

from chargeresolve_db.models import Metering
from chargeresolve_gateway.executor import CallContext, CallRecord
from chargeresolve_gateway.metering import MeteringWriter
from chargeresolve_gateway.pricing import Usage

pytestmark = pytest.mark.anyio

ALEMBIC_INI = Path(__file__).parents[3] / "libs" / "db" / "alembic.ini"


@pytest.fixture(scope="module")
def database_url(make_database: Callable[[str], str]) -> str:
    url = make_database("chargeresolve_metering_test")
    config = Config(ALEMBIC_INI)
    config.attributes["database_url"] = url
    command.upgrade(config, "head")
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO merchants (id, name) VALUES ('t1', 'Merchant')"))
    engine.dispose()
    return url


def _record(tenant_id: str = "t1") -> CallRecord:
    return CallRecord(
        call_id=uuid.uuid4(),
        context=CallContext(
            tenant_id=tenant_id, conversation_id=uuid.uuid4(), trace_id="tr1", dispute_id="dp_1"
        ),
        route="triage",
        platform="anthropic",
        model="claude-sonnet-5-5",
        outcome="ok",
        attempts=2,
        fallback_used=True,
        fallback_path=[{"platform": "anthropic", "model": "claude-haiku-5-5", "error": "timeout"}],
        usage=Usage(
            input_tokens=800, output_tokens=60, cache_write_5m_tokens=40, cache_read_tokens=5
        ),
        cost_usd=Decimal("0.001234"),
        latency_ms=950,
        ttft_ms=None,
        provider_request_id="req_1",
    )


async def test_record_is_written(database_url: str) -> None:
    engine = create_async_engine(database_url)
    record = _record()

    await MeteringWriter(engine)(record)
    await engine.dispose()

    sync_engine = create_engine(database_url)
    with sync_engine.connect() as conn:
        row = conn.execute(select(Metering).where(Metering.id == record.call_id)).one()
    sync_engine.dispose()
    assert (row.tenant_id, row.route, row.model, row.outcome, row.attempts) == (
        "t1",
        "triage",
        "claude-sonnet-5-5",
        "ok",
        2,
    )
    assert (row.input_tokens, row.cache_creation_input_tokens, row.cache_read_input_tokens) == (
        800,
        40,
        5,
    )
    assert row.cost_usd == Decimal("0.001234") and row.dispute_id == "dp_1"
    assert row.fallback_path == record.fallback_path


async def test_failed_write_is_logged_not_raised(
    database_url: str, caplog: pytest.LogCaptureFixture
) -> None:
    engine = create_async_engine(database_url)

    with caplog.at_level(logging.ERROR):
        await MeteringWriter(engine)(_record(tenant_id="no-such-tenant"))
    await engine.dispose()

    assert "Failed to write metering record" in caplog.text
