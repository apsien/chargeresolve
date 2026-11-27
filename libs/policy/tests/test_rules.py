"""The policy's rules: precedence, conditions, the facts from a dispute, a bad policy refused
when loaded, and the sample merchants' policies."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from chargeresolve_policy.facts import Dispute, facts
from chargeresolve_policy.rules import Policy, evaluate, load_policy

MERCHANTS = Path(__file__).parents[3] / "config" / "merchants"
NOW = datetime(2026, 11, 27, 12, tzinfo=UTC)


def _policy(*rules: dict[str, Any], fight: str = "allow", submit: str = "allow") -> Policy:
    return Policy.model_validate(
        {"version": 3, "defaults": {"fight": fight, "submit": submit}, "rules": list(rules)}
    )


def _facts(amount: str = "120", reason: str = "product_not_received", days: int = 8) -> Any:
    dispute = Dispute(Decimal(amount), reason, "processor", NOW + timedelta(days=days))
    return facts(dispute, NOW)


def _rule(id: str, action: str, when: dict[str, Any], outcome: str = "deny") -> dict[str, Any]:
    return {"id": id, "action": action, "when": when, "outcome": outcome, "reason": f"{id}."}


def test_deny_wins_over_require_approval_which_wins_over_the_default() -> None:
    policy = _policy(
        _rule("big", "submit", {"amount": {"gt": 100}}, "require_approval"),
        _rule("fraud", "submit", {"reason_code": {"eq": "fraudulent"}}),
        _rule("pnr", "submit", {"reason_code": {"in": ["product_not_received"]}}),
    )

    assert evaluate(policy, "submit", _facts("120", "fraudulent")).outcome == "deny"
    decided = evaluate(policy, "submit", _facts("120", "fraudulent"))
    assert decided.rule_ids == ["fraud"] and decided.rule == "policy:fraud"
    decided = evaluate(policy, "submit", _facts("120", "duplicate"))
    assert (decided.outcome, decided.rule_ids) == ("require_approval", ["big"])
    decided = evaluate(policy, "submit", _facts("80", "duplicate"))
    assert (decided.outcome, decided.rule, decided.policy_version) == (
        "allow",
        "policy:default",
        3,
    )


def test_every_condition_of_a_rule_must_hold() -> None:
    policy = _policy(
        _rule("late_small", "fight", {"amount": {"lt": 50}, "days_to_deadline": {"lte": 2}})
    )

    assert evaluate(policy, "fight", _facts("40", days=1)).outcome == "deny"
    assert evaluate(policy, "fight", _facts("40", days=5)).outcome == "allow"
    assert evaluate(policy, "fight", _facts("60", days=1)).outcome == "allow"


def test_a_rule_applies_only_to_its_action() -> None:
    policy = _policy(_rule("small", "fight", {"amount": {"lt": 50}}), submit="require_approval")

    assert evaluate(policy, "submit", _facts("40")).outcome == "require_approval"


def test_the_facts_come_from_the_dispute() -> None:
    dispute = Dispute(Decimal("84.00"), "duplicate", "stripe", NOW + timedelta(hours=36))

    assert facts(dispute, NOW) == {
        "amount": Decimal("84.00"),
        "reason_code": "duplicate",
        "processor": "stripe",
        "days_to_deadline": Decimal("1.50"),
    }


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"defaults": {"fight": "allow"}}, "no default for: \\['submit'\\]"),
        ({"rules": [_rule("x", "refund", {"amount": {"lt": 1}})]}, "unknown action"),
        ({"rules": [_rule("x", "fight", {"amonut": {"lt": 1}})]}, "unknown fact 'amonut'"),
        ({"rules": [_rule("x", "fight", {"amount": {"in": [1]}})]}, "in doesn't apply"),
        ({"rules": [_rule("x", "fight", {"amount": {"lt": "50"}})]}, "expects a number"),
        ({"rules": [_rule("x", "fight", {"reason_code": {"eq": "fraud"}})]}, "is not one of"),
        ({"rules": [_rule("x", "fight", {})]}, "no conditions"),
        (
            {"rules": [_rule("x", "fight", {"amount": {"lt": 1}})] * 2},
            "duplicate rule ids",
        ),
    ],
)
def test_a_bad_policy_is_refused_when_loaded(
    tmp_path: Path, change: dict[str, Any], message: str
) -> None:
    import yaml

    policy = {"version": 1, "defaults": {"fight": "allow", "submit": "allow"}, "rules": []}
    path = tmp_path / "policy.yaml"
    path.write_text(yaml.safe_dump({**policy, **change}))

    with pytest.raises(ValueError, match=message):
        load_policy(path)


@pytest.mark.parametrize("merchant", ["larkfield-outdoor", "larkfield-outdoor-stripe"])
def test_the_sample_merchants_policy(merchant: str) -> None:
    policy = load_policy(MERCHANTS / merchant / "policy.yaml")

    assert evaluate(policy, "fight", _facts("29.99")).rule == "policy:below_minimum"
    assert evaluate(policy, "fight", _facts("50")).outcome == "allow"
    assert evaluate(policy, "submit", _facts("300")).outcome == "allow"
    assert evaluate(policy, "submit", _facts("300.01")).rule == "policy:large_amount"
    assert evaluate(policy, "submit", _facts("80", "fraudulent")).rule == "policy:fraudulent"
