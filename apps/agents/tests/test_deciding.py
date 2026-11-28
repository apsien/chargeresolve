"""The choices a run offers, as resume_round allows them, and an edit's fields checked against
the processor's evidence: shared by the command line and the console's API."""

from datetime import UTC, datetime, timedelta

import pytest
from agents_fakes import Processor, Script, store
from langgraph.checkpoint.memory import InMemorySaver
from sqlalchemy.ext.asyncio import create_async_engine

from chargeresolve_agents.deciding import check_fields, offered
from chargeresolve_agents.rounds import RoundRefused, Rounds
from chargeresolve_agents.wiring import Wired

NOW = datetime(2026, 11, 28, 12, tzinfo=UTC)
DUE = {"evidence_due_by": (NOW + timedelta(days=3)).isoformat()}
DRAFT = {"shipping_date": {"text": "x", "sources": []}}


@pytest.mark.parametrize(
    ("status", "state", "now", "choices"),
    [
        (
            "awaiting_approval",
            {"dispute": DUE, "draft": DRAFT},
            NOW,
            ["approve", "edit", "accept", "drop"],
        ),
        ("awaiting_approval", {"dispute": DUE}, NOW, ["accept", "fight", "drop"]),
        ("awaiting_approval", {"dispute": DUE, "draft": DRAFT}, NOW + timedelta(days=4), ["drop"]),
        ("submitted", {"dispute": DUE, "draft": DRAFT}, NOW, []),
    ],
    ids=["draft", "no-draft", "past-deadline", "not-awaiting"],
)
def test_the_choices_offered_are_those_resume_round_allows(
    status: str, state: dict[str, object], now: datetime, choices: list[str]
) -> None:
    assert offered(status, state, now) == choices


def _wired() -> Wired:
    processor = Processor()
    systems = Script().systems(store(), processor.server)
    engine = create_async_engine("postgresql+psycopg://unused@localhost/unused")
    rounds = Rounds(engine, systems, InMemorySaver(), "m", version="abc1234")
    return Wired(rounds=rounds, systems=systems, engine=engine, processor="processor")


def test_an_edit_names_only_the_processors_evidence_fields_as_text_and_sources() -> None:
    w = _wired()
    check_fields(w, {"shipping_date": {"text": "3 November", "sources": []}})

    with pytest.raises(RoundRefused) as unknown:
        check_fields(w, {"not_a_field": {"text": "x"}})
    with pytest.raises(RoundRefused) as bad:
        check_fields(w, {"shipping_date": "3 November"})

    assert (unknown.value.code, bad.value.code) == ("unknown_field", "bad_field")
