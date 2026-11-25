"""The graph of one round of a dispute: from the dispute to evidence submitted, with a
person's approval in between.

1. supervisor: reads the dispute and chooses the evidence agents its reason code needs.
2. evidence agents, in parallel (order, shipping, history): each a tool-calling agent with
   its own tools and a limit of 8 steps, reporting evidence items. An item counts only if
   its source id came back from a tool the agent called (checked in code).
3. writer: fills the processor's evidence fields from the evidence, citing source ids.
4. reviewer: a citation to an unknown source, or a field without one, fails in code;
   otherwise the model checks each claim against what it cites. The writer is sent back at
   most twice; after that the draft goes to approval with the reviewer's fixes.
5. approval: an interrupt with the draft. The answer is approve, edit (changed fields),
   or drop.
6. submit (code): submit_evidence with the idempotency key `<dispute_id>:<round>`, so a
   round is submitted once however often this node runs.

Each node is a Langfuse observation (agent or chain) whose span carries ids and counts
only, never tool results or model text; the gateway's generations nest under them.
"""

import json
import operator
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Annotated, Any, Literal, TypedDict

from langchain.agents import create_agent
from langchain.agents.structured_output import ProviderStrategy
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.errors import GraphRecursionError
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Send, interrupt
from opentelemetry.trace import Span
from pydantic import BaseModel

from chargeresolve_adapters.mcp import ToolRefused
from chargeresolve_agents import prompts
from chargeresolve_agents.tools import ToolCaller, call_tool, langchain_tools, sources
from chargeresolve_telemetry import TRACER

Json = dict[str, Any]
AgentName = Literal["order", "shipping", "history"]
FieldName = Literal[
    "product_description",
    "customer_communication",
    "shipping_carrier",
    "shipping_tracking_number",
    "shipping_date",
    "shipping_address",
    "refund_policy",
    "refund_refusal_explanation",
    "uncategorized_text",
]
MAX_STEPS = 8  # model calls per evidence agent
MAX_DRAFTS = 3  # the first, and at most two sent back by the reviewer


@dataclass(frozen=True)
class Systems:
    """What the graph works with: the store's and the processor's tools, and a chat model
    per gateway route."""

    store: ToolCaller
    processor: ToolCaller
    model: Callable[[str], BaseChatModel]


@dataclass(frozen=True)
class AgentSpec:
    prompt: str
    tools: tuple[tuple[str, str], ...]  # (server, tool)


AGENTS: dict[str, AgentSpec] = {
    "order": AgentSpec(prompts.ORDER, (("store", "get_order"),)),
    "shipping": AgentSpec(prompts.SHIPPING, (("store", "get_shipment_tracking"),)),
    "history": AgentSpec(
        prompts.HISTORY,
        (("store", "get_order"), ("store", "list_recent_orders"), ("processor", "get_charge")),
    ),
}


# What the models return.


class Plan(BaseModel):
    agents: list[AgentName]


class Item(BaseModel):
    source: str
    finding: str
    tool: str


class Findings(BaseModel):
    items: list[Item]


class DraftField(BaseModel):
    field: FieldName
    text: str
    sources: list[str]


class Draft(BaseModel):
    fields: list[DraftField]


class Review(BaseModel):
    ok: bool
    fixes: list[str]


class RoundState(TypedDict, total=False):
    dispute_id: str
    round: int
    trace: dict[str, str]  # the round's trace context, so a later resume continues it
    dispute: Json
    agents: list[str]
    evidence: Annotated[list[Json], operator.add]  # {agent, source, finding, tool}
    dropped: Annotated[list[Json], operator.add]  # items whose source no tool returned
    failed_agents: Annotated[list[str], operator.add]
    draft: dict[str, Json]  # field -> {text, sources}
    drafts: int
    review: Json  # {ok, fixes, by: code | model}
    decision: Json  # {action: approve | edit | drop, fields?}
    submission: Json  # {status: won | lost} or {refused, message}


class EvidenceTask(TypedDict):
    agent: str
    dispute: Json


