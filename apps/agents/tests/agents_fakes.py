"""Test helpers for the graph: the store's, processor's, carrier's, and support desk's tools as
fakes (with the reviewed copies' names and descriptions), and a scripted chat model per route.
No model is called."""

import asyncio
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from langchain_core.callbacks import AsyncCallbackManagerForLLMRun, CallbackManagerForLLMRun
from langchain_core.language_models import BaseChatModel, LanguageModelInput
from langchain_core.messages import AIMessage, BaseMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import Runnable, RunnableLambda
from pydantic import BaseModel, ConfigDict

from chargeresolve_adapters.mcp import ToolRefused, load_pins
from chargeresolve_agents.chat_model import NAMES
from chargeresolve_agents.graph import Systems
from chargeresolve_agents.rules import load_requirements

Json = dict[str, Any]
PINS = Path(__file__).parents[3] / "config" / "mcp"
REQUIREMENTS = load_requirements(
    Path(__file__).parents[3] / "config" / "rules" / "requirements.yaml"
)
DISPUTE_ID, ORDER_ID, CHARGE_ID = "dp_0001", "LO-100123", "ch_LO-100123"
TRACKING = "tracking:LO-100123-F1:6"
TRACKING_NUMBER = "1ZABC"
MESSAGE = "message:cv_00042:1"


class FakeServer:
    """A server's pinned tools, answering from `answers` (tool -> arguments -> result)."""

    def __init__(self, server: str, answers: dict[str, Callable[[Json], Json]]):
        self._pins = load_pins(PINS / f"{server}.json")
        self.answers = answers
        self.calls: list[tuple[str, Json]] = []

    @property
    def pins(self) -> Mapping[str, Json]:
        return self._pins

    async def call(self, name: str, arguments: Json) -> Json:
        self.calls.append((name, arguments))
        return self.answers[name](arguments)

    def called(self, name: str) -> list[Json]:
        return [arguments for called, arguments in self.calls if called == name]


def store() -> FakeServer:
    return FakeServer(
        "store",
        {
            "get_order": lambda a: {
                "order_id": a["order_id"],
                "customer_id": "cu_0042",
                "status": "delivered",
                "shipments": [{"shipment_id": f"{a['order_id']}-F1", "tracking_number": "1ZABC"}],
                "refunds": [],
                "returns": [],
            },
            "get_product": lambda a: {"sku": a["sku"], "description": "A tent."},
            "get_policy": lambda a: {"policy_id": a["name"], "text": "Returns within 30 days."},
            "get_shipment_tracking": lambda a: {
                "order_id": a["order_id"],
                "shipments": [
                    {
                        "shipment_id": f"{a['order_id']}-F1",
                        "tracking_number": "1ZABC",
                        "recent_events": [
                            {"event_id": f"{a['order_id']}-F1:6", "status": "delivered"}
                        ],
                    }
                ],
            },
            "list_recent_orders": lambda a: {"orders": [{"order_id": "LO-100001"}]},
        },
    )


def carrier() -> FakeServer:
    return FakeServer(
        "carrier",
        {
            "get_tracking": lambda a: {
                "tracking_number": a["tracking_number"],
                "shipment_id": f"{ORDER_ID}-F1",
                "events": [{"event_id": f"{ORDER_ID}-F1:6", "status": "delivered"}],
            },
            "get_proof_of_delivery": lambda a: {
                "pod_id": f"{ORDER_ID}-F1",
                "tracking_number": a["tracking_number"],
                "signed_by": "J. Rivera",
            },
        },
    )


def support() -> FakeServer:
    return FakeServer(
        "support",
        {
            "list_conversations": lambda a: {
                "order_id": a["order_id"],
                "conversations": [{"conversation_id": "cv_00042", "subject": "Order arrived"}],
            },
            "get_conversation": lambda a: {
                "conversation_id": a["conversation_id"],
                "order_id": ORDER_ID,
                "messages": [
                    {"message_id": "cv_00042:1", "sender": "customer", "text": "It arrived."}
                ],
            },
        },
    )


