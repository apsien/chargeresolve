"""The checks, all in code: which planted facts the evidence found, what the graph's own
checks caught (evidence dropped, drafts sent back, fixes left open), and the issuer's
decision, both by its rules and after its noise."""

from dataclasses import dataclass, field
from datetime import datetime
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
    created_at: datetime | None = None  # when the dispute was opened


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
        created_at=dispute.get("created_at"),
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
    # Each agent's part, from the round's state (the agents only).
    agents_run: list[str] = field(default_factory=list)  # the evidence agents the supervisor chose
    failed_agents: list[str] = field(default_factory=list)
    kept_by: dict[str, int] = field(default_factory=dict)  # evidence items kept, by agent
    dropped_by: dict[str, int] = field(default_factory=dict)  # and dropped
    assessed_by: str | None = None  # rules, assessor, or incomplete
    recommendation: str | None = None  # fight, accept, or None (incomplete)
    flagged: int = 0  # the assessor's sources that no tool returned
    reviews: list[Json] = field(default_factory=list)  # each draft's: {ok, by: code | model}
    # The round's model calls, from the gateway's metering.
    cost_usd: float = 0.0
    cost_by_route: dict[str, float] = field(default_factory=dict)
    seconds_by_route: dict[str, float] = field(default_factory=dict)
    # The judge's claims on the draft that reached approval (judge.py), when judged.
    claims: list[Json] = field(default_factory=list)  # {field, claim, source, verdict, why}
    judge_invalid: int = 0  # claims set aside: no field of the draft, or an uncited source
    judge_error: str | None = None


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


EVIDENCE_AGENTS = ("order", "shipping", "conversations", "history")
VERDICTS = ("supported", "partly", "unsupported")  # the judge's (judge.py)
ESTIMATE = (0.02, 0.06)  # the proposal's estimate of the model cost per dispute, in USD


def agent_summary(results: list[Result]) -> Json:
    """Each agent's measures. The evidence agents: how often each ran and failed, its items
    kept and dropped, and the planted facts it found. The assessor: its recommendations
    that were right (fight a winnable dispute, accept an unwinnable one), leaving out
    disputes the rules decided alone. The writer and the reviewer: each draft's review, by
    the code's checks or by the reviewer model."""
    evidence = {}
    for name in EVIDENCE_AGENTS:
        found = [f for r in results for f in r.facts if name in f.get("found_by", [])]
        evidence[name] = {
            "ran": sum(1 for r in results if name in r.agents_run),
            "failed": sum(1 for r in results if name in r.failed_agents),
            "kept": sum(r.kept_by.get(name, 0) for r in results),
            "dropped": sum(r.dropped_by.get(name, 0) for r in results),
            "facts_found": len(found),
            "decisive_found": sum(1 for f in found if f["decisive"]),
        }
    assessed = [r for r in results if r.assessed_by == "assessor"]
    reviews = [review for r in results for review in r.reviews]
    by_model = [review for review in reviews if review.get("by") == "model"]
    return {
        "evidence": evidence,
        "assessor": {
            "assessed": len(assessed),
            "right": sum(
                1 for r in assessed if r.recommendation == ("fight" if r.winnable else "accept")
            ),
            "winnable_accepted": sum(
                1 for r in assessed if r.winnable and r.recommendation == "accept"
            ),
            "unwinnable_fought": sum(
                1 for r in assessed if not r.winnable and r.recommendation == "fight"
            ),
            "flagged": sum(r.flagged for r in results),
        },
        "writer": {
            "drafts": len(reviews),
            "failed_code_checks": sum(
                1 for review in reviews if review.get("by") == "code" and not review["ok"]
            ),
        },
        "reviewer": {
            "reviewed": len(by_model),
            "sent_back": sum(1 for review in by_model if not review["ok"]),
            "fixes_open": sum(1 for r in results if r.fixes_open),
        },
    }


def cost_summary(results: list[Result]) -> Json:
    """The model cost per dispute (every call of its round), and each route's share."""
    costs = sorted(r.cost_usd for r in results if r.cost_usd)
    routes = sorted({route for r in results for route in r.cost_by_route})
    n = len(costs)
    return {
        "disputes": n,
        "mean": sum(costs) / n if n else 0.0,
        "median": (costs[(n - 1) // 2] + costs[n // 2]) / 2 if n else 0.0,
        "highest": costs[-1] if n else 0.0,
        "estimate": list(ESTIMATE),
        "routes": {
            route: {
                "cost": sum(r.cost_by_route.get(route, 0.0) for r in results),
                "seconds": sum(r.seconds_by_route.get(route, 0.0) for r in results),
            }
            for route in routes
        },
    }


def judge_summary(results: list[Result]) -> Json:
    """The judge's verdicts on the drafts that reached approval: claims by verdict, drafts
    with an unsupported claim, and the reviewer's misses (drafts its model passed that hold
    one)."""
    judged = [r for r in results if r.claims]
    claims = [c for r in judged for c in r.claims]
    unsupported = [r for r in judged if any(c["verdict"] == "unsupported" for c in r.claims)]
    return {
        "drafts": len(judged),
        "claims": len(claims),
        **{v: sum(1 for c in claims if c["verdict"] == v) for v in VERDICTS},
        "invalid": sum(r.judge_invalid for r in results),
        "errors": sum(1 for r in results if r.judge_error),
        "drafts_unsupported": len(unsupported),
        "reviewer_missed": sum(
            1
            for r in unsupported
            if r.reviews and r.reviews[-1]["ok"] and r.reviews[-1].get("by") == "model"
        ),
    }
