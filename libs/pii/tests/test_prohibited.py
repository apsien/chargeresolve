"""The prohibited-data rules against the test set (corpus.yaml): every prohibited value is
replaced, by its kind's placeholder, and every near miss stays as it is."""

from pathlib import Path
from typing import Any

import pytest
import yaml

from chargeresolve_pii.prohibited import PLACEHOLDERS, redact

CORPUS = yaml.safe_load((Path(__file__).parent / "corpus.yaml").read_text())


@pytest.mark.parametrize("case", CORPUS["prohibited"], ids=lambda case: case["text"][:40])
def test_prohibited_data_is_replaced(case: dict[str, Any]) -> None:
    redacted = redact(case["text"])

    for value in case["values"]:
        digits_or_word = value.split()[-1]  # "cvv 123": the code; "12/27 123": the code
        assert digits_or_word not in redacted.text, redacted.text
    assert PLACEHOLDERS[case["kind"]] in redacted.text
    assert redacted.kinds == {case["kind"]}


@pytest.mark.parametrize("text", CORPUS["allowed"])
def test_near_misses_stay(text: str) -> None:
    assert redact(text).text == text
    assert redact(text).kinds == set()


def test_the_rest_of_the_message_is_kept() -> None:
    redacted = redact("Hi! My card 4111 1111 1111 1111 was charged twice for order LO-101631.")

    assert redacted.text == "Hi! My card [REDACTED_CARD] was charged twice for order LO-101631."
    assert redacted.kinds == {"card"}


def test_several_kinds_in_one_message() -> None:
    redacted = redact("SSN 123-45-6789, password: hunter2, card 5555555555554444")

    assert redacted.text == (
        "SSN [REDACTED_ID], password: [REDACTED_PASSWORD], card [REDACTED_CARD]"
    )
    assert redacted.kinds == {"id", "password", "card"}