@contextmanager
def observe(name: str, kind: str, **attributes: Any) -> Iterator[Span]:
    """A Langfuse observation (agent, chain, or tool) for ids and counts only."""
    with TRACER.start_as_current_span(
        name, attributes={"langfuse.observation.type": kind, **attributes}
    ) as span:
        yield span


def build(systems: Systems, checkpointer: BaseCheckpointSaver[Any] | None) -> CompiledStateGraph:  # type: ignore[type-arg]
    servers = {"store": systems.store, "processor": systems.processor}

    async def supervisor(state: RoundState) -> RoundState:
        dispute_id = state["dispute_id"]
        with observe("supervisor", "agent", dispute_id=dispute_id) as span:
            dispute = await call_tool(systems.processor, "get_dispute", {"dispute_id": dispute_id})
            model = systems.model("supervisor").with_structured_output(Plan)
            plan = await model.ainvoke(
                [SystemMessage(prompts.SUPERVISOR), HumanMessage(_dispute_brief(dispute))]
            )
            assert isinstance(plan, Plan)
            agents: list[str] = [name for name in AGENTS if name in plan.agents] or list(AGENTS)
            span.set_attribute("reason_code", dispute["reason_code"])
            span.set_attribute("agents", agents)
        return {"dispute": dispute, "agents": agents}

    def fan_out(state: RoundState) -> list[Send]:
        return [
            Send("evidence", EvidenceTask(agent=name, dispute=state["dispute"]))
            for name in state["agents"]
        ]

    async def evidence(task: EvidenceTask) -> RoundState:
        name, dispute = task["agent"], task["dispute"]
        spec = AGENTS[name]
        with observe(name, "agent", agent=name, dispute_id=dispute["dispute_id"]) as span:
            tools = [
                t for server, tool in spec.tools for t in langchain_tools(servers[server], [tool])
            ]
            agent = create_agent(
                systems.model("evidence"),
                tools,
                system_prompt=spec.prompt,
                response_format=ProviderStrategy(Findings),
            )
            try:
                result = await agent.ainvoke(
                    {"messages": [HumanMessage(_dispute_brief(dispute))]},
                    {"recursion_limit": 2 * MAX_STEPS + 1},
                )
            except GraphRecursionError:
                span.set_attribute("outcome", "step_limit")
                return {"failed_agents": [name]}
            seen, called = _tool_results(result["messages"])
            findings = result.get("structured_response")
            items = findings.items if isinstance(findings, Findings) else []
            kept = [
                {"agent": name, **item.model_dump()}
                for item in items
                if item.source in seen and item.tool in called
            ]
            dropped = [
                {"agent": name, **item.model_dump()}
                for item in items
                if not (item.source in seen and item.tool in called)
            ]
            span.set_attribute("evidence.count", len(kept))
            span.set_attribute("evidence.sources", sorted({i["source"] for i in kept}))
            span.set_attribute("evidence.dropped", len(dropped))
        return {"evidence": kept, "dropped": dropped}

    async def writer(state: RoundState) -> RoundState:
        drafts = state.get("drafts", 0) + 1
        with observe("writer", "agent", dispute_id=state["dispute_id"], draft=drafts) as span:
            request: Json = {"dispute": state["dispute"], "evidence": state.get("evidence", [])}
            review = state.get("review")
            if review and not review["ok"]:
                request |= {"previous_draft": state["draft"], "reviewer_fixes": review["fixes"]}
            model = systems.model("writer").with_structured_output(Draft)
            draft = await model.ainvoke(
                [SystemMessage(prompts.WRITER), HumanMessage(json.dumps(request, indent=1))]
            )
            assert isinstance(draft, Draft)
            fields: dict[str, Json] = {
                f.field: {"text": f.text.strip(), "sources": sorted(set(f.sources))}
                for f in draft.fields
                if f.text.strip()
            }
            span.set_attribute("fields", sorted(fields))
        return {"draft": fields, "drafts": drafts}

    async def reviewer(state: RoundState) -> RoundState:
        with observe("reviewer", "agent", dispute_id=state["dispute_id"]) as span:
            review = _checked_in_code(state["draft"], state.get("evidence", []))
            if review is None:
                model = systems.model("reviewer").with_structured_output(Review)
                request = {
                    "dispute": state["dispute"],
                    "evidence": state.get("evidence", []),
                    "draft": state["draft"],
                }
                answer = await model.ainvoke(
                    [SystemMessage(prompts.REVIEWER), HumanMessage(json.dumps(request, indent=1))]
                )
                assert isinstance(answer, Review)
                review = {"ok": answer.ok, "fixes": answer.fixes, "by": "model"}
            span.set_attribute("verdict", "ok" if review["ok"] else "fixes")
            span.set_attribute("checked_by", review["by"])
        return {"review": review}

    def after_review(state: RoundState) -> str:
        if state["review"]["ok"] or state["drafts"] >= MAX_DRAFTS:
            return "approval"
        return "writer"

    def approval(state: RoundState) -> RoundState:
        decision: Json = interrupt(
            {"draft": state["draft"], "review": state["review"], "evidence": state["evidence"]}
        )
        update: RoundState = {"decision": decision}
        if decision["action"] == "edit":
            update["draft"] = {**state["draft"], **decision["fields"]}
        return update

    def after_approval(state: RoundState) -> str:
        return END if state["decision"]["action"] == "drop" else "submit"

    async def submit(state: RoundState) -> RoundState:
        key = f"{state['dispute_id']}:{state['round']}"
        arguments = {
            "dispute_id": state["dispute_id"],
            "evidence": state["draft"],
            "idempotency_key": key,
        }
        with observe("submit", "chain", dispute_id=state["dispute_id"], idempotency_key=key):
            try:
                result = await call_tool(systems.processor, "submit_evidence", arguments)
            except ToolRefused as exc:
                return {"submission": {"refused": exc.code, "message": exc.message}}
        return {"submission": {"status": result["status"]}}

    graph = StateGraph(RoundState)
    graph.add_node("supervisor", supervisor)
    graph.add_node("evidence", evidence)  # type: ignore[arg-type]
    graph.add_node("writer", writer)
    graph.add_node("reviewer", reviewer)
    graph.add_node("approval", approval)
    graph.add_node("submit", submit)
    graph.add_edge(START, "supervisor")
    graph.add_conditional_edges("supervisor", fan_out, ["evidence"])
    graph.add_edge("evidence", "writer")
    graph.add_edge("writer", "reviewer")
    graph.add_conditional_edges("reviewer", after_review, ["writer", "approval"])
    graph.add_conditional_edges("approval", after_approval, ["submit", END])
    graph.add_edge("submit", END)
    return graph.compile(checkpointer=checkpointer)


