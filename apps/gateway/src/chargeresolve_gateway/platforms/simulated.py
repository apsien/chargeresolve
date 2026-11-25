"""Simulated platforms for load tests: no model is called and nothing is paid.

Used in place of every real platform when the gateway's SIMULATED_PLATFORMS setting is on,
never otherwise. They answer in the platforms' own shapes, after delays like the real ones,
so the rest of ChargeResolve (the agent loop, its tools, the store's systems, the database) does
its usual work:

- A structured-output request (triage) gets the smallest object its schema allows.
- A resolution step asks for verify_order when the customer's message has an order number
  and an email, then get_order for that order; otherwise for search_knowledge_base with the
  message. After the tool results, it writes a short reply.
- Embeddings are random unit vectors fixed by the text; reranking keeps the order given.

Usage is reported as zero tokens, so nothing counts against the stores' budgets, and request
ids start with "simulated-", so these calls are told apart in the metering table.
"""

import asyncio
import hashlib
import json
import math
import random
import re
import uuid
from collections.abc import AsyncGenerator
from typing import Any

from chargeresolve_gateway.platforms.base import (
    Completion,
    Embeddings,
    InputType,
    OpenStream,
    Ranking,
)

# Delays in seconds, close to what the real platforms take (Haiku for triage, Sonnet with
# adaptive thinking for resolution, Voyage for search).
CREATE_SECONDS = 0.8
FIRST_TOKEN_SECONDS = 1.2
CHUNK_SECONDS = 0.04
EMBED_SECONDS = 0.1
RERANK_SECONDS = 0.2

REPLY = (
    "Thanks for reaching out. This is a simulated reply for a load test: no model wrote it, "
    "and the order and help-center details it would draw on were looked up as usual."
)
_ORDER_ID = re.compile(r"\b[A-Z]{2}-\d{5,}\b")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


def _request_id() -> str:
    return f"simulated-{uuid.uuid4().hex}"


def _message(model: str, content: list[dict[str, Any]], stop_reason: str | None) -> dict[str, Any]:
    return {
        "id": f"msg_{uuid.uuid4().hex}",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": content,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {"input_tokens": 0, "output_tokens": 0},
    }


def _example(schema: dict[str, Any]) -> Any:
    """The smallest value the JSON schema allows: the first enum value, false, 0.9, "en"."""
    if "enum" in schema:
        return schema["enum"][0]
    match schema.get("type"):
        case "object":
            properties = schema.get("properties", {})
            return {name: _example(properties[name]) for name in schema.get("required", [])}
        case "array":
            return []
        case "boolean":
            return False
        case "number":
            return 0.9
        case "integer":
            return 1
        case _:
            return "en"


def _next_block(params: dict[str, Any]) -> dict[str, Any]:
    """The step's one content block: a tool call, or the reply."""
    tools = {tool["name"] for tool in params.get("tools", [])}
    messages = params.get("messages", [])
    last = messages[-1]["content"] if messages else ""
    if isinstance(last, str):
        last = [{"type": "text", "text": last}]
    if any(block.get("type") == "tool_result" for block in last):
        asked = [
            block
            for block in messages[-2]["content"]
            if isinstance(block, dict) and block.get("type") == "tool_use"
        ]
        if asked and asked[-1]["name"] == "verify_order" and "get_order" in tools:
            return _tool_use("get_order", {"order_id": asked[-1]["input"]["order_id"]})
        return {"type": "text", "text": REPLY}
    text = " ".join(block["text"] for block in last if block.get("type") == "text")
    order_id, email = _ORDER_ID.search(text), _EMAIL.search(text)
    if order_id and email and "verify_order" in tools:
        return _tool_use("verify_order", {"order_id": order_id[0], "email": email[0]})
    if text and "search_knowledge_base" in tools:
        return _tool_use("search_knowledge_base", {"query": text[:200]})
    return {"type": "text", "text": REPLY}


def _tool_use(name: str, tool_input: dict[str, Any]) -> dict[str, Any]:
    tool_id = f"toolu_{uuid.uuid4().hex}"
    return {"type": "tool_use", "id": tool_id, "name": name, "input": tool_input}


class SimulatedPlatform:
    name = "simulated"

    async def create(self, model: str, params: dict[str, Any]) -> Completion:
        await asyncio.sleep(CREATE_SECONDS)
        output_format = (params.get("output_config") or {}).get("format") or {}
        if output_format.get("type") == "json_schema":
            text = json.dumps(_example(output_format["schema"]))
        else:
            text = REPLY
        message = _message(model, [{"type": "text", "text": text}], "end_turn")
        return Completion(message=message, request_id=_request_id())

    async def stream(self, model: str, params: dict[str, Any]) -> OpenStream:
        block = _next_block(params)

        async def events() -> AsyncGenerator[dict[str, Any]]:
            yield {"type": "message_start", "message": _message(model, [], None)}
            await asyncio.sleep(FIRST_TOKEN_SECONDS)
            if block["type"] == "tool_use":
                start = {**block, "input": {}}
                deltas = [{"type": "input_json_delta", "partial_json": json.dumps(block["input"])}]
                stop_reason = "tool_use"
            else:
                start = {"type": "text", "text": ""}
                words = block["text"].split(" ")
                deltas = [
                    {"type": "text_delta", "text": " ".join(words[i : i + 3]) + " "}
                    for i in range(0, len(words), 3)
                ]
                stop_reason = "end_turn"
            yield {"type": "content_block_start", "index": 0, "content_block": start}
            for delta in deltas:
                yield {"type": "content_block_delta", "index": 0, "delta": delta}
                await asyncio.sleep(CHUNK_SECONDS)
            yield {"type": "content_block_stop", "index": 0}
            yield {
                "type": "message_delta",
                "delta": {"stop_reason": stop_reason, "stop_sequence": None},
                "usage": {"output_tokens": 0},
            }
            yield {"type": "message_stop"}

        stream = events()
        return OpenStream(events=stream, close=stream.aclose, request_id=_request_id())


class SimulatedRetrievalPlatform:
    name = "simulated"

    async def embed(
        self, model: str, texts: list[str], *, input_type: InputType, dimensions: int
    ) -> Embeddings:
        await asyncio.sleep(EMBED_SECONDS)
        return Embeddings(
            vectors=[_vector(text, dimensions) for text in texts],
            total_tokens=0,
            request_id=_request_id(),
        )

    async def rerank(
        self, model: str, query: str, documents: list[str], *, top_k: int | None
    ) -> Ranking:
        await asyncio.sleep(RERANK_SECONDS)
        count = len(documents) if top_k is None else min(top_k, len(documents))
        results = [(index, 0.9 - 0.8 * index / count) for index in range(count)]
        return Ranking(results=results, total_tokens=0, request_id=_request_id())


def _vector(text: str, dimensions: int) -> list[float]:
    seed = int.from_bytes(hashlib.sha256(text.encode()).digest()[:8], "big")
    rng = random.Random(seed)
    values = [rng.gauss(0, 1) for _ in range(dimensions)]
    norm = math.sqrt(sum(value * value for value in values))
    return [value / norm for value in values]
