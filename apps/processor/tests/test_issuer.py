"""The simple issuer's rules, its noise, and that its rules stay inside the processor."""

from pathlib import Path

import pytest

from chargeresolve_processor.issuer import by_the_rules, decide, flipped

TRACKING = "tracking:LO-100123-F1:6"
RULE = {
    "winnable": True,
    "any_of_sources": [TRACKING],
    "field": "shipping_tracking_number",
    "value": "1ZABC",
}


def _field(text: str, *sources: str) -> dict[str, object]:
    return {"text": text, "sources": list(sources)}


def test_won_with_the_cited_source_and_the_required_field() -> None:
    evidence = {"shipping_tracking_number": _field("Tracking 1ZABC, delivered.", TRACKING)}

    assert by_the_rules(RULE, evidence) == "won"


@pytest.mark.parametrize(
    "evidence",
    [
        {"shipping_tracking_number": _field("Tracking 1ZABC, delivered.")},  # nothing cited
        {"uncategorized_text": _field("Delivered.", TRACKING)},  # the field is missing
        {"shipping_tracking_number": _field("Tracking 1ZXYZ.", TRACKING)},  # wrong number
        {"shipping_tracking_number": _field("Tracking 1ZABC.", "order:LO-100123")},
    ],
)
def test_lost_without_what_the_rule_needs(evidence: dict[str, object]) -> None:
    assert by_the_rules(RULE, evidence) == "lost"


def test_an_unwinnable_dispute_is_lost_whatever_the_evidence() -> None:
    rule = {**RULE, "winnable": False}
    evidence = {"shipping_tracking_number": _field("Tracking 1ZABC.", TRACKING)}

    assert by_the_rules(rule, evidence) == "lost"


def test_without_noise_the_decision_is_the_rules() -> None:
    evidence = {"shipping_tracking_number": _field("Tracking 1ZABC.", TRACKING)}

    assert all(
        decide(f"dp_{n:04d}", RULE, evidence, "h", noise=0) == ("won", "won") for n in range(500)
    )


def test_noise_is_the_same_for_the_same_submission() -> None:
    assert [flipped("dp_0007", "h1", 0.5) for _ in range(5)] == [flipped("dp_0007", "h1", 0.5)] * 5


def test_noise_varies_with_the_evidence() -> None:
    """No dispute is decided by noise whatever is submitted: other evidence, another draw."""
    draws = {flipped("dp_0007", f"h{n}", 0.5) for n in range(50)}

    assert draws == {True, False}


def test_noise_flips_about_its_share_of_decisions() -> None:
    flips = sum(flipped(f"dp_{n:05d}", "h", 0.1) for n in range(5000))

    assert 400 <= flips <= 600


def test_a_flip_keeps_the_decision_by_the_rules() -> None:
    evidence = {"shipping_tracking_number": _field("Tracking 1ZABC.", TRACKING)}
    flipped_ids = [f"dp_{n:04d}" for n in range(200) if flipped(f"dp_{n:04d}", "h", 0.1)]

    assert flipped_ids
    assert {decide(d, RULE, evidence, "h", noise=0.1) for d in flipped_ids} == {("won", "lost")}


def test_only_the_processor_imports_the_issuer() -> None:
    root = Path(__file__).parents[3]
    importers = [
        path.relative_to(root)
        for folder in ("apps", "libs")
        for path in (root / folder).rglob("*.py")
        if "chargeresolve_processor.issuer" in path.read_text()
        or "from chargeresolve_processor import issuer" in path.read_text()
    ]

    outside = [p for p in importers if not str(p).startswith("apps/processor/")]
    assert outside == []