def _dispute_brief(dispute: Json) -> str:
    keep = ("dispute_id", "reason_code", "reason", "amount", "charge_id", "order_id", "opened_on")
    return json.dumps({k: dispute[k] for k in keep if k in dispute})


def _tool_results(messages: list[BaseMessage]) -> tuple[set[str], set[str]]:
    """The source ids the agent's tools returned, and the tools that returned them."""
    seen: set[str] = set()
    called: set[str] = set()
    for message in messages:
        if isinstance(message, ToolMessage) and message.status != "error":
            try:
                result = json.loads(message.text)
            except ValueError:
                continue
            seen |= sources(result)
            if message.name:
                called.add(message.name)
    return seen, called


def _checked_in_code(draft: dict[str, Json], evidence: list[Json]) -> Json | None:
    """The review when the draft fails the checks that need no model: a field citing
    nothing, or a source no evidence item has. None when it passes them."""
    known = {item["source"] for item in evidence}
    fixes = [
        f"{name}: cite the evidence it rests on"
        for name, field in draft.items()
        if not field["sources"]
    ]
    fixes += [
        f"{name}: {source} is not a source in the evidence"
        for name, field in draft.items()
        for source in field["sources"]
        if source not in known
    ]
    if not draft:
        fixes.append("Fill at least one evidence field")
    return {"ok": False, "fixes": fixes, "by": "code"} if fixes else None
