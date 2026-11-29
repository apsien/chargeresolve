"""GatewayChatModel: a LangChain chat model whose every call goes through the model gateway.

Each call posts the Messages API request to the gateway's /v1/generate with the agent's
route (the gateway picks the model) and the merchant, and carries the current trace context
(W3C traceparent, from the telemetry library's request hook), so the gateway's llm.call
span sits under the agent that made it. There is no client span of its own.

Conversion, both ways between LangChain messages and the Messages API:
- System messages become `system`; human messages user turns; tool messages `tool_result`
  blocks, with consecutive results merged into one user turn.
- An AI message from this model keeps the response's content blocks as they came back
  (thinking blocks included, which must be passed back unchanged); one written elsewhere
  becomes its text and a `tool_use` block per tool call.
- The response's blocks come back as the AI message's content, its `tool_use` blocks as
  tool calls, with the tokens as usage metadata, and the stop reason, model, and cost.

Structured output (`with_structured_output`, and `create_agent` with a `ProviderStrategy`)
uses the Messages API's own (`output_config.format`), not a forced tool call, which the
current Sonnet refuses.
"""

from collections.abc import Callable, Sequence
from contextvars import ContextVar
from typing import Any

import httpx2
from langchain_core.callbacks import AsyncCallbackManagerForLLMRun, CallbackManagerForLLMRun
from langchain_core.language_models import BaseChatModel, LanguageModelInput
from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import Runnable, RunnableLambda
from langchain_core.tools import BaseTool
from langchain_core.utils.function_calling import convert_to_openai_tool
from pydantic import BaseModel, ConfigDict

from chargeresolve_domain.errors import ModelRefused, ModelUnavailable

Json = dict[str, Any]
# The gateway's error types that are worth trying again later, as an outage.
UNAVAILABLE = {"unavailable", "interrupted"}
# The dispute the calls made in this context serve, sent with each call for the gateway's
# budget per dispute; set by the round around the graph's run.
DISPUTE: ContextVar[str | None] = ContextVar("dispute", default=None)
# The names the round's records hold so far (chargeresolve_agents.tools.names), sent with each
# call for the gateway to mask in what it sends to Langfuse; set by the round, and added to
# as tool results arrive.
NAMES: ContextVar[set[str] | None] = ContextVar("names", default=None)


class GatewayChatModel(BaseChatModel):
    """`http` is a client for the gateway: its address, the service key, a timeout, and the
    telemetry library's request hook (which adds traceparent)."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    http: httpx2.AsyncClient
    route: str
    tenant_id: str

    @property
    def _llm_type(self) -> str:
        return "chargeresolve-gateway"

    @property
    def _identifying_params(self) -> Json:
        return {"route": self.route}

    def bind_tools(
        self,
        tools: Sequence[Json | type | Callable[..., Any] | BaseTool],
        *,
        tool_choice: str | Json | None = None,
        response_format: Json | None = None,
        **kwargs: Any,
    ) -> Runnable[LanguageModelInput, AIMessage]:
        """`response_format` is what `create_agent`'s ProviderStrategy binds (OpenAI's
        shape); it becomes `output_config.format`."""
        params: Json = {"tools": [anthropic_tool(tool) for tool in tools]}
        if tool_choice is not None:
            params["tool_choice"] = _tool_choice(tool_choice)
        if response_format is not None:
            params["output_config"] = {"format": _json_format(response_format)}
        return self.bind(request=params, **kwargs)

    def with_structured_output(  # type: ignore[override]
        self, schema: type[BaseModel], *, include_raw: bool = False, **kwargs: Any
    ) -> Runnable[LanguageModelInput, BaseModel]:
        if include_raw or kwargs:
            raise ValueError("Only a Pydantic schema, without include_raw, is supported")
        output_format = {"type": "json_schema", "schema": strict_schema(schema)}
        bound = self.bind(request={"output_config": {"format": output_format}})

        def parse(message: AIMessage) -> BaseModel:
            return schema.model_validate_json(message.text)

        return bound | RunnableLambda(parse)

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        raise NotImplementedError("GatewayChatModel is async only: use ainvoke")

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        request = {**to_messages_api(messages), **kwargs.get("request", {})}
        if stop:
            request["stop_sequences"] = stop
        body = {"route": self.route, "tenant_id": self.tenant_id, "request": request}
        if (dispute_id := DISPUTE.get()) is not None:
            body["dispute_id"] = dispute_id
        if names := NAMES.get():
            body["mask"] = sorted(names)
        try:
            response = await self.http.post("/v1/generate", json=body)
        except httpx2.HTTPError as exc:
            raise ModelUnavailable(f"Model gateway unreachable: {exc!r}") from exc
        if response.status_code != 200:
            raise _gateway_error(response)
        return ChatResult(generations=[ChatGeneration(message=from_response(response.json()))])


def to_messages_api(messages: Sequence[BaseMessage]) -> Json:
    """LangChain messages as the Messages API's `system` and `messages`."""
    system: list[str] = []
    turns: list[Json] = []

    def add(role: str, blocks: list[Json]) -> None:
        if turns and turns[-1]["role"] == role:
            turns[-1]["content"].extend(blocks)
        else:
            turns.append({"role": role, "content": blocks})

    for message in messages:
        if isinstance(message, SystemMessage):
            system.append(message.text)
        elif isinstance(message, HumanMessage):
            add("user", _blocks(message.content))
        elif isinstance(message, ToolMessage):
            result: Json = {
                "type": "tool_result",
                "tool_use_id": message.tool_call_id,
                "content": message.text or "(no output)",
            }
            if message.status == "error":
                result["is_error"] = True
            add("user", [result])
        elif isinstance(message, AIMessage):
            add("assistant", _assistant_blocks(message))
        else:
            raise ValueError(f"Unsupported message type: {type(message).__name__}")
    request: Json = {"messages": turns}
    if system:
        request["system"] = "\n\n".join(system)
    return request


