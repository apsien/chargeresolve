"""The graph of one round of a dispute: from the dispute to evidence submitted, with a
person's approval in between.

1. supervisor: reads the dispute and chooses the evidence agents to run. The reason code's
   minimum set (config/rules/agents.yaml) always runs; the supervisor may add others.
2. evidence agents, in parallel (order, shipping, conversations, history): each a
   tool-calling agent with its own tools and a limit of 8 steps, reporting evidence items.
   An item counts only if its source id came back from a tool the agent called (checked in
   code).
   Every record the tools returned is kept too (`records`), cited or not.
3. assess: fight or accept. If an agent of the reason code's minimum set failed, the round
   is incomplete: no recommendation and no draft. Otherwise rules in code (rules.py) read
   the records; with no usable evidence they alone recommend accepting. When there is
   evidence, the assessor (a model) weighs it against what tells against the store.
4. network_rules (code, on fight): the networks' rules for the reason code and the
   evidence's kinds, retrieved for the writer (retrieval.py).
5. writer: fills the processor's evidence fields from the evidence, citing source ids.
6. reviewer: a citation to an unknown source, or a field without one, fails in code;
   otherwise the model checks each claim against the records it cites. The writer is sent
   back at most twice; after that the draft goes to approval with the reviewer's fixes.
7. approval: an interrupt with the recommendation, and the draft on fight. The answer is
   approve or edit (changed fields) a draft, accept, fight (when there is no draft: the
   graph goes on to write one, and comes back here), or drop.
8. submit (code): first refuses if another run of this round submitted or may have
   (`before_submit`, from the runs' records), and skips the call if the processor already
   has this round's submission; then submit_evidence with the idempotency key
   `<dispute_id>:round-<n>`, so a round is submitted once however often this node runs.
   accept (code) is made once the same way, through accept_dispute.

Each node is a Langfuse observation (agent or chain) whose span carries ids and counts
only, never tool results or model text; the gateway's generations nest under them.
"""

import json
import operator
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any, Literal, TypedDict

import yaml
from langchain.agents import create_agent
from langchain.agents.structured_output import ProviderStrategy
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.errors import GraphRecursionError
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Send, interrupt
from opentelemetry.trace import Span
from pydantic import BaseModel

from chargeresolve_adapters.mcp import ToolRefused
from chargeresolve_agents import prompts, rules
from chargeresolve_agents.labels import labels
from chargeresolve_agents.tools import ToolCaller, call_tool, langchain_tools, sources
from chargeresolve_telemetry import TRACER

Json = dict[str, Any]
AgentName = Literal["order", "shipping", "conversations", "history"]
FieldName = Literal[
    "product_description",
    "customer_communication",
    "customer_name",
    "customer_email_address",
    "billing_address",
    "shipping_carrier",
    "shipping_tracking_number",
    "shipping_date",
    "shipping_address",
    "refund_policy",
    "refund_policy_disclosure",
    "refund_refusal_explanation",
    "duplicate_charge_id",
    "duplicate_charge_explanation",
    "uncategorized_text",
]
MAX_STEPS = 8  # model calls per evidence agent
MAX_DRAFTS = 3  # the first, and at most two sent back by the reviewer
# Before submitting: (thread id, dispute id, idempotency key) -> a refusal, or None to go on.
BeforeSubmit = Callable[[str, str, str], Awaitable[Json | None]]
# The networks' rules: a query -> the top passages, {id, document, heading, text}.
RulesSearch = Callable[[str], Awaitable[list[Json]]]
# What each kind of evidence is called in the query for the networks' rules.
KIND_WORDS = {
    "tracking": "carrier tracking delivery",
    "pod": "proof of delivery signature",
    "refund": "refund credit",
    "return": "return received",
    "charge": "earlier charges card",
    "message": "customer messages",
    "product": "product description",
    "policy": "refund policy disclosure",
    "order": "order",
}


@dataclass(frozen=True)
class Systems:
    """What the graph works with: the store's, the processor's, the carrier's, and the
    support desk's tools, a chat model per gateway route, the evidence agents each reason
    code always runs, the requirements the rules check per reason code, the search over
    the networks' rules (none: the writer goes without them), and the processor's limit on
    a response's text, in characters, across its fields (none: no limit)."""

    store: ToolCaller
    processor: ToolCaller
    carrier: ToolCaller
    support: ToolCaller
    model: Callable[[str], BaseChatModel]
    minimum: Mapping[str, Sequence[str]] = field(default_factory=dict)
    requirements: Mapping[str, Sequence[str]] = field(default_factory=dict)
    rules_search: RulesSearch | None = None
    text_limit: int | None = None


