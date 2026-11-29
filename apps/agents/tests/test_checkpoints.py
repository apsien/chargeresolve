"""The rounds' checkpoints after Postgres closes their connections (a restart, a crash's
recovery): through the pool, the next round carries on with a new connection; with the
single connection used before, it fails until the process is restarted."""

from collections.abc import Callable
from typing import Any, TypedDict

import psycopg
import pytest
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.graph import StateGraph
from sqlalchemy import create_engine, make_url, text

from chargeresolve_agents.wiring import checkpoints

pytestmark = pytest.mark.anyio


class Count(TypedDict):
    n: int


def counter(checkpointer: AsyncPostgresSaver) -> Any:
    """A one-step graph that adds one, checkpointed after each step."""
    graph = StateGraph(Count)
    graph.add_node("add", lambda state: {"n": state["n"] + 1})
    graph.set_entry_point("add")
    graph.set_finish_point("add")
    return graph.compile(checkpointer=checkpointer)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def database_url(make_database: Callable[[str], str]) -> str:
    return make_database("chargeresolve_checkpoints_test")


def end_connections(database_url: str) -> int:
    """Ends every other connection to the database, as Postgres does when it restarts."""
    engine = create_engine(database_url)
    name = make_url(database_url).database
    with engine.connect() as conn:
        ended = conn.scalar(
            text(
                "SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity"
                " WHERE datname = :name AND pid <> pg_backend_pid()"
            ),
            {"name": name},
        )
    engine.dispose()
    return int(ended or 0)


async def test_through_the_pool_a_round_carries_on_after_its_connections_are_ended(
    database_url: str,
) -> None:
    config: RunnableConfig = {"configurable": {"thread_id": "t-1"}}
    async with checkpoints(database_url) as checkpointer:
        graph = counter(checkpointer)
        assert (await graph.ainvoke({"n": 0}, config))["n"] == 1

        assert end_connections(database_url) >= 1

        assert (await graph.ainvoke({"n": 1}, config))["n"] == 2
        saved = await checkpointer.aget_tuple(config)
        assert saved is not None and saved.checkpoint["channel_values"]["n"] == 2


async def test_with_one_connection_a_round_fails_after_it_is_ended(database_url: str) -> None:
    """What the pool replaced: shows the test above checks what changed."""
    config: RunnableConfig = {"configurable": {"thread_id": "t-1"}}
    url = make_url(database_url).set(drivername="postgresql")
    async with AsyncPostgresSaver.from_conn_string(
        url.render_as_string(hide_password=False)
    ) as checkpointer:
        await checkpointer.setup()
        graph = counter(checkpointer)
        await graph.ainvoke({"n": 0}, config)

        end_connections(database_url)

        with pytest.raises(psycopg.OperationalError):
            await graph.ainvoke({"n": 1}, config)
