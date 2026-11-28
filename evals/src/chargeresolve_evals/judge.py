"""The judge (DESIGN.md section 9.2): a model, on the gateway's route `judge`, reads a draft
that reached approval beside the records its fields cite, and says of each claim whether
those records support it. Its answer is checked in code: a claim must name a field of the
draft and a source that field cites; any other is set aside as invalid.

The records are the round's, as its agents saw them (customers' names masked in what the
gateway sends to Langfuse, as for the agents' calls)."""

import json
from typing import Any, Literal

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel

from chargeresolve_agents.chat_model import NAMES
from chargeresolve_agents.tools import names

Json = dict[str, Any]
Verdict = Literal["supported", "partly", "unsupported"]
# The dispute as the writer gets it, so a claim about the dispute itself (its opening date,
# its amount) can be judged.
DISPUTE_KEYS = (
    "dispute_id",
    "reason_code",
    "reason",
    "amount",
    "charge_id",
    "order_id",
    "opened_on",
)

JUDGE = """\
You check a chargeback response before it goes to the card issuer. You get the dispute, \
the response's fields (each with the sources it cites), the evidence findings about those \
sources, and the records themselves. A claim about the dispute itself (when it was opened, \
its amount, its reason) is judged against the dispute you're given; name the source the \
field cites nearest to it.

Split each field's text into its factual claims: dates, amounts, events, what a person \
said or did, what a record shows. For each claim, name the field, quote the claim briefly, \
name one source the field cites that bears on it, and judge it against that source's \
record:
- supported: the record shows it;
- partly: the record shows part of it and is silent on the rest, or bears a weaker \
wording than the claim's;
- unsupported: the cited records don't show it, or contradict it: a date, amount, place, \
or event other than the record's is unsupported, however close.
Say why in one sentence. Judge only against the records given, never what is likely. A \
field quoting what a customer wrote is supported when the record holds those words, \
whether or not they are true. Leave out text that claims nothing (greetings, the \
merchant's name)."""


class Claim(BaseModel):
    field: str
    claim: str
    source: str
    verdict: Verdict
    why: str


class Verdicts(BaseModel):
    claims: list[Claim]


def request(state: Json) -> Json:
    """What the judge reads: the dispute, the draft, and the cited evidence and records."""
    draft: Json = state["draft"]
    cited = {source for field in draft.values() for source in field["sources"]}
    records = state.get("records", {})
    dispute = state.get("dispute", {})
    return {
        "dispute": {k: dispute[k] for k in DISPUTE_KEYS if k in dispute},
        "draft": draft,
        "evidence": [item for item in state.get("evidence", []) if item["source"] in cited],
        "records": {s: records[s]["record"] for s in sorted(cited) if s in records},
    }


def checked(verdicts: Verdicts, draft: Json) -> tuple[list[Json], int]:
    """The claims that name a field of the draft and a source it cites; and how many didn't."""
    valid = [
        claim.model_dump()
        for claim in verdicts.claims
        if claim.field in draft and claim.source in draft[claim.field]["sources"]
    ]
    return valid, len(verdicts.claims) - len(valid)


async def judge(model: Any, state: Json) -> tuple[list[Json], int]:
    """The judge's claims on the round's draft, checked; and how many were invalid.
    `model` is the gateway's chat model on the route `judge`."""
    asked = request(state)
    token = NAMES.set(names(state.get("records", {})))
    try:
        answer = await model.with_structured_output(Verdicts).ainvoke(
            [SystemMessage(JUDGE), HumanMessage(json.dumps(asked, indent=1, default=str))]
        )
    finally:
        NAMES.reset(token)
    assert isinstance(answer, Verdicts)
    return checked(answer, state["draft"])
