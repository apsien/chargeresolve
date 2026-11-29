"""The real systems for the graph: the MCP servers through the reviewed tool copies, the
model gateway, and Postgres for the runs, the checkpoints, and the networks' rules. The
merchant's processor server is the one its merchant.yaml names: `processor` (the simulated
one) or `stripe` (the Stripe bridge)."""

from collections.abc import AsyncIterator, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import httpx2
import yaml
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg import AsyncConnection
from psycopg.rows import DictRow, dict_row
from psycopg_pool import AsyncConnectionPool
from pydantic import SecretStr
from sqlalchemy import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

import chargeresolve_telemetry as telemetry
from chargeresolve_adapters.mcp import McpTools, load_pins
from chargeresolve_adapters.settings import Settings as AdapterSettings
from chargeresolve_agents import graph, retrieval, rules
from chargeresolve_agents.chat_model import GatewayChatModel
from chargeresolve_agents.rounds import Rounds
from chargeresolve_agents.settings import Settings
from chargeresolve_policy.rules import Policy, load_policy

# A model call waits for the gateway's retries and fallbacks; a tool call doesn't take long.
MODEL_TIMEOUT_S = 600.0
TOOL_TIMEOUT_S = 30.0
MERCHANTS_DIR = Path("config/merchants")
# A processor's limit on a response's text, in characters across its fields: Stripe's
# "combined character count of all fields is limited to 150,000" (its disputes API).
TEXT_LIMITS = {"stripe": 150_000}


@dataclass(frozen=True)
class Wired:
    rounds: Rounds
    systems: graph.Systems
    engine: AsyncEngine  # ChargeResolve's database
    processor: str  # the merchant's processor server: processor or stripe


CHECKPOINT_CONNECTIONS = 5


@asynccontextmanager
async def checkpoints(database_url: str) -> AsyncIterator[AsyncPostgresSaver]:
    """The rounds' checkpoints in Postgres, through a small pool rather than one connection:
    each connection is checked before it's used, so one Postgres closed (a restart, a crash's
    recovery) is replaced instead of failing every later round and request. Set up as the
    checkpointer needs: autocommit, no prepared statements, rows as dictionaries."""
    conninfo = make_url(database_url).set(drivername="postgresql")
    pool: AsyncConnectionPool[AsyncConnection[DictRow]] = AsyncConnectionPool(
        conninfo.render_as_string(hide_password=False),
        min_size=1,
        max_size=CHECKPOINT_CONNECTIONS,
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
        check=AsyncConnectionPool.check_connection,
        open=False,
    )
    async with pool:
        checkpointer = AsyncPostgresSaver(pool)
        await checkpointer.setup()  # its own tables, created once
        yield checkpointer


@asynccontextmanager
async def wired(settings: Settings | None = None, policy: bool = True) -> AsyncIterator[Wired]:
    """The round graph and its connections; with `policy` false, rounds ignore the
    merchant's policy, and every decision is a person's (the evals)."""
    settings = settings or Settings()
    adapters = AdapterSettings()
    if settings.gateway_api_key is None:
        raise RuntimeError("GATEWAY_API_KEY is not set: add it to .env (see .env.example)")
    async with AsyncExitStack() as stack:
        gateway = await stack.enter_async_context(
            httpx2.AsyncClient(
                base_url=settings.gateway_url,
                headers={"Authorization": f"Bearer {settings.gateway_api_key.get_secret_value()}"},
                timeout=MODEL_TIMEOUT_S,
                event_hooks=telemetry.HTTP_HOOKS,
            )
        )
        store = await _tools(
            stack, adapters.store_url, adapters.store_mcp_tokens, settings.store, "store", adapters
        )
        server = processor_server(settings.merchant)
        processor_url, tokens = {
            "processor": (adapters.processor_url, adapters.processor_mcp_tokens),
            "stripe": (adapters.stripe_url, adapters.stripe_mcp_tokens),
        }[server]
        processor = await _tools(stack, processor_url, tokens, settings.merchant, server, adapters)

        carrier = await _tools(
            stack,
            adapters.carrier_url,
            adapters.carrier_mcp_tokens,
            settings.merchant,
            "carrier",
            adapters,
        )
        support = await _tools(
            stack,
            adapters.support_url,
            adapters.support_mcp_tokens,
            settings.merchant,
            "support",
            adapters,
        )

        def model(route: str) -> GatewayChatModel:
            return GatewayChatModel(http=gateway, route=route, tenant_id=settings.merchant)

        # Each connection checked before use, as the checkpoints' are: one Postgres closed is
        # replaced rather than failing a request.
        engine = create_async_engine(settings.database_url, pool_pre_ping=True)
        stack.push_async_callback(engine.dispose)
        search = retrieval.RulesSearch(engine, retrieval.Gateway(gateway, settings.merchant))

        systems = graph.Systems(
            store=store,
            processor=processor,
            carrier=carrier,
            support=support,
            model=model,
            minimum=graph.load_minimum(settings.rules_dir / "agents.yaml"),
            requirements=rules.load_requirements(settings.rules_dir / "requirements.yaml"),
            rules_search=search.search,
            text_limit=TEXT_LIMITS.get(server),
        )
        checkpointer = await stack.enter_async_context(checkpoints(settings.database_url))
        merchant_rules = merchant_policy(settings.merchant) if policy else None
        rounds = Rounds(
            engine, systems, checkpointer, settings.merchant, None, merchant_rules, server
        )
        yield Wired(rounds=rounds, systems=systems, engine=engine, processor=server)


def merchant_policy(merchant: str, merchants_dir: Path = MERCHANTS_DIR) -> Policy | None:
    """The merchant's policy (policy.yaml), checked when loaded; none when it has no file,
    and then every decision is a person's."""
    path = merchants_dir / merchant / "policy.yaml"
    return load_policy(path) if path.exists() else None


def processor_server(merchant: str, merchants_dir: Path = MERCHANTS_DIR) -> str:
    """The merchant's processor server, from its merchant.yaml: processor or stripe."""
    path = merchants_dir / merchant / "merchant.yaml"
    if not path.exists():
        raise RuntimeError(f"No merchant {merchant!r}: {path} doesn't exist")
    server = str((yaml.safe_load(path.read_text()) or {}).get("processor", "processor"))
    if server not in ("processor", "stripe"):
        raise RuntimeError(f"{path}: processor is {server!r}; it must be processor or stripe")
    return server


async def _tools(
    stack: AsyncExitStack,
    url: str,
    tokens: Mapping[str, SecretStr],
    key: str,
    server: str,
    adapters: AdapterSettings,
) -> McpTools:
    token = tokens.get(key)
    if token is None:
        raise RuntimeError(f"{server.upper()}_MCP_TOKENS has no token for {key!r}")
    secret = token.get_secret_value()
    http = await stack.enter_async_context(
        httpx2.AsyncClient(
            base_url=url,
            headers={"Authorization": f"Bearer {secret}"},
            timeout=TOOL_TIMEOUT_S,
            event_hooks=telemetry.HTTP_HOOKS,
        )
    )
    return McpTools(http, "/mcp/", load_pins(adapters.mcp_pins_dir / f"{server}.json"), server)
