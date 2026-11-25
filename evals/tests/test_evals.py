"""The evals' cases and checks, without models: the cases resolve to seeded disputes, and
the checks count facts, citations, and money in code."""

import random
from datetime import UTC, datetime

from chargeresolve_evals.checks import (
    Result,
    facts_found,
    load_cases,
    resolve,
    summary,
    unknown_citations,
)
from chargeresolve_evals.report import render, results_json
from chargeresolve_evals.template import template_evidence
from chargeresolve_processor.seed import plant
from chargeresolve_store.generator import generate

TRACKING = "tracking:LO-100123-F1:6"


def test_the_cases_are_seeded_disputes_five_per_reason_some_unwinnable() -> None:
    now = datetime.now(UTC)
    data = generate("outdoor", seed=42, now=now, customers=500, orders=2000)
    seeded = plant(data, random.Random(42), now)

    resolved = [resolve(case, seeded.disputes, seeded.planted) for case in load_cases()]

    assert len({s.dispute_id for s in resolved}) == len(resolved) == 10
    reasons = [s.reason_code for s in resolved]
    assert reasons.count("product_not_received") == reasons.count("credit_not_processed") == 5
    assert sum(not s.winnable for s in resolved) == 3
    assert all(any(f["decisive"] for f in s.facts) for s in resolved)


def test_a_fact_is_found_when_evidence_cites_its_exact_source() -> None:
    facts = [
        {"source": TRACKING, "what": "delivered", "decisive": True},
        {"source": "order:LO-100001", "what": "earlier order", "decisive": False},
    ]
    evidence = [
        {"agent": "shipping", "source": TRACKING},
        {"agent": "order", "source": TRACKING},
        {"agent": "shipping", "source": "tracking:LO-100123-F1:5"},  # another event
    ]

    found = facts_found(facts, evidence)

    assert [f["found_by"] for f in found] == [["order", "shipping"], []]


def test_citations_must_be_gathered_evidence() -> None:
    evidence = [{"agent": "shipping", "source": TRACKING}]
    submitted = {
        "shipping_tracking_number": {"text": "1ZABC", "sources": [TRACKING]},
        "uncategorized_text": {"text": "Refunded.", "sources": ["refund:LO-1-R1"]},
    }

    assert unknown_citations(submitted, evidence) == ["refund:LO-1-R1"]


def _result(case: str, outcome: str | None, winnable: bool, found: bool) -> Result:
    fact = {
        "source": TRACKING,
        "what": "x",
        "decisive": True,
        "found_by": ["shipping"] if found else [],
    }
    return Result(case, f"dp_{case}", "product_not_received", 10_000, winnable, [fact], [], outcome)


def test_the_summary_counts_wins_money_and_facts() -> None:
    results = [
        _result("1", "won", True, True),
        _result("2", "lost", True, False),
        _result("3", None, False, False),
    ]

    s = summary(results)

    assert (s["won"], s["win_rate"], s["recovered_cents"]) == (1, 1 / 3, 10_000)
    assert (s["decisive_found"], s["decisive_facts"], s["failed_runs"]) == (1, 3, 1)
    assert s["citations_valid"] == 2


def test_the_report_sets_the_agents_beside_the_template() -> None:
    run = {"started": "2026-11-25T12:00:00+00:00", "git": "abc", "noise": 0.1, "cost_usd": "0.4"}
    agents = [_result("1", "won", True, True)]
    templated = [_result("1", "lost", True, False)]

    report = render(results_json(run, agents, templated), None)

    assert "| Win rate | 100% (1/1) | 0% (0/1) |" in report
    assert "| 1 | dp_1 | yes | tracking:LO-100123-F1:6 (shipping) | ok | won | lost |" in report


def test_the_template_cites_only_the_order() -> None:
    order = {
        "order_id": "LO-1",
        "placed_at": "2026-10-01",
        "total": "$84.00",
        "status": "delivered",
        "items": [{"quantity": 1, "name": "Tent"}],
        "shipments": [{"carrier": "UPS", "shipped_at": "2026-10-02"}],
    }

    evidence = template_evidence(order)

    assert set(evidence) == {
        "product_description",
        "uncategorized_text",
        "shipping_carrier",
        "shipping_date",
    }
    assert {s for f in evidence.values() for s in f["sources"]} == {"order:LO-1"}
