"""The checks, all in code: which planted facts the evidence found, what the graph's own
checks caught (evidence dropped, drafts sent back, fixes left open), and the issuer's
decision, both by its rules and after its noise."""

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
    outcome: str | None = None  # the issuer's final decision, won or lost; None if it failed
    outcome_by_rules: str | None = None  # the issuer's decision before its noise
    error: str | None = None
    dropped: int = 0  # evidence items dropped: no tool returned their source
    sent_back: int = 0  # drafts the reviewer sent back to the writer
    fixes_open: bool = False  # the draft reached approval with the reviewer's fixes left
    seconds: float = 0.0  # the round's time, start to submission
    # What the round recommended, and the runner followed: fought, accepted, or incomplete
    # (dropped); None for the template, which fights everything.
    decision: str | None = None
    by_rules_alone: bool = False  # accepted by the rules, without the assessor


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


def summary(results: list[Result]) -> Json:
    """Win rates are by the issuer's rules, so a change in the agents isn't hidden by its
    noise; money recovered is shown both ways, the final decision being what the merchant
    gets."""
    decided = [r for r in results if r.outcome is not None]
    incomplete = [r for r in results if r.decision == "incomplete"]
    fought = [r for r in decided if r.decision in ("fought", None)]
    accepted = [r for r in results if r.decision == "accepted"]
    won = [r for r in decided if r.outcome == "won"]
    by_rules = [r for r in decided if r.outcome_by_rules == "won"]
    facts = [f for r in results for f in r.facts]
    decisive = [f for f in facts if f["decisive"]]
    timed = [r.seconds for r in decided if r.seconds]
    return {
        "cases": len(results),
        "failed_runs": len(results) - len(decided) - len(incomplete),
        "incomplete": len(incomplete),
        "fought": len(fought),
        "fought_won_by_rules": sum(1 for r in fought if r.outcome_by_rules == "won"),
        "accepted": len(accepted),
        # Correct decisions: winnable disputes fought, and unwinnable ones accepted.
        "winnable_fought": sum(1 for r in fought if r.winnable),
        "unwinnable_accepted": sum(1 for r in accepted if not r.winnable),
        "unwinnable": sum(1 for r in results if not r.winnable),
        "winnable_accepted_by_rules": sum(1 for r in accepted if r.winnable and r.by_rules_alone),
        "won_by_rules": len(by_rules),
        "win_rate": len(by_rules) / len(results) if results else 0.0,
        "winnable_won": sum(1 for r in by_rules if r.winnable),
        "winnable": sum(1 for r in results if r.winnable),
        "won": len(won),
        "recovered_cents": sum(r.amount_cents for r in won),
        "recovered_by_rules_cents": sum(r.amount_cents for r in by_rules),
        "disputed_cents": sum(r.amount_cents for r in results),
        "decisive_found": sum(1 for f in decisive if f.get("found_by")),
        "decisive_facts": len(decisive),
        "facts_found": sum(1 for f in facts if f.get("found_by")),
        "facts": len(facts),
        "dropped": sum(r.dropped for r in results),
        "sent_back": sum(r.sent_back for r in results),
        "fixes_open": sum(1 for r in results if r.fixes_open),
        "seconds_per_round": sum(timed) / len(timed) if timed else 0.0,
    }
