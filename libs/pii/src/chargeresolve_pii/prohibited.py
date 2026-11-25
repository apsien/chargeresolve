"""Prohibited data: card numbers and security codes, government ID
numbers, and passwords. Found in text and replaced before anything stores it, sends it to a
model, or logs it:

  card numbers      13 to 19 digits, in groups separated by single spaces or
                    dashes, that pass the Luhn check (the checksum every
                    card number carries); more digits after it, such as
                    an expiry or a code, don't hide it                    [REDACTED_CARD]
  security codes    3 or 4 digits after "CVV", "CVC", "security code", or
                    right after a card number (an expiry may come between) [REDACTED_CARD]
  US SSNs           ddd-dd-dddd in the valid ranges, or 9 digits after
                    "SSN" or "social security (number)"                   [REDACTED_ID]
  passports and     the number after "passport" or "driver's license",
  driver's licenses with a digit in it                                    [REDACTED_ID]
  passwords         the word after "password is", "password:", "pw:" and
                    the like, unless it's an everyday word ("my password
                    is wrong")                                            [REDACTED_PASSWORD]

Rules rather than a model, so the same text always gives the same result. Near misses stay:
order numbers (EO-101631), tracking numbers (12 or 22 digits), phone numbers, prices, dates,
and the 6-digit one-time codes customers type to verify their account.
"""

import re
from dataclasses import dataclass
from typing import Literal

Kind = Literal["card", "id", "password"]
PLACEHOLDERS: dict[Kind, str] = {
    "card": "[REDACTED_CARD]",
    "id": "[REDACTED_ID]",
    "password": "[REDACTED_PASSWORD]",
}

# A run of digit groups, such as "4111 1111 1111 1111 123"; card numbers are found in it.
_DIGIT_RUN = re.compile(r"(?<![\w-])\d+(?:[ -]\d+)*(?![\w-])")
_GROUP = re.compile(r"\d+")
# After a card number: an optional expiry ("12/27", "exp 12/2027"), then a 3 or 4 digit code.
_CODE_AFTER_CARD = re.compile(
    r"[\s,;]*(?:exp\w*\.?:?\s*)?(?:\d{1,2}\s*/\s*\d{2,4}[\s,;]*)?(\d{3,4})(?![\w/-])",
    re.IGNORECASE,
)
_SECURITY_CODE = re.compile(
    r"\b(?:cvv2?|cvc2?|cid|security code)\b[^\w\n]{0,3}(?:is\s+)?(\d{3,4})\b", re.IGNORECASE
)
_SSN = re.compile(r"\b(?!000|666|9\d\d)\d{3}-(?!00)\d{2}-(?!0000)\d{4}\b")
_SSN_AFTER_WORDS = re.compile(
    r"\b(?:ssn|social security(?: number| no\.?)?)\b[^\w\n]{0,3}(?:is\s+)?"
    r"(\d{3}[ -]?\d{2}[ -]?\d{4})\b",
    re.IGNORECASE,
)
_DOCUMENT = re.compile(
    r"\b(?:passport|driver'?s? licen[cs]e|driving licen[cs]e)"
    r"(?:\s+(?:number|no\.?|#))?[^\w\n]{0,3}(?:is\s+)?([A-Z0-9][A-Z0-9-]{4,19})\b",
    re.IGNORECASE,
)
_PASSWORD = re.compile(
    r"\b(?:password|passcode|passwd|pwd|pw)\b(?:\s+(?:is|was)\b\s*|\s*[:=]\s*)[\"'“]?([^\s\"'”]+)",
    re.IGNORECASE,
)
# "my password is wrong": the word after "is" that isn't a password.
_NOT_A_PASSWORD = frozenset(
    {
        *("a", "an", "the", "my", "your", "not", "no", "wrong", "incorrect", "correct"),
        *("right", "invalid", "expired", "locked", "reset", "changed", "working", "broken"),
        *("same", "different", "too", "still", "now", "case", "required", "forgotten"),
        *("lost", "missing", "fine", "ok", "okay", "correctly", "incorrectly", "being"),
    }
)


@dataclass(frozen=True)
class Redacted:
    text: str
    kinds: frozenset[Kind]  # what was removed; empty if nothing


def redact(text: str) -> Redacted:
    spans: list[tuple[int, int, Kind]] = []
    for run in _DIGIT_RUN.finditer(text):
        for start, end in _cards(run):
            spans.append((start, end, "card"))
            code = _CODE_AFTER_CARD.match(text, end)
            if code:
                spans.append((code.start(1), code.end(1), "card"))
    spans += [(m.start(1), m.end(1), "card") for m in _SECURITY_CODE.finditer(text)]
    spans += [(m.start(), m.end(), "id") for m in _SSN.finditer(text)]
    spans += [(m.start(1), m.end(1), "id") for m in _SSN_AFTER_WORDS.finditer(text)]
    spans += [
        (m.start(1), m.end(1), "id")
        for m in _DOCUMENT.finditer(text)
        if any(c.isdigit() for c in m.group(1))
    ]
    for m in _PASSWORD.finditer(text):
        word = m.group(1).rstrip(".,;!?)")
        if word and word.lower() not in _NOT_A_PASSWORD:
            spans.append((m.start(1), m.start(1) + len(word), "password"))
    if not spans:
        return Redacted(text, frozenset())
    out, kinds, at = [], set(), 0
    for start, end, kind in sorted(spans):
        if start < at:  # inside a span already replaced
            continue
        out += [text[at:start], PLACEHOLDERS[kind]]
        kinds.add(kind)
        at = end
    out.append(text[at:])
    return Redacted("".join(out), frozenset(kinds))


def _cards(run: re.Match[str]) -> list[tuple[int, int]]:
    """The card numbers in a run of digit groups: the longest whole groups that make one,
    from left to right."""
    groups = list(_GROUP.finditer(run.group()))
    found, i = [], 0
    while i < len(groups):
        best = None
        for j in range(i, len(groups)):
            digits = "".join(g.group() for g in groups[i : j + 1])
            if len(digits) > 19:
                break
            if len(digits) >= 13 and _luhn(digits):
                best = j
        if best is None:
            i += 1
            continue
        found.append((run.start() + groups[i].start(), run.start() + groups[best].end()))
        i = best + 1
    return found


def _luhn(digits: str) -> bool:
    total = 0
    for i, char in enumerate(reversed(digits)):
        n = int(char)
        if i % 2:
            n = n * 2 - 9 if n > 4 else n * 2
        total += n
    return total % 10 == 0