def from_response(body: Json) -> AIMessage:
    """The gateway's answer as an AI message: the content blocks as they came back."""
    message = body["message"]
    blocks = message["content"]
    usage = body["usage"]
    return AIMessage(
        content=blocks,
        tool_calls=[
            {"name": b["name"], "args": b["input"], "id": b["id"], "type": "tool_call"}
            for b in blocks
            if b["type"] == "tool_use"
        ],
        usage_metadata={
            "input_tokens": usage["input_tokens"],
            "output_tokens": usage["output_tokens"],
            "total_tokens": usage["input_tokens"] + usage["output_tokens"],
        },
        response_metadata={
            "stop_reason": message.get("stop_reason"),
            "model_name": body["model"],
            "cost_usd": body["cost_usd"],
            "call_id": body["call_id"],
        },
    )


def anthropic_tool(tool: Json | type | Callable[..., Any] | BaseTool) -> Json:
    """A LangChain tool (or Pydantic class, function, or OpenAI-shaped dict) as a Messages
    API tool definition."""
    if isinstance(tool, dict) and "input_schema" in tool:
        return tool
    function = convert_to_openai_tool(tool)["function"]
    return {
        "name": function["name"],
        "description": function.get("description", ""),
        "input_schema": function.get("parameters") or {"type": "object", "properties": {}},
    }


def strict_schema(schema: type[BaseModel]) -> Json:
    """A Pydantic model's JSON schema as structured outputs want it: every object closed."""
    closed: Json = _closed(schema.model_json_schema())
    return closed


def _closed(node: Any) -> Any:
    if isinstance(node, dict):
        closed = {key: _closed(value) for key, value in node.items()}
        if closed.get("type") == "object":
            closed["additionalProperties"] = False
        return closed
    if isinstance(node, list):
        return [_closed(item) for item in node]
    return node


def _json_format(response_format: Json) -> Json:
    if response_format.get("type") != "json_schema":
        raise ValueError(f"Unsupported response_format: {response_format.get('type')!r}")
    return {"type": "json_schema", "schema": _closed(response_format["json_schema"]["schema"])}


def _tool_choice(choice: str | Json) -> Json:
    if isinstance(choice, dict):
        return choice
    if choice in ("auto", "none"):
        return {"type": choice}
    if choice in ("any", "required"):
        return {"type": "any"}
    return {"type": "tool", "name": choice}


def _blocks(content: str | list[Any]) -> list[Json]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    return [{"type": "text", "text": c} if isinstance(c, str) else c for c in content]


def _assistant_blocks(message: AIMessage) -> list[Json]:
    """The blocks as the model sent them when they include its tool calls; otherwise the
    text and a tool_use block per tool call."""
    blocks = [b for b in _blocks(message.content) if b.get("type") != "text" or b.get("text")]
    if any(b.get("type") == "tool_use" for b in blocks):
        return blocks
    for call in message.tool_calls:
        blocks.append(
            {"type": "tool_use", "id": call["id"], "name": call["name"], "input": call["args"]}
        )
    return blocks


def _gateway_error(response: httpx2.Response) -> Exception:
    limit: str | None = None
    try:
        error = response.json()["error"]
        kind, text = str(error["type"]), str(error["message"])
        limit = str(error["limit"]) if error.get("limit") else None
    except (ValueError, KeyError, TypeError, AttributeError):
        kind, text = "error", response.text[:200]
    if kind in UNAVAILABLE or response.status_code >= 500:
        return ModelUnavailable(f"{kind}: {text}")
    return ModelRefused(kind, text, limit)
