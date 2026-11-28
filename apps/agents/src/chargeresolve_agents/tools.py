"""The merchant's systems as the agents see them: each reviewed (pinned) MCP tool as a
LangChain tool, called through the MCP client, so its reviewed copy, schema checks, tokens,
and metrics apply to every call an agent makes.

Every tool result is also read for the ids the evidence may cite (`sources`): an order,
a tracking event, a proof of delivery, a refund, a return, a charge, a support message, a
product, a policy. An evidence item counts only if its source
came back from a tool the agent called; that check is code, not the model. And for the
names it holds (`names`): the signer of a delivery, masked in what goes to Langfuse and in
the masked columns of `decisions`.
"""

import json
from collections.abc import Iterable, Mapping
from typing import Any, Protocol

from langchain_core.tools import StructuredTool, ToolException

from chargeresolve_adapters.mcp import ToolRefused
from chargeresolve_agents.chat_model import NAMES
from chargeresolve_telemetry import TRACER

Json = dict[str, Any]

# A result's keys that hold citable ids, and the prefix each id is cited with.
SOURCE_KEYS = {
    "order_id": "order",
    "event_id": "tracking",
    "refund_id": "refund",
    "return_id": "return",
    "charge_id": "charge",
    "pod_id": "pod",
    "message_id": "message",
    "sku": "product",
    "policy_id": "policy",
}
# A result's keys that hold a person's name. The other tools' results hold none: the store's
# and carrier's views leave names out, and the support desk masks its customers' names.
NAME_KEYS = ("signed_by",)
# Arguments that are ids, so they may go on a tool's span.
ID_ARGUMENTS = ("order_id", "charge_id", "dispute_id", "customer_id")


class ToolCaller(Protocol):
    """A server's pinned tools: chargeresolve_adapters.mcp.McpTools, or a fake in tests."""

    @property
    def pins(self) -> Mapping[str, Json]: ...

    async def call(self, name: str, arguments: Json) -> Json: ...


def sources(result: Any) -> set[str]:
    """The citable ids in a tool result, as they are cited: "refund:LO-100123-R1"."""
    found: set[str] = set()
    if isinstance(result, dict):
        for key, value in result.items():
            if key in SOURCE_KEYS and isinstance(value, str) and value:
                found.add(f"{SOURCE_KEYS[key]}:{value}")
            else:
                found |= sources(value)
    elif isinstance(result, list):
        for item in result:
            found |= sources(item)
    return found


def names(result: Any) -> set[str]:
    """The people's names in a tool result, or in a round's records."""
    found: set[str] = set()
    if isinstance(result, dict):
        for key, value in result.items():
            if key in NAME_KEYS and isinstance(value, str) and value.strip():
                found.add(value)
            else:
                found |= names(value)
    elif isinstance(result, list):
        for item in result:
            found |= names(item)
    return found


def langchain_tools(server: ToolCaller, names: Iterable[str]) -> list[StructuredTool]:
    """The named pinned tools, with their reviewed descriptions and input schemas. A tool
    that refuses (an unknown order, say) answers the model with the refusal; a server that
    fails raises, and the agent fails with it."""
    return [_tool(server, name) for name in names]


async def call_tool(server: ToolCaller, name: str, arguments: Json) -> Json:
    """One tool call, as a Langfuse tool observation with its id arguments (no result). The
    names in its result join the round's, for the model calls after it."""
    ids = {k: str(v) for k, v in arguments.items() if k in ID_ARGUMENTS}
    attributes = {"langfuse.observation.type": "tool", "tool": name, **ids}
    with TRACER.start_as_current_span(name, attributes=attributes) as span:
        try:
            result = await server.call(name, arguments)
        except ToolRefused as exc:
            span.set_attribute("outcome", exc.code)
            raise
        span.set_attribute("sources.count", len(sources(result)))
        if (known := NAMES.get()) is not None:
            known |= names(result)
        return result


def _tool(server: ToolCaller, name: str) -> StructuredTool:
    pin = server.pins[name]

    async def call(**arguments: Any) -> str:
        try:
            return json.dumps(await call_tool(server, name, arguments))
        except ToolRefused as exc:
            raise ToolException(f"{exc.code}: {exc.message}") from exc

    return StructuredTool(
        name=name,
        description=pin["description"],
        args_schema=pin["inputSchema"],
        coroutine=call,
        handle_tool_error=True,
    )
