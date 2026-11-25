"""A store's tools on its MCP server, checked against a reviewed copy.

The copy (the "pins": each tool's name, description, input and output schemas, and
annotations, as the server listed them when someone reviewed them) is what ChargeResolve trusts.
The server's live list is compared with it when first used, every few minutes after, and
after a failure; a tool that differs, or isn't pinned, is never called: its calls fail as if
the server were down, and the difference is logged and counted (`mcp.pin_mismatches`). This
stops a server from changing what a tool does, or what the model reads about it, unreviewed.

Arguments are checked against the pinned input schema before a call (a mismatch is refused
as an invalid request, as the store would) and results against the pinned output schema
after; a result that doesn't match is an error, never passed on.

Each call is one HTTP request to the server (streamable HTTP, stateless): a client per call,
after the protocol version is agreed once, and the tool list cached between checks.
"""

import json
import logging
import time
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx2
from jsonschema import Draft202012Validator
from mcp import Client
from mcp.client.caching import CacheConfig, InMemoryResponseCacheStore
from mcp.client.streamable_http import streamable_http_client
from mcp_types import DiscoverResult, Tool

from chargeresolve_domain.errors import UpstreamError
from chargeresolve_telemetry import METER, TRACER

logger = logging.getLogger(__name__)

Json = dict[str, Any]

# The parts of a tool that are pinned: what the model reads, what goes in and comes out, and
# what the server says the tool does to its data.
PINNED_FIELDS = ("name", "description", "inputSchema", "outputSchema", "annotations")
CHECK_EVERY_S = 300.0

_MISMATCHES = METER.create_counter(
    "mcp.pin_mismatches", description="MCP tools that differ from their reviewed copy"
)
_CALLS = METER.create_counter("mcp.calls", description="MCP tool calls, by tool and outcome")


class ToolRefused(Exception):
    """The tool ran and refused: the store's code and message."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code, self.message = code, message


class NotAsReviewed(UpstreamError):
    """The tool differs from its reviewed copy, or isn't in it: never called."""


def load_pins(path: Path) -> dict[str, Json]:
    """The reviewed copy of a server's tools, by name."""
    tools = json.loads(path.read_text())["tools"]
    return {tool["name"]: tool for tool in tools}


def pinned_form(tool: Tool) -> Json:
    """A listed tool as it is pinned."""
    listed = tool.model_dump(mode="json", by_alias=True, exclude_none=True)
    return {field: listed[field] for field in PINNED_FIELDS if field in listed}


def differences(pins: Mapping[str, Json], listed: list[Tool]) -> dict[str, str]:
    """Tool name -> what differs from its pinned copy: changed, not pinned, or missing."""
    live = {tool.name: pinned_form(tool) for tool in listed}
    found = {}
    for name, tool in live.items():
        if name not in pins:
            found[name] = "not pinned"
        elif tool != pins[name]:
            changed = [f for f in PINNED_FIELDS if tool.get(f) != pins[name].get(f)]
            found[name] = f"changed: {', '.join(changed)}"
    for name in pins.keys() - live.keys():
        found[name] = "missing"
    return found


