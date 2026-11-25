"""Telemetry: OpenTelemetry traces, metrics, and structured logs.

- setup(service): once per process (the gateway, the simulated store and processor),
  before its app or worker starts. Traces, metrics, and log records are exported over OTLP
  only when OTEL_EXPORTER_OTLP_ENDPOINT is set (`make run-*` set it; tests and evals don't),
  and logs are JSON lines when CHARGERESOLVE_LOG_FORMAT=json, each with its trace and span ids
  and tenant. Exported log records are as the PII filter left them (chargeresolve_pii.logs).
- instrument_app(app), instrument_engine(engine): spans for a FastAPI app's requests and an
  engine's queries (the statements, never their parameters, not even in a failed query's error).
- HTTP_HOOKS: for httpx2 clients, which OpenTelemetry doesn't instrument: each request
  carries the trace context (W3C traceparent), so the service it calls continues the trace.
- TRACER: for ChargeResolve's own spans (llm.call, mcp.call, ...). Their
  attributes are ids, names, counts and outcomes: never message text or contact details,
  except llm.call's masked prompt and completion, which the collector sends to Langfuse only.
- METER: for ChargeResolve's metrics. Their labels are tenants, channels,
  routes, models, tools, and outcomes: never dispute ids or text.

Without setup, every span and metric is a no-op.
"""

import importlib.util
import json
import logging
import os
import traceback
import weakref
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import httpx2
from fastapi import FastAPI
from opentelemetry import context as otel_context
from opentelemetry import metrics, propagate, trace
from opentelemetry._logs import SeverityNumber, set_logger_provider
from opentelemetry.context import Context
from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.sqlalchemy.engine import EngineTracer
from opentelemetry.sdk._logs import LoggerProvider
from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from sqlalchemy import Engine

if TYPE_CHECKING:  # not at run time: it needs greenlet, which the simulated store doesn't have
    from sqlalchemy.ext.asyncio import AsyncEngine

ENDPOINT = "OTEL_EXPORTER_OTLP_ENDPOINT"
# The release: the git commit an image was built from (infra/docker), "dev" otherwise.
VERSION = os.environ.get("CHARGERESOLVE_VERSION", "dev")
LOG_FORMAT = "CHARGERESOLVE_LOG_FORMAT"
TRACER = trace.get_tracer("chargeresolve")
METER = metrics.get_meter("chargeresolve")
_instrumented: "weakref.WeakSet[Engine]" = weakref.WeakSet()
# Loggers with handlers of their own: uvicorn's, which don't pass records to the root logger's
# (uvicorn.error passes them to uvicorn).
_OWN_HANDLERS = ("uvicorn", "uvicorn.error", "uvicorn.access")
_OWN_LOGGERS = ("uvicorn", "uvicorn.access")


def setup(service: str, tenant: Callable[[], str | None] = lambda: None) -> None:
    """`tenant` gives the tenant the current code works for, for the logs."""
    if os.environ.get(ENDPOINT) and not isinstance(trace.get_tracer_provider(), TracerProvider):
        resource = Resource.create({"service.name": service, "service.version": VERSION})
        provider = TracerProvider(resource=resource)
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
        trace.set_tracer_provider(provider)
        reader = PeriodicExportingMetricReader(OTLPMetricExporter(), export_interval_millis=15000)
        metrics.set_meter_provider(MeterProvider(resource=resource, metric_readers=[reader]))
        logger_provider = LoggerProvider(resource=resource)
        logger_provider.add_log_record_processor(BatchLogRecordProcessor(OTLPLogExporter()))
        set_logger_provider(logger_provider)
        exported = CleanLogHandler(tenant, logger_provider, logging.INFO)
        for name in ("", *_OWN_LOGGERS):
            logging.getLogger(name).addHandler(exported)
    if importlib.util.find_spec("redis"):  # not every service has Redis (the simulated store)
        from opentelemetry.instrumentation.redis import RedisInstrumentor

        instrumentor = RedisInstrumentor()
        if not instrumentor.is_instrumented_by_opentelemetry:
            instrumentor.instrument()
    if os.environ.get(LOG_FORMAT) == "json":
        formatter = JsonFormatter(service, tenant)
        for name in ("", *_OWN_HANDLERS):
            for handler in logging.getLogger(name).handlers:
                handler.setFormatter(formatter)


