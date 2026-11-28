"""The personal-data rules against the test set (corpus.yaml): every email and phone number
is masked, and tokenized so it can be restored; every near miss stays as it is."""

from pathlib import Path
from typing import Any

import pytest
import yaml

from chargeresolve_pii.personal import mask, restore, tokenize

CORPUS = yaml.safe_load((Path(__file__).parent / "corpus.yaml").read_text())


@pytest.mark.parametrize("case", CORPUS["personal"], ids=lambda case: case["text"][:40])
def test_personal_data_is_masked(case: dict[str, Any]) -> None:
    masked = mask(case["text"])

    for value in case["values"]:
        assert value not in masked, masked
    assert masked.count(f"[{case['kind'].upper()}]") == len(case["values"])


@pytest.mark.parametrize("case", CORPUS["personal"], ids=lambda case: case["text"][:40])
def test_personal_data_is_tokenized_and_restored(case: dict[str, Any]) -> None:
    tokenized, values = tokenize(case["text"])

    for value in case["values"]:
        assert value not in tokenized, tokenized
    assert sorted(values.values()) == sorted(case["values"])
    assert restore(tokenized, values) == case["text"]


@pytest.mark.parametrize("text", CORPUS["not_personal"])
def test_near_misses_stay(text: str) -> None:
    assert mask(text) == text
    assert tokenize(text) == (text, {})


def test_the_same_value_gets_the_same_placeholder() -> None:
    tokenized, values = tokenize(
        "Write to jane@example.com or call 415-555-0132; jane@example.com is best."
    )

    assert tokenized == "Write to [EMAIL_1] or call [PHONE_1]; [EMAIL_1] is best."
    assert values == {"[EMAIL_1]": "jane@example.com", "[PHONE_1]": "415-555-0132"}


def test_restoring_leaves_unknown_placeholders() -> None:
    assert restore("[EMAIL_1] and [EMAIL_2]", {"[EMAIL_1]": "a@example.com"}) == (
        "a@example.com and [EMAIL_2]"
    )
    assert restore("no values", None) == "no values"


@pytest.mark.parametrize(
    ("text", "masked"),
    [
        ("Signed for by Jane Rivera at the front door.", "Signed for by [NAME] at the front door."),
        ("Signed for by J. Rivera.", "Signed for by [NAME]."),
        ("Hi Jane, it's on its way.", "Hi [NAME], it's on its way."),
        ("RIVERA signed; Jane  Rivera too.", "[NAME] signed; [NAME] too."),
        ("Write to jane.rivera@example.com.", "Write to [EMAIL]."),
    ],
)
def test_known_names_are_masked_with_their_forms(text: str, masked: str) -> None:
    assert mask(text, ["Jane Rivera"]) == masked


def test_only_whole_words_capitalized_as_names_are_masked() -> None:
    names = ["Will Mayfield"]

    assert mask("Will said it will arrive at Mayfields.", names) == (
        "[NAME] said it will arrive at Mayfields."
    )
    assert mask("A signer given as an initial: J. Rivera, J.", ["J. Rivera"]) == (
        "A signer given as an initial: [NAME], J."
    )


def test_no_names_masks_only_emails_and_phones() -> None:
    assert mask("Jane Rivera, 415-555-0132", []) == "Jane Rivera, [PHONE]"
    assert mask("Jane Rivera", ["", "  "]) == "Jane Rivera"
