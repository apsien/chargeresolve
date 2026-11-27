"""A merchant's policy (config/merchants/<id>/policy.yaml) and its evaluation.

A policy is versioned YAML: rules that `deny` an action or `require_approval` when all of
their conditions hold, and a default outcome per action. Any `deny` wins, then any
`require_approval`, then the default. Evaluation is pure: the same facts always give the
same decision. A policy is checked when loaded, so a misspelled fact, action, or value fails
at start rather than at a dispute.
"""

from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, model_validator

from chargeresolve_policy.facts import ACTIONS, ENUMS, FACTS, Facts, Value

Outcome = Literal["allow", "require_approval", "deny"]
Operator = Literal["eq", "ne", "lt", "lte", "gt", "gte", "in", "not_in"]

PRECEDENCE: tuple[Outcome, ...] = ("deny", "require_approval")
OPERATORS = {
    "number": ("eq", "ne", "lt", "lte", "gt", "gte"),
    "enum": ("eq", "ne", "in", "not_in"),
}


class Rule(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    action: str
    when: dict[str, dict[Operator, Any]]
    outcome: Literal["require_approval", "deny"]
    reason: str  # shown to the analyst, and kept with the decision

    @model_validator(mode="after")
    def _check(self) -> "Rule":
        if self.action not in ACTIONS:
            raise ValueError(f"rule {self.id}: unknown action {self.action!r}")
        if not self.when:
            raise ValueError(f"rule {self.id}: no conditions")
        for fact, conditions in self.when.items():
            if fact not in FACTS:
                raise ValueError(f"rule {self.id}: unknown fact {fact!r}")
            if not conditions:
                raise ValueError(f"rule {self.id}: no condition on {fact}")
            for op, value in conditions.items():
                _check_condition(self.id, fact, op, value)
        return self


class Policy(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    version: int
    rules: list[Rule]
    defaults: dict[str, Outcome]

    @model_validator(mode="after")
    def _check(self) -> "Policy":
        ids = [rule.id for rule in self.rules]
        duplicates = sorted({i for i in ids if ids.count(i) > 1})
        if duplicates:
            raise ValueError(f"duplicate rule ids: {duplicates}")
        unknown = sorted(set(self.defaults) - set(ACTIONS))
        if unknown:
            raise ValueError(f"defaults for unknown actions: {unknown}")
        missing = [action for action in ACTIONS if action not in self.defaults]
        if missing:
            raise ValueError(f"no default for: {missing}")
        return self


class PolicyDecision(BaseModel):
    model_config = ConfigDict(frozen=True)

    outcome: Outcome
    rule_ids: list[str]  # the rules that decided it, for the audit record; none for the default
    reason: str
    policy_version: int

    @property
    def rule(self) -> str:
        """Who decided, for `decided_by`: policy:<the first rule>, or policy:default."""
        return f"policy:{self.rule_ids[0] if self.rule_ids else 'default'}"


def load_policy(path: Path) -> Policy:
    try:
        return Policy.model_validate(yaml.safe_load(path.read_text()))
    except ValueError as exc:
        raise ValueError(f"{path}: {exc}") from None


def evaluate(policy: Policy, action: str, facts: Facts) -> PolicyDecision:
    if action not in ACTIONS:
        raise ValueError(f"unknown action {action!r}")
    fired: dict[Outcome, list[tuple[str, str]]] = {"deny": [], "require_approval": []}
    for rule in policy.rules:
        if rule.action == action and _matches(rule, facts):
            fired[rule.outcome].append((rule.id, rule.reason))
    for outcome in PRECEDENCE:
        if fired[outcome]:
            return PolicyDecision(
                outcome=outcome,
                rule_ids=[rule_id for rule_id, _ in fired[outcome]],
                reason=" ".join(reason for _, reason in fired[outcome]),
                policy_version=policy.version,
            )
    return PolicyDecision(
        outcome=policy.defaults[action],
        rule_ids=[],
        reason="No rule applies; the policy's default.",
        policy_version=policy.version,
    )


def _matches(rule: Rule, facts: Facts) -> bool:
    """Whether every condition holds. A missing fact is a bug in the caller."""
    for fact, conditions in rule.when.items():
        if fact not in facts:
            raise KeyError(f"No fact {fact!r} for rule {rule.id}")
        value = facts[fact]
        if not all(_holds(fact, op, value, expected) for op, expected in conditions.items()):
            return False
    return True


def _holds(fact: str, op: Operator, value: Value, expected: Any) -> bool:
    if FACTS[fact] == "number":
        value, expected = Decimal(str(value)), Decimal(str(expected))
    match op:
        case "eq":
            return bool(value == expected)
        case "ne":
            return bool(value != expected)
        case "lt":
            return bool(value < expected)
        case "lte":
            return bool(value <= expected)
        case "gt":
            return bool(value > expected)
        case "gte":
            return bool(value >= expected)
        case "in":
            return value in expected
        case "not_in":
            return value not in expected


def _check_condition(rule_id: str, fact: str, op: str, value: Any) -> None:
    kind = FACTS[fact]
    where = f"rule {rule_id}: {fact} {op}"
    if op not in OPERATORS[kind]:
        raise ValueError(f"{where}: {op} doesn't apply to a {kind} fact")
    if op in ("in", "not_in") and (not isinstance(value, list) or not value):
        raise ValueError(f"{where}: expects a non-empty list")
    for v in value if op in ("in", "not_in") else [value]:
        if kind == "enum" and v not in ENUMS[fact]:
            raise ValueError(f"{where}: {v!r} is not one of {list(ENUMS[fact])}")
        if kind == "number" and (isinstance(v, bool) or not isinstance(v, int | float)):
            raise ValueError(f"{where}: expects a number")
