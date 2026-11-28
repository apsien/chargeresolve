"""The evals' cases and checks, without models: the cases resolve to seeded disputes, and
the checks count facts, the graph's own checks, money, and fight-or-accept decisions in code,
with win rates by the issuer's rules; and the retrieval eval's questions and scores."""

import random
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import create_engine

from chargeresolve_agents.retrieval import chunks
from chargeresolve_evals.__main__ import add_decisions, fixes_open
from chargeresolve_evals.checks import (
    Result,
    facts_found,
    load_cases,
    resolve,
    summary,
)
from chargeresolve_evals.report import render, results_json
from chargeresolve_evals.rules import Question, load_questions, scores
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

    assert (
        "| Win rate, by the rules (an accept counts as a loss) | 100% (1/1) | 0% (0/1) |" in report
    )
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


def test_the_issuers_decisions_are_read_from_the_processors_first_round_submissions(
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
        conn.execute(  # a second round's: not the case's
            processor_schema.submissions.insert().values(
                merchant="m",
                idempotency_key="dp_1:round-2",
                dispute_id="dp_1",
                round=2,
                evidence_hash="h2",
                evidence={},
                decision_by_rules="won",
                decision="lost",
                submitted_at=datetime.now(UTC),
            )
        )
    engine.dispose()
    results = [_result("1", None, True, True), _result("2", None, True, False)]
    results[0].outcome_by_rules = results[1].outcome_by_rules = None  # still under review

    add_decisions(results, url)

    assert [(r.outcome_by_rules, r.outcome) for r in results] == [("lost", "won"), (None, None)]


def _decided(case: str, decision: str, winnable: bool, **changes: object) -> Result:
    outcome = {"fought": "won" if winnable else "lost", "accepted": "lost"}.get(decision)
    result = _result(case, outcome, winnable, True, by_rules=outcome)
    result.decision = decision
    for name, value in changes.items():
        setattr(result, name, value)
    return result


def test_the_summary_counts_correct_decisions_and_wins_over_fought_disputes() -> None:
    results = [
        _decided("1", "fought", True),
        _decided("2", "accepted", False, by_rules_alone=True),
        _decided("3", "accepted", True, by_rules_alone=True),  # a winnable case given up
        _decided("4", "fought", False),
        _decided("5", "incomplete", True),
    ]

    s = summary(results)

    assert (s["fought"], s["fought_won_by_rules"], s["accepted"]) == (2, 1, 2)
    assert (s["winnable_fought"], s["unwinnable_accepted"], s["unwinnable"]) == (1, 1, 2)
    assert (s["winnable_accepted_by_rules"], s["incomplete"], s["failed_runs"]) == (1, 1, 0)
    assert (s["won_by_rules"], s["win_rate"]) == (1, 1 / 5)  # an accept counts as a loss


def test_the_report_shows_decisions_and_accepted_cases() -> None:
    agents = [_decided("1", "fought", True), _decided("2", "accepted", False, by_rules_alone=True)]
    templated = [_result("1", "lost", True, False), _result("2", "lost", False, False)]

    report = render(results_json(_run(), agents, templated), None)

    assert "| Win rate over disputes fought, by the rules | 100% (1/1) | 0% (0/2) |" in report
    assert (
        "| Correct decisions: winnable fought, unwinnable accepted | 2/2 (1/1 fought, 1/1 "
        in report
    )
    assert "| Winnable disputes accepted by the rules alone | 0 | - |" in report
    assert "| accepted by the rules alone | lost, lost |" in report


def test_the_retrieval_questions_expect_sections_that_exist() -> None:
    sections = {c.id for c in chunks(Path(__file__).parents[2] / "config" / "rules" / "networks")}

    questions = load_questions()

    assert len(questions) == 15
    assert {e for q in questions for e in q.expected} <= sections


def test_recall_and_mrr_are_averaged_over_the_questions() -> None:
    questions = [Question("a", ["x", "y"]), Question("b", ["z"])]

    recall, mrr = scores([["x", "q", "y"], ["q", "q", "q", "q", "q", "z"]], questions)

    assert (recall, mrr) == (0.5, 0.5)  # z is sixth: outside the top 5


def test_only_a_draft_can_reach_approval_with_fixes_open() -> None:
    draft = {"product_description": {"text": "x", "sources": []}}

    assert fixes_open({"draft": draft, "review": {"ok": False, "fixes": ["cite it"]}})
    assert not fixes_open({"draft": draft, "review": {"ok": True, "fixes": []}})
    assert not fixes_open({"assessment": {"recommendation": "accept"}})  # an accept: no draft
