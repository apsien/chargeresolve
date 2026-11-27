"""The evals' cases and checks, without models: the cases resolve to seeded disputes, and
the checks count facts, the graph's own checks, and money in code, with win rates by the
issuer's rules."""

import random
from collections.abc import Callable
from datetime import UTC, datetime

from sqlalchemy import create_engine

from chargeresolve_evals.__main__ import add_by_rules
from chargeresolve_evals.checks import (
    Result,
    facts_found,
    load_cases,
    resolve,
    summary,
)
from chargeresolve_evals.report import render, results_json
from chargeresolve_evals.template import template_evidence
from chargeresolve_processor import schema as processor_schema
from chargeresolve_processor.seed import plant
from chargeresolve_store.generator import generate

TRACKING = "tracking:LO-100123-F1:6"


def test_the_cases_are_twenty_seeded_disputes_across_five_codes_seven_unwinnable() -> None:
    now = datetime.now(UTC)
    data = generate("outdoor", seed=42, now=now, customers=500, orders=2000)
    seeded = plant(data, random.Random(42), now)

    resolved = [resolve(case, seeded.disputes, seeded.planted) for case in load_cases()]

    assert len({s.dispute_id for s in resolved}) == len(resolved) == 20
    reasons = [s.reason_code for s in resolved]
    assert {code: reasons.count(code) for code in set(reasons)} == {
        "product_not_received": 5,
        "credit_not_processed": 4,
        "product_unacceptable": 4,
        "fraudulent": 4,
        "duplicate": 3,
    }
    assert sum(not s.winnable for s in resolved) == 7
    assert all(sum(f["decisive"] for f in s.facts) == 1 for s in resolved)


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


def _result(
    case: str, outcome: str | None, winnable: bool, found: bool, by_rules: str | None = None
) -> Result:
    fact = {
        "source": TRACKING,
        "what": "x",
        "decisive": True,
        "found_by": ["shipping"] if found else [],
    }
    return Result(
        case,
        f"dp_{case}",
        "product_not_received",
        10_000,
        winnable,
        [fact],
        outcome,
        by_rules if by_rules is not None else outcome,
    )


def test_the_summary_counts_wins_by_the_rules_and_money_both_ways() -> None:
    results = [
        _result("1", "won", True, True),
        _result("2", "won", True, False, by_rules="lost"),  # flipped by the issuer's noise
        _result("3", None, False, False),
    ]
    results[0].sent_back, results[0].dropped, results[1].fixes_open = 2, 1, True

    s = summary(results)

    assert (s["won_by_rules"], s["win_rate"], s["winnable_won"]) == (1, 1 / 3, 1)
    assert (s["won"], s["recovered_cents"], s["recovered_by_rules_cents"]) == (2, 20_000, 10_000)
    assert (s["decisive_found"], s["decisive_facts"], s["failed_runs"]) == (1, 3, 1)
    assert (s["sent_back"], s["dropped"], s["fixes_open"]) == (2, 1, 1)


def _run() -> dict[str, object]:
    return {"started": "2026-11-25T12:00:00+00:00", "git": "abc", "noise": 0.1, "cost_usd": "0.4"}


def test_the_report_sets_the_agents_beside_the_template() -> None:
    agents = [_result("1", "won", True, True)]
    templated = [_result("1", "lost", True, False)]

    report = render(results_json(_run(), agents, templated), None)

    assert "| Win rate, by the rules | 100% (1/1) | 0% (0/1) |" in report
    assert (
        "| 1 | dp_1 | yes | tracking:LO-100123-F1:6 (shipping) | won, won | lost, lost |" in report
    )
    assert "about $0.400 a round" in report
    assert "| product_not_received | 1/1 | 0/1 | 1/1 |" in report


def test_a_change_of_one_case_against_the_baseline_is_within_noise() -> None:
    templated = [_result("1", "lost", True, False), _result("2", "lost", True, False)]
    before = results_json(_run(), [_result("1", "lost", True, True)], templated)
    one_more = results_json(_run(), [_result("1", "won", True, True)], templated)
    two_more = results_json(
        _run(), [_result("1", "won", True, True), _result("2", "won", True, True)], templated
    )
    before_two = results_json(
        _run(), [_result("1", "lost", True, True), _result("2", "lost", True, True)], templated
    )

    assert "(+1, within noise)" in render(one_more, before)
    assert "(+2, better)" in render(two_more, before_two)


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


def test_the_decision_by_the_rules_is_read_from_the_processors_submissions(
    make_database: Callable[[str], str],
) -> None:
    url = make_database("chargeresolve_evals_test")
    engine = create_engine(url)
    processor_schema.metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(
            processor_schema.submissions.insert().values(
                merchant="m",
                idempotency_key="dp_1:round-1",
                dispute_id="dp_1",
                evidence_hash="h",
                evidence={},
                decision_by_rules="lost",
                decision="won",
                submitted_at=datetime.now(UTC),
            )
        )
    engine.dispose()
    results = [_result("1", "won", True, True), _result("2", None, True, False)]
    results[0].outcome_by_rules = results[1].outcome_by_rules = None

    add_by_rules(results, url)

    assert [r.outcome_by_rules for r in results] == ["lost", None]  # none for a failed run
