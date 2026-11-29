"""Tenancy in the gateway: the service key, known tenants only, routes
replaced per tenant, and budgets and rate limits counted per tenant."""

import logging
import os
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
import redis.asyncio as redis
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from gateway_fakes import TENANTS, make_harness, message
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import create_async_engine

from chargeresolve_db.models import Metering
from chargeresolve_gateway.config import (
    Budget,
    Budgets,
    Route,
    Target,
    TenantSettings,
    load_config,
    load_tenants,
)
from chargeresolve_gateway.executor import CallContext, GatewayError
from chargeresolve_gateway.limits import (
    SPEND_MAX_AGE_S,
    BudgetGuard,
    LimitReached,
    MeteredSpend,
    RedisRateLimiter,
)
from chargeresolve_gateway.main import create_app
from chargeresolve_gateway.settings import Settings

pytestmark = pytest.mark.anyio

ALEMBIC_INI = Path(__file__).parents[3] / "libs" / "db" / "alembic.ini"
CONFIG_DIR = Path(__file__).parents[3] / "config" / "gateway"
REDIS_URL = os.environ.get("TEST_REDIS_URL", "redis://localhost:6379/15")
OUTDOOR, HOME = "larkfield-outdoor", "larkfield-home"
REQUEST = {"messages": [{"role": "user", "content": "Hi"}]}
BODY = {"route": "test", "tenant_id": OUTDOOR, "request": REQUEST}
NOW = datetime(2026, 11, 20, 15, 30, tzinfo=UTC)
LIMITED = TenantSettings(
    budgets=Budgets(daily=Budget(soft_usd=Decimal(5), hard_usd=Decimal(20))),
    calls_per_minute=2,
)


def _client(key: str | None) -> TestClient:
    settings = Settings(_env_file=None, gateway_api_key=key)  # type: ignore[call-arg]
    return TestClient(
        create_app(settings, executor=make_harness({"model-a": [message()]}).executor)
    )


def test_calls_need_the_service_key() -> None:
    with _client("s3cret") as client:
        missing = client.post("/v1/generate", json=BODY)
        wrong = client.post("/v1/generate", json=BODY, headers={"Authorization": "Bearer nope"})
        right = client.post("/v1/generate", json=BODY, headers={"Authorization": "Bearer s3cret"})
        health = client.get("/healthz")

    assert missing.status_code == wrong.status_code == 401
    assert missing.json()["error"]["type"] == "unauthorized"
    assert right.status_code == 200 and health.status_code == 200


@pytest.mark.parametrize("key", [None, ""], ids=["missing", "empty"])
def test_the_gateway_doesnt_start_without_a_key(key: str | None) -> None:
    app = create_app(Settings(_env_file=None, gateway_api_key=key))  # type: ignore[call-arg]
    with pytest.raises(RuntimeError, match="GATEWAY_API_KEY is not set"), TestClient(app):
        pass


async def test_an_unknown_tenant_is_refused_before_any_model_call() -> None:
    harness = make_harness({"model-a": [message()]})

    with pytest.raises(GatewayError) as refused:
        await harness.executor.generate("test", REQUEST, CallContext(tenant_id="acme"))

    assert refused.value.kind == "unknown_tenant"
    assert harness.platform.calls == [] and harness.metered == []


async def test_a_tenants_route_replaces_the_default_for_it_only() -> None:
    own = Route(primary=Target(platform="anthropic", model="model-b"), timeout_s=1, max_tokens=64)
    tenants = {**TENANTS, HOME: TenantSettings(budgets=Budgets(), routes={"test": own})}
    harness = make_harness({"model-a": [message()], "model-b": [message()]}, tenants)

    home = await harness.executor.generate("test", REQUEST, CallContext(tenant_id=HOME))
    outdoor = await harness.executor.generate("test", REQUEST, CallContext(tenant_id=OUTDOOR))

    assert (home.record.model, outdoor.record.model) == ("model-b", "model-a")


class Spent:
    def __init__(self, daily: dict[str, str], disputes: dict[str, str] | None = None):
        self.daily = {tenant: Decimal(amount) for tenant, amount in daily.items()}
        self.disputes = {d: Decimal(amount) for d, amount in (disputes or {}).items()}
        self.asked: list[tuple[str, str]] = []

    async def on_dispute(self, tenant_id: str, dispute_id: str) -> Decimal:
        self.asked.append((tenant_id, dispute_id))
        return self.disputes.get(dispute_id, Decimal(0))

    async def since(
        self, tenant_id: str, day: datetime, month: datetime
    ) -> tuple[Decimal, Decimal]:
        assert (day, month) == (NOW.replace(hour=0, minute=0), datetime(2026, 11, 1, tzinfo=UTC))
        spent = self.daily.get(tenant_id, Decimal(0))
        return spent, spent