def load_minimum(path: Path) -> dict[str, list[str]]:
    """Reason code -> the evidence agents always run (config/rules/agents.yaml)."""
    data: dict[str, list[str]] = yaml.safe_load(path.read_text())
    unknown = {name for names in data.values() for name in names} - set(AGENTS)
    if unknown:
        raise ValueError(f"{path}: unknown agents {sorted(unknown)}")
    return data


def idempotency_key(dispute_id: str, round_: int) -> str:
    return f"{dispute_id}:round-{round_}"


@dataclass(frozen=True)
class AgentSpec:
    prompt: str
    tools: tuple[tuple[str, str], ...]  # (server, tool)


AGENTS: dict[str, AgentSpec] = {
    "order": AgentSpec(
        prompts.ORDER,
        (("store", "get_order"), ("store", "get_product"), ("store", "get_policy")),
    ),
    "shipping": AgentSpec(
        prompts.SHIPPING,
        (
            ("store", "get_order"),
            ("carrier", "get_tracking"),
            ("carrier", "get_proof_of_delivery"),
        ),
    ),
    "conversations": AgentSpec(
        prompts.CONVERSATIONS,
        (
            ("support", "list_conversations"),
            ("support", "get_conversation"),
            ("store", "get_order"),
        ),
    ),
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


class Assessment(BaseModel):
    decision: Literal["fight", "accept"]
    reason: str
    sources: list[str]


class RoundState(TypedDict, total=False):
    dispute_id: str
    round: int
    trace: dict[str, str]  # the round's trace context, so a later resume continues it
    dispute: Json
    agents: list[str]
    evidence: Annotated[list[Json], operator.add]  # {agent, source, finding, tool}
    dropped: Annotated[list[Json], operator.add]  # items whose source no tool returned
    failed_agents: Annotated[list[str], operator.add]
    records: Annotated[dict[str, Json], rules.merge]  # source -> {tool, record}
    # {recommendation: fight | accept | None, by: rules | assessor | incomplete, reason,
    #  sources, flagged (sources no tool returned), rules (the rules' reading)}
    assessment: Json
    passages: list[Json]  # the networks' rules for the writer
    draft: dict[str, Json]  # field -> {text, sources}
    drafts: int
    review: Json  # {ok, fixes, by: code | model}
    decision: Json  # {action: approve | edit | drop | accept | fight, fields?}
    submission: Json  # the dispute as the processor returned it, or {refused, message}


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


def build(
    systems: Systems,
    checkpointer: BaseCheckpointSaver[Any] | None,
    before_submit: BeforeSubmit | None = None,
) -> CompiledStateGraph:  # type: ignore[type-arg]
    servers = {
        "store": systems.store,
        "processor": systems.processor,
        "carrier": systems.carrier,
        "support": systems.support,
    }

    async def supervisor(state: RoundState) -> RoundState:
        dispute_id = state["dispute_id"]
        with observe("supervisor", "agent", dispute_id=dispute_id) as span:
            dispute = await call_tool(systems.processor, "get_dispute", {"dispute_id": dispute_id})
            model = systems.model("supervisor").with_structured_output(Plan)
            plan = await model.ainvoke(
                [SystemMessage(prompts.SUPERVISOR), HumanMessage(_dispute_brief(dispute))]
            )
            assert isinstance(plan, Plan)
            always = set(systems.minimum.get(dispute["reason_code"], ()))
            chosen = always | set(plan.agents)
            agents: list[str] = [name for name in AGENTS if name in chosen] or list(AGENTS)
            span.set_attribute("reason_code", dispute["reason_code"])
            span.set_attribute("agents.minimum", sorted(always))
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
            records = _records(result["messages"])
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
            span.set_attribute("records.count", len(records))
        return {"evidence": kept, "dropped": dropped, "records": records}

    async def assess(state: RoundState) -> RoundState:
        dispute = state["dispute"]
        code = dispute["reason_code"]
        with observe("assess", "chain", dispute_id=state["dispute_id"]) as span:
            failed = sorted(
                set(state.get("failed_agents", [])) & set(systems.minimum.get(code, ()))
            )
            records = state.get("records", {})
            found = rules.check(dispute, records, systems.requirements.get(code, ()))
            assessment: Json = {"rules": found, "flagged": []}
            if failed:
                assessment |= {
                    "recommendation": None,
                    "by": "incomplete",
                    "reason": f"required agents failed: {', '.join(failed)}",
                    "sources": [],
                }
            elif not found["usable"]:
                assessment |= {
                    "recommendation": "accept",
                    "by": "rules",
                    "reason": "the records hold no usable evidence: no requirement of "
                    f"{code} is met, and the customer sent no messages",
                    "sources": [],
                }
            else:
                assessment |= await _assessor(systems, state, found)
            span.set_attribute("recommendation", str(assessment["recommendation"]))
            span.set_attribute("assessed_by", assessment["by"])
            span.set_attribute("rules.usable", found["usable"])
        return {"assessment": assessment}

    def after_assess(state: RoundState) -> str:
        return "network_rules" if state["assessment"]["recommendation"] == "fight" else "approval"

    async def network_rules(state: RoundState) -> RoundState:
        with observe("network_rules", "chain", dispute_id=state["dispute_id"]) as span:
            if systems.rules_search is None:
                span.set_attribute("outcome", "off")
                return {"passages": []}
            query = _rules_query(state["dispute"], state.get("evidence", []))
            try:
                passages = await systems.rules_search(query)
            except Exception as exc:  # the writer can go on without them
                span.set_attribute("outcome", type(exc).__name__)
                return {"passages": []}
            span.set_attribute("passages", [p["id"] for p in passages])
        return {"passages": passages}

    async def writer(state: RoundState) -> RoundState:
        drafts = state.get("drafts", 0) + 1
        with observe("writer", "agent", dispute_id=state["dispute_id"], draft=drafts) as span:
            request: Json = {"dispute": state["dispute"], "evidence": state.get("evidence", [])}
            if state.get("passages"):
                request["network_rules"] = [
                    {"heading": p["heading"], "text": p["text"]} for p in state["passages"]
                ]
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
            review = _checked_in_code(state["draft"], state.get("evidence", []), systems.text_limit)
            if review is None:
                model = systems.model("reviewer").with_structured_output(Review)
                cited = {s for f in state["draft"].values() for s in f["sources"]}
                records = state.get("records", {})
                request = {
                    "dispute": state["dispute"],
                    "evidence": state.get("evidence", []),
                    "draft": state["draft"],
                    "cited_records": {
                        s: records[s]["record"] for s in sorted(cited) if s in records
                    },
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
            {
                "assessment": state.get("assessment"),
                "draft": state.get("draft"),
                "review": state.get("review"),
                "evidence": state.get("evidence", []),
            }
        )
        update: RoundState = {"decision": decision}
        if decision["action"] == "edit":
            draft = {**state["draft"], **decision["fields"]}
            update["draft"] = {k: f for k, f in draft.items() if str(f.get("text", "")).strip()}
        return update

    def after_approval(state: RoundState) -> str:
        action = state["decision"]["action"]
        if action == "drop":
            return END
        if action == "accept":
            return "accept"
        if action == "fight":
            return "network_rules"
        return "submit"

    async def submit(state: RoundState, config: RunnableConfig) -> RoundState:
        dispute_id = state["dispute_id"]
        key = idempotency_key(dispute_id, state["round"])
        thread_id = config["configurable"]["thread_id"]
        cited = {s for f in state["draft"].values() for s in f["sources"]}
        arguments = {
            "dispute_id": dispute_id,
            "evidence": state["draft"],
            "idempotency_key": key,
            "sources": labels(cited, state.get("records", {})),
        }
        with observe("submit", "chain", dispute_id=dispute_id, idempotency_key=key) as span:
            if before_submit is not None:
                refusal = await before_submit(thread_id, dispute_id, key)
                if refusal is not None:
                    span.set_attribute("outcome", refusal["refused"])
                    return {"submission": refusal}
            try:
                dispute = await call_tool(
                    systems.processor, "get_dispute", {"dispute_id": dispute_id}
                )
                if (dispute.get("submission") or {}).get("idempotency_key") == key:
                    span.set_attribute("outcome", "already_at_processor")
                    return {"submission": dispute}
                result = await call_tool(systems.processor, "submit_evidence", arguments)
            except ToolRefused as exc:
                span.set_attribute("outcome", exc.code)
                return {"submission": {"refused": exc.code, "message": exc.message}}
            span.set_attribute("outcome", "submitted")
        return {"submission": result}

    async def accept(state: RoundState, config: RunnableConfig) -> RoundState:
        dispute_id = state["dispute_id"]
        key = idempotency_key(dispute_id, state["round"])
        thread_id = config["configurable"]["thread_id"]
        with observe("accept", "chain", dispute_id=dispute_id, idempotency_key=key) as span:
            if before_submit is not None:
                refusal = await before_submit(thread_id, dispute_id, key)
                if refusal is not None:
                    span.set_attribute("outcome", refusal["refused"])
                    return {"submission": refusal}
            try:
                dispute = await call_tool(
                    systems.processor, "get_dispute", {"dispute_id": dispute_id}
                )
                if dispute.get("closed_by") == "merchant":
                    span.set_attribute("outcome", "already_at_processor")
                    return {"submission": dispute}
                args = {"dispute_id": dispute_id}
                result = await call_tool(systems.processor, "accept_dispute", args)
            except ToolRefused as exc:
                span.set_attribute("outcome", exc.code)
                return {"submission": {"refused": exc.code, "message": exc.message}}
            span.set_attribute("outcome", "accepted")
        return {"submission": result}

    graph = StateGraph(RoundState)
    graph.add_node("supervisor", supervisor)
    graph.add_node("evidence", evidence)  # type: ignore[arg-type]
    graph.add_node("assess", assess)
    graph.add_node("network_rules", network_rules)
    graph.add_node("writer", writer)
    graph.add_node("reviewer", reviewer)
    graph.add_node("approval", approval)
    graph.add_node("submit", submit)
    graph.add_node("accept", accept)
    graph.add_edge(START, "supervisor")
    graph.add_conditional_edges("supervisor", fan_out, ["evidence"])
    graph.add_edge("evidence", "assess")
    graph.add_conditional_edges("assess", after_assess, ["network_rules", "approval"])
    graph.add_edge("network_rules", "writer")
    graph.add_edge("writer", "reviewer")
    graph.add_conditional_edges("reviewer", after_review, ["writer", "approval"])
    graph.add_conditional_edges(
        "approval", after_approval, ["submit", "accept", "network_rules", END]
    )
    graph.add_edge("submit", END)
    graph.add_edge("accept", END)
    return graph.compile(checkpointer=checkpointer)


async def _assessor(systems: Systems, state: RoundState, found: Json) -> Json:
    """The assessor's recommendation, with its sources checked in code: any no tool
    returned are dropped and flagged."""
    records = state.get("records", {})
    evidence = state.get("evidence", [])
    shown = {item["source"] for item in evidence} | set(found["messages"])
    shown |= {s for r in found["requirements"] for s in r["sources"]}
    shown |= {s for f in found["against"] for s in f["sources"]}
    request = {
        "dispute": state["dispute"],
        "rules": found,
        "evidence": evidence,
        "records": {s: records[s]["record"] for s in sorted(shown) if s in records},
    }
    model = systems.model("assessor").with_structured_output(Assessment)
    answer = await model.ainvoke(
        [SystemMessage(prompts.ASSESSOR), HumanMessage(json.dumps(request, indent=1))]
    )
    assert isinstance(answer, Assessment)
    return {
        "recommendation": answer.decision,
        "by": "assessor",
        "reason": answer.reason,
        "sources": sorted({s for s in answer.sources if s in records}),
        "flagged": sorted({s for s in answer.sources if s not in records}),
    }


def _rules_query(dispute: Json, evidence: list[Json]) -> str:
    kinds = sorted({item["source"].split(":", 1)[0] for item in evidence})
    words = [KIND_WORDS[k] for k in kinds if k in KIND_WORDS]
    code = dispute["reason_code"].replace("_", " ")
    return f"{code}: {dispute.get('reason', '')} Evidence: {', '.join(words) or 'none'}"


def _records(messages: list[BaseMessage]) -> dict[str, Json]:
    """Every record the agent's tools returned, by source id."""
    found: dict[str, Json] = {}
    for message in messages:
        if isinstance(message, ToolMessage) and message.status != "error" and message.name:
            try:
                result = json.loads(message.text)
            except ValueError:
                continue
            rules.collect(message.name, result, found)
    return found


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


def edit_warnings(fields: dict[str, Json], evidence: list[Json]) -> list[str]:
    """The writer's checks in code, on an analyst's edited fields: warnings, not refusals,
    since an analyst may know facts the agents didn't find. A field left empty is dropped."""
    known = {item["source"] for item in evidence}
    warnings = []
    for name, f in fields.items():
        if not str(f.get("text", "")).strip():
            warnings.append(f"{name}: empty, so it is left out")
            continue
        if not f.get("sources"):
            warnings.append(f"{name}: cites no source")
        warnings += [
            f"{name}: {source} is not a source in the evidence"
            for source in f.get("sources", [])
            if source not in known
        ]
    return warnings


def text_length(draft: Mapping[str, Json]) -> int:
    """The response's text, in characters, across its fields, as processors count it."""
    return sum(len(str(f.get("text", ""))) for f in draft.values())


def _checked_in_code(
    draft: dict[str, Json], evidence: list[Json], text_limit: int | None = None
) -> Json | None:
    """The review when the draft fails the checks that need no model: a field citing
    nothing, a source no evidence item has, or more text than the processor takes. None
    when it passes them."""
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
    if text_limit is not None and text_length(draft) > text_limit:
        fixes.append(
            f"The fields' text is {text_length(draft):,} characters; the processor takes at "
            f"most {text_limit:,} in all: shorten it"
        )
    return {"ok": False, "fixes": fixes, "by": "code"} if fixes else None