@dataclass
class Processor:
    """The processor's dispute: open until evidence is submitted, once per idempotency key
    (a repeated key gets the first answer, as the processor does). `lose_answer` makes the
    next submission reach the processor but its answer fail, like a timeout."""

    status: str = "needs_response"
    closed_by: str | None = None
    amount: str = "84.00 USD"
    reason_code: str = "product_not_received"
    due: datetime = field(default_factory=lambda: datetime.now(UTC) + timedelta(days=10))
    submissions: dict[str, Json] = field(default_factory=dict)
    lose_answer: bool = False
    unreachable: bool = False  # the next submission never reaches the processor
    round: int = 1  # 2 once reopened after a lost first round
    server: FakeServer = field(init=False)

    def __post_init__(self) -> None:
        self.server = FakeServer(
            "processor",
            {
                "get_dispute": self._dispute,
                "get_charge": lambda a: {
                    "charge_id": a["charge_id"],
                    "order_id": ORDER_ID,
                    "address_check": "pass",
                    "other_charges_same_card": [{"charge_id": "ch_LO-100001"}],
                },
                "submit_evidence": self._submit,
                "accept_dispute": self._accept,
            },
        )

    def _dispute(self, arguments: Json) -> Json:
        if arguments["dispute_id"] != DISPUTE_ID:
            raise ToolRefused("not_found", f"No dispute {arguments['dispute_id']}")
        return {
            "dispute_id": DISPUTE_ID,
            "status": self.status,
            "reason_code": self.reason_code,
            "reason": "The customer says they didn't receive the order.",
            "amount": self.amount,
            "charge_id": CHARGE_ID,
            "order_id": ORDER_ID,
            "opened_on": "2026-11-10",
            "evidence_due_by": self.due.isoformat(),
            "closed_by": self.closed_by,
            "submission": (
                {"idempotency_key": self._key(), "submitted_at": "2026-11-20"}
                if self._key() in self.submissions
                else None
            ),
            "round": self.round,
        }

    def _key(self) -> str:
        return f"{DISPUTE_ID}:round-{self.round}"

    def reopen(self) -> None:
        """The issuer's loss on round 1, reopened for a second round due in 7 days."""
        self.status, self.closed_by, self.round = "needs_response", None, 2
        self.due = datetime.now(UTC) + timedelta(days=7)

    def _accept(self, arguments: Json) -> Json:
        if self.closed_by != "merchant":
            if self.status != "needs_response":
                raise ToolRefused("not_open", f"The dispute is {self.status}.")
            self.status, self.closed_by = "lost", "merchant"
        if self.lose_answer:
            self.lose_answer = False
            raise TimeoutError("the processor's answer was lost")
        return self._dispute({"dispute_id": DISPUTE_ID})

    def _submit(self, arguments: Json) -> Json:
        if self.unreachable:
            self.unreachable = False
            raise TimeoutError("the submission never reached the processor")
        key = arguments["idempotency_key"]
        if key not in self.submissions:
            if self.status != "needs_response":
                raise ToolRefused("not_open", f"The dispute is {self.status}.")
            self.submissions[key] = arguments["evidence"]
            self.status, self.closed_by = "won", "issuer"
        if self.lose_answer:
            self.lose_answer = False
            raise TimeoutError("the processor's answer was lost")
        return self._dispute({"dispute_id": DISPUTE_ID})