async def test_a_hard_budget_refuses_that_tenants_calls_only(
    caplog: pytest.LogCaptureFixture,
) -> None:
    guard = BudgetGuard(Spent({OUTDOOR: "20.00", HOME: "6.00"}), now=lambda: NOW)
    tenants = {OUTDOOR: LIMITED, HOME: LIMITED}
    harness = make_harness({"model-a": [message()]}, tenants, budgets=guard)

    with pytest.raises(GatewayError) as refused:
        await harness.executor.generate("test", REQUEST, CallContext(tenant_id=OUTDOOR))
    with caplog.at_level(logging.WARNING):
        await harness.executor.generate("test", REQUEST, CallContext(tenant_id=HOME))
        await guard.check(HOME, LIMITED)  # warned once a day, not on every call

    assert (refused.value.kind, refused.value.limit) == ("budget_exceeded", "daily")
    assert "daily budget of $20 is used up" in str(refused.value)
    assert [r.getMessage() for r in caplog.records] == [
        "larkfield-home has spent $6.00 of its daily soft budget of $5"
    ]


async def test_a_disputes_budget_refuses_only_that_disputes_calls() -> None:
    per_dispute = TenantSettings(
        budgets=Budgets(per_dispute=Budget(soft_usd=Decimal("0.5"), hard_usd=Decimal(1)))
    )
    spent = Spent({OUTDOOR: "0"}, disputes={"dp_0003": "1.02", "dp_0004": "0.30"})
    guard = BudgetGuard(spent, now=lambda: NOW)
    harness = make_harness(
        {"model-a": [message(), message()]}, {OUTDOOR: per_dispute}, budgets=guard
    )

    with pytest.raises(GatewayError) as refused:
        await harness.executor.generate(
            "test", REQUEST, CallContext(tenant_id=OUTDOOR, dispute_id="dp_0003")
        )
    await harness.executor.generate(
        "test", REQUEST, CallContext(tenant_id=OUTDOOR, dispute_id="dp_0004")
    )
    await harness.executor.generate("test", REQUEST, CallContext(tenant_id=OUTDOOR))

    assert (refused.value.kind, refused.value.limit) == ("budget_exceeded", "dispute")
    assert "budget of $1 for dispute dp_0003 is used up ($1.02 spent)" in str(refused.value)
    assert spent.asked == [(OUTDOOR, "dp_0003"), (OUTDOOR, "dp_0004")]  # none without a dispute


async def test_the_share_of_each_hard_budget_used_is_reported(
    metrics: Callable[[str], list[tuple[dict[str, str], float]]],
) -> None:
    guard = BudgetGuard(Spent({OUTDOOR: "20.00", HOME: "6.00"}), now=lambda: NOW)

    with pytest.raises(LimitReached):
        await guard.check(OUTDOOR, LIMITED)
    await guard.check(HOME, LIMITED)

    used = metrics("llm.budget_used")  # for the alerts
    assert ({"tenant": OUTDOOR, "period": "daily"}, 1.0) in used
    assert ({"tenant": HOME, "period": "daily"}, 0.3) in used
    assert not [a for a, _ in used if a["period"] == "monthly"]  # no hard monthly budget


async def test_the_spend_is_read_again_only_after_a_few_seconds() -> None:
    spent = Spent({OUTDOOR: "6.00"})
    reads: list[str] = []
    since = spent.since

    async def counted(tenant_id: str, day: datetime, month: datetime) -> tuple[Decimal, Decimal]:
        reads.append(tenant_id)
        return await since(tenant_id, day, month)

    spent.since = counted  # type: ignore[method-assign]
    clock = [100.0]
    guard = BudgetGuard(spent, now=lambda: NOW, clock=lambda: clock[0])

    await guard.check(OUTDOOR, LIMITED)
    spent.daily[OUTDOOR] = Decimal("20.00")
    await guard.check(OUTDOOR, LIMITED)  # within SPEND_MAX_AGE_S: the spend read before
    clock[0] += SPEND_MAX_AGE_S
    with pytest.raises(LimitReached):
        await guard.check(OUTDOOR, LIMITED)

    assert reads == [OUTDOOR, OUTDOOR]


