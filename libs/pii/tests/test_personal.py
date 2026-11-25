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