def instrument_app(app: FastAPI) -> None:
    # Not a span per ASGI message: a streamed reply would have one per chunk.
    FastAPIInstrumentor.instrument_app(
        app, excluded_urls="healthz", exclude_spans=["receive", "send"]
    )


def instrument_engine(engine: "Engine | AsyncEngine") -> None:
    connections = METER.create_up_down_counter("db.client.connections.usage", unit="connections")
    sync = engine if isinstance(engine, Engine) else engine.sync_engine
    sync.hide_parameters = True  # or a failed query's error, in its span and logs, has them
    if sync not in _instrumented:  # once, or each query would have a span per call
        _instrumented.add(sync)
        EngineTracer(TRACER, sync, connections)  # type: ignore[no-untyped-call]


async def _propagate(request: httpx2.Request) -> None:
    propagate.inject(request.headers)


HTTP_HOOKS: Mapping[str, list[Callable[[httpx2.Request], Any]]] = {"request": [_propagate]}


def carrier() -> dict[str, str]:
    """The current trace context, to continue it later (W3C traceparent)."""
    values: dict[str, str] = {}
    propagate.inject(values)
    return values


def continued(values: Mapping[str, str] | None) -> Context | None:
    """The context a carrier saved, for a span to continue; None without one."""
    return propagate.extract(values) if values else None


class CleanLogHandler(logging.Handler):
    """Exports log records over OTLP as the PII filter left them: the message, and the
    traceback as its cleaned text (exc_text) rather than the exception itself, whose message
    may hold what the filter removed. With the trace and span ids, the logger, and the
    tenant."""

    def __init__(
        self,
        tenant: Callable[[], str | None],
        logger_provider: LoggerProvider,
        level: int = logging.NOTSET,
    ):
        super().__init__(level)
        self._tenant = tenant
        self._logger = logger_provider.get_logger("chargeresolve")

    def emit(self, record: logging.LogRecord) -> None:
        try:
            attributes: dict[str, Any] = {"logger": record.name}
            if record.exc_info and record.exc_info[0] is not None:
                attributes["exception.type"] = record.exc_info[0].__name__
                attributes["exception.stacktrace"] = record.exc_text or "".join(
                    traceback.format_exception(*record.exc_info)
                )
            if (tenant := self._tenant()) is not None:
                attributes["tenant_id"] = tenant
            self._logger.emit(
                timestamp=int(record.created * 1e9),
                context=otel_context.get_current(),
                severity_number=_SEVERITY.get(record.levelno, SeverityNumber.UNSPECIFIED),
                severity_text=record.levelname,
                body=record.getMessage(),
                attributes=attributes,
            )
        except Exception:
            self.handleError(record)


_SEVERITY = {
    logging.DEBUG: SeverityNumber.DEBUG,
    logging.INFO: SeverityNumber.INFO,
    logging.WARNING: SeverityNumber.WARN,
    logging.ERROR: SeverityNumber.ERROR,
    logging.CRITICAL: SeverityNumber.FATAL,
}


class JsonFormatter(logging.Formatter):
    def __init__(self, service: str, tenant: Callable[[], str | None]):
        super().__init__()
        self._service = service
        self._tenant = tenant

    def format(self, record: logging.LogRecord) -> str:
        entry: dict[str, Any] = {
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "service": self._service,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if (tenant := self._tenant()) is not None:
            entry["tenant_id"] = tenant
        span = trace.get_current_span().get_span_context()
        if span.is_valid:
            entry["trace_id"] = format(span.trace_id, "032x")
            entry["span_id"] = format(span.span_id, "016x")
        if record.exc_info:
            # exc_text first: the PII filter (chargeresolve_pii.logs) puts the cleaned one there.
            entry["exception"] = record.exc_text or self.formatException(record.exc_info)
        return json.dumps(entry, ensure_ascii=False)
