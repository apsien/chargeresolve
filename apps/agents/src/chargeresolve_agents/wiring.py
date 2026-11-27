"""The real systems for the graph: the MCP servers through the reviewed tool copies, the
model gateway, and Postgres for the runs, the checkpoints, and the networks' rules."""

from collections.abc import AsyncIterator, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass

import httpx2
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from pydantic import SecretStr
from sqlalchemy import make_url
from sqlalchemy.ext.asyncio import create_async_engine

import chargeresolve_telemetry as telemetry
from chargeresolve_adapters.mcp import McpTools, load_pins
from chargeresolve_adapters.settings import Settings as AdapterSettings
from chargeresolve_agents import graph, retrieval, rules
from chargeresolve_agents.chat_model import GatewayChatModel
from chargeresolve_agents.rounds import Rounds
from chargeresolve_agents.settings import Settings

# A model call waits for the gateway's retries and fallbacks; a tool call doesn't take long.
MODEL_TIMEOUT_S = 600.0
TOOL_TIMEOUT_S = 30.0


@dataclass(frozen=True)
class Wired:
    rounds: Rounds
    systems: graph.Systems


@asynccontextmanager
async def wired(settings: Settings | None = None) -> AsyncIterator[Wired]:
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
        processor = await _tools(
            stack,
            adapters.processor_url,
            adapters.processor_mcp_tokens,
            settings.merchant,
            "processor",
            adapters,
        )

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

        engine = create_async_engine(settings.database_url)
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
        )
        url = make_url(settings.database_url)
        checkpointer = await stack.enter_async_context(
            AsyncPostgresSaver.from_conn_string(
                url.set(drivername="postgresql").render_as_string(hide_password=False)
            )
        )
        await checkpointer.setup()  # its own tables, created once
        rounds = Rounds(engine, systems, checkpointer, settings.merchant)
        yield Wired(rounds=rounds, systems=systems)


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
