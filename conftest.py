"""Shared pytest fixtures. Database tests create throwaway databases in the local Postgres.

Without Postgres running, database tests are skipped locally (`make up` starts it)
and fail in CI.
"""

import os
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from opentelemetry import metrics as otel_metrics
from opentelemetry import trace
from opentelemetry.sdk.metrics import Counter, Histogram, MeterProvider
from opentelemetry.sdk.metrics.export import (
    AggregationTemporality,
    Gauge,
    HistogramDataPoint,
    InMemoryMetricReader,
)
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sqlalchemy import create_engine, make_url, text
from sqlalchemy.exc import OperationalError

from chargeresolve_pii import crypto

ADMIN_URL = os.environ.get(
    "TEST_POSTGRES_URL", "postgresql+psycopg://chargeresolve:chargeresolve@localhost:5442/postgres"
)


@pytest.fixture(scope="session", autouse=True)
def pii_key() -> None:
    """Personal data in test databases is encrypted with a key made for the run."""
    crypto.use_key(crypto.generate_key())


_SPANS = InMemorySpanExporter()


@pytest.fixture
def spans() -> Iterator[InMemorySpanExporter]:
    """The spans ended during the test. The process gets a tracer provider (once; it can't
    be replaced) the first time a test asks for this."""
    if not isinstance(trace.get_tracer_provider(), TracerProvider):
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(_SPANS))
        trace.set_tracer_provider(provider)
    _SPANS.clear()
    yield _SPANS
    _SPANS.clear()


_METRICS = InMemoryMetricReader(
    preferred_temporality={
        Counter: AggregationTemporality.DELTA,
        Histogram: AggregationTemporality.DELTA,
    }
)
Points = Callable[[str], list[tuple[dict[str, Any], float]]]


@pytest.fixture
def metrics() -> Points:
    """points(name): the metric's data points as (attributes, value): for a counter or a
    histogram, those recorded during the test (a histogram's value is its count); for a
    gauge, its current ones. The process gets a meter provider (once; it can't be replaced)
    the first time a test asks for this."""
    if not isinstance(otel_metrics.get_meter_provider(), MeterProvider):
        otel_metrics.set_meter_provider(MeterProvider(metric_readers=[_METRICS]))
    _METRICS.get_metrics_data()  # counters and histograms from here on
    recorded: dict[str, list[tuple[dict[str, Any], float]]] = {}
    gauges: set[str] = set()

    def points(name: str) -> list[tuple[dict[str, Any], float]]:
        data = _METRICS.get_metrics_data()
        for gauge in gauges:
            recorded[gauge] = []  # only what's observed now
        for resource in data.resource_metrics if data else []:
            for scope in resource.scope_metrics:
                for metric in scope.metrics:
                    found = [
                        (
                            dict(point.attributes or {}),
                            point.count if isinstance(point, HistogramDataPoint) else point.value,
                        )
                        for point in metric.data.data_points
                    ]
                    if isinstance(metric.data, Gauge):
                        gauges.add(metric.name)
                        recorded[metric.name] = found
                    else:
                        recorded.setdefault(metric.name, []).extend(found)
        return recorded.get(name, [])

    return points


@pytest.fixture(scope="session")
def make_database() -> Iterator[Callable[[str], str]]:
    """Return a factory that (re)creates an empty database and returns its URL."""
    admin = create_engine(ADMIN_URL, isolation_level="AUTOCOMMIT")
    try:
        admin.connect().close()
    except OperationalError:
        admin.dispose()
        if os.environ.get("CI"):
            raise
        pytest.skip("Postgres is not running; start it with `make up`")

    created: list[str] = []

    def make(name: str) -> str:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
            conn.execute(text(f'CREATE DATABASE "{name}"'))
        created.append(name)
        return make_url(ADMIN_URL).set(database=name).render_as_string(hide_password=False)

    yield make

    with admin.connect() as conn:
        for name in created:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    admin.dispose()