@dataclass
class Script:
    """What each route's model answers. Evidence agents call their tools first (all three
    at once, or the barrier times out), then report their findings."""

    agents: list[str] = field(
        default_factory=lambda: ["order", "shipping", "conversations", "history"]
    )
    draft: list[Json] = field(
        default_factory=lambda: [
            {
                "field": "shipping_tracking_number",
                "text": "1ZABC, delivered.",
                "sources": [TRACKING],
            },
            {"field": "product_description", "text": "A tent.", "sources": [f"order:{ORDER_ID}"]},
        ]
    )
    reviews: list[Json] = field(default_factory=lambda: [{"ok": True, "fixes": []}])
    assessment: Json = field(
        default_factory=lambda: {
            "decision": "fight",
            "reason": "Delivered to the order's address.",
            "sources": [TRACKING],
        }
    )
    passages: list[Json] | None = None  # the networks' rules found; None: no search
    queries: list[str] = field(default_factory=list)  # the searches made
    search_fails: bool = False
    looping: set[str] = field(default_factory=set)  # agents that call tools until their limit
    inputs: dict[str, list[str]] = field(
        default_factory=dict
    )  # route -> the last message, each call
    parallel: int = 4  # evidence agents expected to run at once
    minimum: dict[str, list[str]] = field(default_factory=dict)  # always run, by reason code
    calls: dict[str, int] = field(default_factory=dict)
    known: dict[str, list[list[str]]] = field(default_factory=dict)  # route -> names, each call
    _barrier: asyncio.Barrier | None = None

    def systems(self, store_: FakeServer, processor: FakeServer) -> Systems:
        return Systems(
            store=store_,
            processor=processor,
            carrier=carrier(),
            support=support(),
            model=self.model,
            minimum=self.minimum,
            requirements=REQUIREMENTS,
            rules_search=self._search if self.passages is not None else None,
        )

    async def _search(self, query: str) -> list[Json]:
        self.queries.append(query)
        if self.search_fails:
            raise RuntimeError("the database is down")
        return list(self.passages or [])

    def model(self, route: str) -> "ScriptedModel":
        return ScriptedModel(script=self, route=route)

    async def answer(self, route: str, messages: list[BaseMessage]) -> AIMessage | Json:
        self.calls[route] = self.calls.get(route, 0) + 1
        self.inputs.setdefault(route, []).append(messages[-1].text)
        self.known.setdefault(route, []).append(sorted(NAMES.get() or ()))
        if route == "supervisor":
            return {"agents": self.agents}
        if route == "writer":
            return {"fields": self.draft}
        if route == "reviewer":
            return self.reviews.pop(0) if len(self.reviews) > 1 else self.reviews[0]
        if route == "assessor":
            return self.assessment
        return await self._evidence(messages)

    async def _evidence(self, messages: list[BaseMessage]) -> AIMessage:
        system = next(m.text for m in messages if isinstance(m, SystemMessage))
        agent = next(name for name, marker in MARKERS.items() if marker in system)
        if not any(isinstance(m, ToolMessage) for m in messages):
            if self._barrier is None:
                self._barrier = asyncio.Barrier(self.parallel)
            await asyncio.wait_for(self._barrier.wait(), timeout=2)
            return AIMessage("", tool_calls=TOOL_CALLS[agent])
        if agent in self.looping:
            return AIMessage("", tool_calls=TOOL_CALLS[agent])
        return AIMessage(json.dumps({"items": FINDINGS[agent]}))


MARKERS = {
    "order": "You look at the order:",
    "shipping": "You look at the order's shipping",
    "conversations": "You look at what the customer and the store's support staff",
    "history": "You look at the customer's history",
}
TOOL_CALLS = {
    "order": [{"name": "get_order", "args": {"order_id": ORDER_ID}, "id": "o1"}],
    "shipping": [
        {"name": "get_tracking", "args": {"tracking_number": TRACKING_NUMBER}, "id": "s1"},
        {"name": "get_proof_of_delivery", "args": {"tracking_number": TRACKING_NUMBER}, "id": "s2"},
    ],
    "conversations": [
        {"name": "get_conversation", "args": {"conversation_id": "cv_00042"}, "id": "c1"}
    ],
    "history": [{"name": "get_charge", "args": {"charge_id": CHARGE_ID}, "id": "h1"}],
}
FINDINGS = {
    "order": [{"source": f"order:{ORDER_ID}", "finding": "Order delivered.", "tool": "get_order"}],
    "shipping": [
        {"source": TRACKING, "finding": "Delivered to Denver.", "tool": "get_tracking"},
        {
            "source": f"pod:{ORDER_ID}-F1",
            "finding": "Signed for by J. Rivera.",
            "tool": "get_proof_of_delivery",
        },
    ],
    "conversations": [
        {"source": MESSAGE, "finding": "The customer said it arrived.", "tool": "get_conversation"}
    ],
    "history": [
        {"source": "charge:ch_LO-100001", "finding": "Earlier charge.", "tool": "get_charge"},
        # No tool returned this one: it doesn't count.
        {"source": "refund:LO-999-R1", "finding": "A refund.", "tool": "get_charge"},
    ],
}


class ScriptedModel(BaseChatModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    script: Script
    route: str

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def bind_tools(self, tools: Any, **kwargs: Any) -> "ScriptedModel":  # type: ignore[override]
        return self

    def with_structured_output(  # type: ignore[override]
        self, schema: type[BaseModel], **kwargs: Any
    ) -> Runnable[LanguageModelInput, BaseModel]:
        async def answer(value: LanguageModelInput) -> BaseModel:
            messages = self._convert_input(value).to_messages()
            return schema.model_validate(await self.script.answer(self.route, messages))

        return RunnableLambda(answer)

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        raise NotImplementedError

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        answer = await self.script.answer(self.route, messages)
        assert isinstance(answer, AIMessage)
        return ChatResult(generations=[ChatGeneration(message=answer)])
