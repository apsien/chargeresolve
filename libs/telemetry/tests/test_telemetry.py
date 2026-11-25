"""The telemetry helpers, without an exporter: the spans are read in memory."""

import json
import logging

import httpx2
import pytest
from opentelemetry.sdk._logs import LoggerProvider
from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sqlalchemy import create_engine, exc, text

import chargeresolve_telemetry as telemetry
from chargeresolve_telemetry import TRACER, CleanLogHandler, JsonFormatter


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _record(message: str, exc_info: object = None) -> logging.LogRecord:
    return logging.LogRecord(
        "chargeresolve.test", logging.WARNING, __file__, 1, message, (), exc_info
    )  # type: ignore[arg-type]


def test_log_lines_are_json_with_the_trace_and_tenant(spans: InMemorySpanExporter) -> None:
    formatter = JsonFormatter("chargeresolve-api", lambda: "larkfield-outdoor")
    with TRACER.start_as_current_span("work") as span:
        line = json.loads(formatter.format(_record("Order lookup failed")))
    context = span.get_span_context()

    assert line["message"] == "Order lookup failed"
    assert (line["level"], line["service"], line["logger"]) == (
        "WARNING",
        "chargeresolve-api",
        "chargeresolve.test",
    )
    assert line["tenant_id"] == "larkfield-outdoor"
    assert line["trace_id"] == format(context.trace_id, "032x")
    assert line["span_id"] == format(context.span_id, "016x")


def test_outside_a_span_and_a_tenant_there_are_no_ids() -> None:
    line = json.loads(JsonFormatter("chargeresolve-api", lambda: None).format(_record("hi")))
    assert not {"trace_id", "span_id", "tenant_id"} & set(line)


def test_an_exception_is_logged_as_the_pii_filter_left_it() -> None:
    try:
        raise ValueError("card 4111 1111 1111 1111")
    except ValueError as exc:
        record = _record("failed", (type(exc), exc, exc.__traceback__))
    record.exc_text = "ValueError: card [REDACTED_CARD]"  # what chargeresolve_pii.logs leaves

    line = json.loads(JsonFormatter("chargeresolve-api", lambda: None).format(record))

    assert line["exception"] == "ValueError: card [REDACTED_CARD]"


@pytest.mark.anyio
async def test_http_requests_carry_the_trace(spans: InMemorySpanExporter) -> None:
    seen: list[str] = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        seen.append(request.headers.get("traceparent", ""))
        return httpx2.Response(200)

    async with httpx2.AsyncClient(
        transport=httpx2.MockTransport(handle), event_hooks=telemetry.HTTP_HOOKS
    ) as client:
        with TRACER.start_as_current_span("caller") as span:
            await client.get("http://gateway/v1/generate")

    trace_id = format(span.get_span_context().trace_id, "032x")
    assert seen[0].split("-")[1] == trace_id


def test_a_saved_context_is_continued_later(spans: InMemorySpanExporter) -> None:
    with TRACER.start_as_current_span("arrived") as arrived:
        saved = telemetry.carrier()
    with TRACER.start_as_current_span("answered", context=telemetry.continued(saved)) as later:
        pass

    assert later.get_span_context().trace_id == arrived.get_span_context().trace_id
    assert later.parent is not None and later.parent.span_id == arrived.get_span_context().span_id
    assert telemetry.continued(None) is None


def test_an_engine_is_instrumented_once(spans: InMemorySpanExporter) -> None:
    engine = create_engine("sqlite://")
    telemetry.instrument_engine(engine)
    telemetry.instrument_engine(engine)

    with engine.connect() as conn:
        conn.execute(text("SELECT :email"), {"email": "jo@example.com"})

    (query,) = [s for s in spans.get_finished_spans() if s.name.startswith("SELECT")]
    assert "jo@example.com" not in json.dumps(dict(query.attributes or {}))  # no parameters


def test_a_failed_query_has_no_parameters_in_its_error(spans: InMemorySpanExporter) -> None:
    engine = create_engine("sqlite://")
    telemetry.instrument_engine(engine)

    with engine.connect() as conn, pytest.raises(exc.DBAPIError) as failed:
        conn.execute(text("INSERT INTO missing VALUES (:email)"), {"email": "jo@example.com"})

    (query,) = [s for s in spans.get_finished_spans() if s.name.startswith("INSERT")]
    recorded = json.dumps(
        [dict(query.attributes or {}), query.status.description]
        + [dict(event.attributes or {}) for event in query.events]
    )
    assert "missing" in recorded  # the error is there
    assert "jo@example.com" not in recorded and "jo@example.com" not in str(failed.value)


def test_exported_logs_have_the_cleaned_traceback_and_the_tenant() -> None:
    exporter = InMemoryLogRecordExporter()
    provider = LoggerProvider()
    provider.add_log_record_processor(SimpleLogRecordProcessor(exporter))
    handler = CleanLogHandler(lambda: "larkfield-outdoor", provider)
    try:
        raise ValueError("card 4111 1111 1111 1111")
    except ValueError as exc:
        record = _record("Refund failed", (type(exc), exc, exc.__traceback__))
    record.exc_text = "ValueError: card [REDACTED_CARD]"  # what chargeresolve_pii.logs leaves

    handler.emit(record)

    (exported,) = exporter.get_finished_logs()
    attributes = dict(exported.log_record.attributes or {})
    assert exported.log_record.body == "Refund failed"
    assert attributes["exception.stacktrace"] == "ValueError: card [REDACTED_CARD]"
    assert attributes["exception.type"] == "ValueError"
    assert attributes["tenant_id"] == "larkfield-outdoor"
    assert attributes["logger"] == "chargeresolve.test"
    assert exported.log_record.severity_text == "WARNING"
    assert "4111" not in json.dumps(attributes, default=str)