class McpTools:
    """One store's tools on an MCP server, as its credentials see them. `http` carries the
    server's address, the store's bearer token, timeouts, and the telemetry hooks."""

    def __init__(self, http: httpx2.AsyncClient, path: str, pins: Mapping[str, Json], label: str):
        self._http, self._path, self._pins, self._label = http, path, pins, label
        self._inputs = {name: _validator(tool["inputSchema"]) for name, tool in pins.items()}
        self._outputs = {
            name: _validator(tool["outputSchema"])
            for name, tool in pins.items()
            if "outputSchema" in tool
        }
        self._cache = InMemoryResponseCacheStore()
        self._version: str | None = None  # the protocol version agreed
        self._discovered: DiscoverResult | None = None
        self._checked_at: float | None = None
        self._refused: set[str] = set()

    @property
    def pins(self) -> Mapping[str, Json]:
        return self._pins

    async def list_tools(self) -> list[Tool]:
        """The server's live list, for review (make mcp-pin)."""
        async with self._client() as client:
            return (await client.list_tools(cache_mode="refresh")).tools

    async def call(self, name: str, arguments: Json) -> Json:
        """Calls a pinned tool and returns its structured result. Raises ToolRefused when the
        tool refuses, and UpstreamError when the server can't be reached, differs from the
        pins, or answers with something that doesn't match them."""
        attributes = {"store": self._label, "tool": name}
        with TRACER.start_as_current_span("mcp.call", attributes=attributes) as span:
            try:
                result = await self._call(name, arguments)
            except ToolRefused:
                span.set_attribute("outcome", "refused")
                _CALLS.add(1, {**attributes, "outcome": "refused"})
                raise
            except UpstreamError as exc:
                span.set_attribute("outcome", "failed")
                _CALLS.add(1, {**attributes, "outcome": "failed"})
                if not isinstance(exc, NotAsReviewed):
                    self._checked_at = None  # check the server again before the next call
                raise
            span.set_attribute("outcome", "ok")
            _CALLS.add(1, {**attributes, "outcome": "ok"})
            return result

    async def _call(self, name: str, arguments: Json) -> Json:
        if name not in self._pins:
            raise NotAsReviewed(f"MCP tool {name!r} isn't pinned")
        # Refused here, as the store would: an invalid request, so not one to retry.
        unknown = sorted(arguments.keys() - self._pins[name]["inputSchema"]["properties"].keys())
        if unknown:
            raise ToolRefused("invalid_request", f"Not arguments of {name}: {unknown}")
        problem = _first_error(self._inputs[name], arguments)
        if problem:
            raise ToolRefused("invalid_request", f"Arguments for {name} don't match: {problem}")
        await self._check()
        if name in self._refused:
            raise NotAsReviewed(f"MCP tool {name!r} differs from its reviewed copy")
        try:
            async with self._client() as client:
                result = await client.call_tool(name, arguments)
        except Exception as exc:  # the transport's and the protocol's errors alike
            raise UpstreamError(f"MCP call {name!r} failed: {exc!r}") from exc
        if result.is_error:
            raise _refusal(name, result.content)
        structured = result.structured_content
        validator = self._outputs.get(name)
        if not isinstance(structured, dict) or validator is None:
            raise UpstreamError(f"MCP tool {name!r} returned no structured result")
        problem = _first_error(validator, structured)
        if problem:
            raise UpstreamError(f"MCP tool {name!r} returned an unexpected result: {problem}")
        return structured

    async def _check(self) -> None:
        """Compares the live list with the pins, when due."""
        now = time.monotonic()
        if self._checked_at is not None and now - self._checked_at < CHECK_EVERY_S:
            return
        try:
            listed = await self.list_tools()
        except Exception as exc:
            raise UpstreamError(f"MCP server unavailable: {exc!r}") from exc
        found = differences(self._pins, listed)
        for name, what in sorted(found.items()):
            logger.error("MCP tool %r on %s isn't as reviewed: %s", name, self._label, what)
            _MISMATCHES.add(1, {"store": self._label, "tool": name})
        self._refused = set(found)
        self._checked_at = now

    @asynccontextmanager
    async def _client(self) -> AsyncIterator[Client]:
        transport = streamable_http_client(self._path, http_client=self._http)
        cache = CacheConfig(
            store=self._cache,
            partition=self._label,
            target_id=f"{self._http.base_url}{self._path}",  # one server, so one cache
            default_ttl_ms=300_000,
        )
        if self._discovered is None:
            # The first client agrees the protocol version; later ones reuse it.
            async with Client(transport, cache=cache) as client:
                self._discovered = getattr(client.session, "discover_result", None)
                self._version = client.protocol_version
                yield client
            return
        async with Client(
            transport, mode=self._version or "auto", prior_discover=self._discovered, cache=cache
        ) as client:
            yield client


def _validator(schema: Json) -> Draft202012Validator:
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


def _first_error(validator: Draft202012Validator, value: Any) -> str | None:
    for error in validator.iter_errors(value):
        where = ".".join(map(str, error.absolute_path)) or "(top)"
        return f"{where}: {error.message}"
    return None


def _refusal(name: str, content: list[Any]) -> Exception:
    """A tool error: {"code", "message"} as JSON in its text, after the SDK's prefix. A
    store that couldn't answer ("unavailable") is an UpstreamError."""
    text = " ".join(getattr(block, "text", "") for block in content)
    try:
        error = json.loads(text[text.index("{") :])
        code, message = str(error["code"]), str(error.get("message", ""))
    except (ValueError, KeyError, TypeError):
        return UpstreamError(f"MCP tool {name!r} failed: {text[:200]}")
    if code == "unavailable":
        return UpstreamError(f"MCP tool {name!r}: {message}")
    return ToolRefused(code, message)
