"""Writes call records to the metering table."""

import logging

from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from chargeresolve_db.models import Metering
from chargeresolve_gateway.executor import CallRecord

logger = logging.getLogger(__name__)


class MeteringWriter:
    """A failed write is logged, never raised: metering must not fail a model call."""

    def __init__(self, engine: AsyncEngine):
        self._sessions = async_sessionmaker(engine)

    async def __call__(self, record: CallRecord) -> None:
        try:
            async with self._sessions.begin() as session:
                session.add(to_row(record))
        except Exception:
            logger.exception("Failed to write metering record %s", record.call_id)


def to_row(record: CallRecord) -> Metering:
    usage = record.usage
    return Metering(
        id=record.call_id,
        tenant_id=record.context.tenant_id,
        conversation_id=record.context.conversation_id,
        dispute_id=record.context.dispute_id,
        route=record.route,
        platform=record.platform,
        model=record.model,
        outcome=record.outcome,
        attempts=record.attempts,
        fallback_path=record.fallback_path,
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        cache_creation_input_tokens=usage.cache_creation_input_tokens,
        cache_read_input_tokens=usage.cache_read_tokens,
        cost_usd=record.cost_usd,
        latency_ms=record.latency_ms,
        ttft_ms=record.ttft_ms,
        provider_request_id=record.provider_request_id,
        trace_id=record.context.trace_id,
    )