async def test_the_spend_is_read_per_tenant_for_the_day_and_month(
    make_database: Callable[[str], str],
) -> None:
    url = make_database("chargeresolve_spend_test")
    config = Config(ALEMBIC_INI)
    config.attributes["database_url"] = url
    command.upgrade(config, "head")
    sync = create_engine(url)
    with sync.begin() as conn:
        for tenant in (OUTDOOR, HOME):
            conn.execute(
                text("INSERT INTO merchants (id, name) VALUES (:id, :id)"),
                {"id": tenant},
            )
    sync.dispose()
    engine = create_async_engine(url)
    rows = [
        (OUTDOOR, "1.50", NOW),  # today
        (OUTDOOR, "2.00", datetime(2026, 11, 3, tzinfo=UTC)),  # this month
        (OUTDOOR, "9.00", datetime(2026, 10, 31, 23, tzinfo=UTC)),  # last month
        (HOME, "4.00", NOW),
    ]
    async with engine.begin() as conn:
        await conn.execute(
            Metering.__table__.insert(),
            [
                {
                    "id": uuid.uuid4(),
                    "tenant_id": tenant,
                    "route": "test",
                    "platform": "anthropic",
                    "model": "model-a",
                    "outcome": "ok",
                    "attempts": 1,
                    "fallback_path": [],
                    "input_tokens": 1,
                    "output_tokens": 1,
                    "cache_creation_input_tokens": 0,
                    "cache_read_input_tokens": 0,
                    "cost_usd": Decimal(cost),
                    "latency_ms": 1,
                    "created_at": at,
                }
                for tenant, cost, at in rows
            ],
        )
    day = NOW.replace(hour=0, minute=0)
    month = datetime(2026, 11, 1, tzinfo=UTC)
    try:
        spend = MeteredSpend(engine)
        assert await spend.since(OUTDOOR, day, month) == (Decimal("1.5"), Decimal("3.5"))
        assert await spend.since(HOME, day, month) == (Decimal(4), Decimal(4))
    finally:
        await engine.dispose()


async def test_rate_limits_are_counted_per_tenant() -> None:
    client = redis.Redis.from_url(REDIS_URL)
    try:
        await client.ping()
    except redis.ConnectionError:
        await client.aclose()
        if os.environ.get("CI"):
            raise
        pytest.skip("Redis is not running; start it with `make up`")
    prefix = f"test-gateway-{uuid.uuid4().hex[:8]}:"
    harness = make_harness(
        {"model-a": [message()] * 3},
        {OUTDOOR: LIMITED, HOME: LIMITED},
        rate_limiter=RedisRateLimiter(client, prefix),
    )
    try:
        for _ in range(2):
            await harness.executor.generate("test", REQUEST, CallContext(tenant_id=OUTDOOR))
        with pytest.raises(GatewayError) as limited:
            await harness.executor.generate("test", REQUEST, CallContext(tenant_id=OUTDOOR))
        await harness.executor.generate("test", REQUEST, CallContext(tenant_id=HOME))
    finally:
        keys = [key async for key in client.scan_iter(f"{prefix}*")]
        if keys:
            await client.delete(*keys)
        await client.aclose()

    assert (limited.value.kind, limited.value.limit) == ("rate_limited", "rate")
    assert len(harness.platform.calls) == 3  # two for Outdoor, one for Home


async def test_rate_limits_let_calls_through_when_redis_is_down() -> None:
    client = redis.Redis.from_url("redis://localhost:1/0", socket_connect_timeout=0.2)
    try:
        assert await RedisRateLimiter(client).allow(OUTDOOR, 1)
    finally:
        await client.aclose()


def _tenant_dir(tmp_path: Path, settings: str) -> Path:
    (tmp_path / "acme").mkdir()
    (tmp_path / "acme" / "gateway.yaml").write_text(settings)
    return tmp_path


@pytest.mark.parametrize(
    ("settings", "problem"),
    [
        ("calls_per_minute: 10\n", "budgets"),
        (
            "budgets: {}\nroutes:\n  nonexistent: {primary: {platform: anthropic, model: "
            "claude-haiku-5-5}, timeout_s: 1, max_tokens: 10}\n",
            "no generate route 'nonexistent'",
        ),
        (
            "budgets: {}\nroutes:\n  smoke: {primary: {platform: anthropic, model: "
            "claude-unpriced}, timeout_s: 1, max_tokens: 10}\n",
            "models without prices",
        ),
        ("budgets: {daily: {soft_usd: 20, hard_usd: 5}}\n", "soft_usd must be below hard_usd"),
    ],
)
def test_invalid_tenant_settings_dont_load(tmp_path: Path, settings: str, problem: str) -> None:
    config = load_config(CONFIG_DIR / "routes.yaml", CONFIG_DIR / "pricing.yaml")

    with pytest.raises(ValueError, match=problem):
        load_tenants(_tenant_dir(tmp_path, settings), config)


def test_the_merchants_settings_load() -> None:
    config = load_config(CONFIG_DIR / "routes.yaml", CONFIG_DIR / "pricing.yaml")

    tenants = load_tenants(CONFIG_DIR.parent / "merchants", config)

    # the system tenant, and the two merchants: the simulated processor's and Stripe's
    assert sorted(tenants) == ["chargeresolve", OUTDOOR, f"{OUTDOOR}-stripe"]
    assert tenants[OUTDOOR].budgets.daily.hard_usd == Decimal(5)
    assert tenants[OUTDOOR].budgets.per_dispute.hard_usd == Decimal(1)
    assert tenants[f"{OUTDOOR}-stripe"].budgets.daily.hard_usd == Decimal(2)
