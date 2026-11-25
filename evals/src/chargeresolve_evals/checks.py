"""The checks, all in code: which planted facts the evidence found, whether every citation
in the submission rests on gathered evidence, and the issuer's decision."""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

Json = dict[str, Any]
CASES = Path(__file__).parents[2] / "datasets" / "disputes.yaml"


@dataclass(frozen=True)
class Case:
    id: str
    scenario: str
    nth: int


def load_cases(path: Path = CASES) -> list[Case]:
    return [Case(**case) for case in yaml.safe_load(path.read_text())["cases"]]


@dataclass(frozen=True)
class Seeded:
    """A case's dispute and what the seed planted for it."""

    dispute_id: str
    order_id: str
    reason_code: str
    amount_cents: int
    winnable: bool
    facts: list[Json]  # {source, what, decisive}


def resolve(case: Case, disputes: list[Json], planted: list[Json]) -> Seeded:
    """The case's dispute: the nth planted for its scenario, in dispute order."""
    by_id = {d["id"]: d for d in disputes}
    matching = sorted(
        (p for p in planted if p["scenario"] == case.scenario), key=lambda p: p["dispute_id"]
    )
    if len(matching) < case.nth:
        raise ValueError(f"{case.id}: the seed has {len(matching)} {case.scenario} disputes")
    chosen = matching[case.nth - 1]
    dispute = by_id[chosen["dispute_id"]]
    return Seeded(
        dispute_id=dispute["id"],
        order_id=dispute["order_id"],
        reason_code=dispute["reason_code"],
        amount_cents=dispute["amount_cents"],
        winnable=chosen["rule"]["winnable"],
        facts=chosen["facts"],
    )


@dataclass
class Result:
    """One case for one responder (the agents, or the template)."""

    case_id: str
    dispute_id: str
    reason_code: str
    amount_cents: int
    winnable: bool
    facts: list[Json] = field(default_factory=list)  # {source, what, decisive, found_by}
    unknown_citations: list[str] = field(default_factory=list)
    outcome: str | None = None  # won or lost; None when the run failed
    error: str | None = None

    @property
    def citations_valid(self) -> bool:
        return self.outcome is not None and not self.unknown_citations


def facts_found(facts: list[Json], evidence: list[Json]) -> list[Json]:
    """Each planted fact with the agents whose evidence cites its source. For tracking, the
    source is the deciding event itself, so citing another event of the shipment doesn't
    count."""
    return [
        {
            **fact,
            "found_by": sorted(
                {item["agent"] for item in evidence if item["source"] == fact["source"]}
            ),
        }
        for fact in facts
    ]


def unknown_citations(submitted: dict[str, Json], evidence: list[Json]) -> list[str]:
    """The submission's citations that no gathered evidence item has."""
    known = {item["source"] for item in evidence}
    return sorted({s for f in submitted.values() for s in f.get("sources", [])} - known)


def summary(results: list[Result]) -> Json:
    decided = [r for r in results if r.outcome is not None]
    won = [r for r in decided if r.outcome == "won"]
    facts = [f for r in results for f in r.facts]
    decisive = [f for f in facts if f["decisive"]]
    return {
        "cases": len(results),
        "failed_runs": len(results) - len(decided),
        "won": len(won),
        "win_rate": len(won) / len(results) if results else 0.0,
        "winnable_won": sum(1 for r in won if r.winnable),
        "winnable": sum(1 for r in results if r.winnable),
        "recovered_cents": sum(r.amount_cents for r in won),
        "disputed_cents": sum(r.amount_cents for r in results),
        "decisive_found": sum(1 for f in decisive if f.get("found_by")),
        "decisive_facts": len(decisive),
        "facts_found": sum(1 for f in facts if f.get("found_by")),
        "facts": len(facts),
        "citations_valid": sum(1 for r in results if r.citations_valid),
    }
