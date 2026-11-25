"""Personal data: email addresses and phone numbers. Kept, unlike
prohibited data, but only where they're needed:

  mask(text)        replaced for good, where nobody needs them back: logs, content gaps,
                    audit details                                          [EMAIL] [PHONE]
  tokenize(text)    replaced by numbered placeholders, with the values returned separately
                    to be stored encrypted: messages                    [EMAIL_1] [PHONE_1]
  restore(text, values)  the text as written, for the people and models that need it

  emails            name@domain.tld
  phone numbers     US style, (415) 555-0132, 415-555-0132, 415.555.0132, +1 415 555 0132,
                    or 4155550132 (10 digits, or 11 starting with 1); and international
                    ones starting with "+", +44 20 7946 0958

Order numbers stay (EO-101631: they identify no one on their own), and so do tracking
numbers (12 or 22 digits), one-time codes, prices, and dates.
"""

import re
from collections.abc import Callable
from typing import Literal

PersonalKind = Literal["email", "phone"]

_EMAIL = re.compile(r"(?<![\w.+-])[\w.+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}\b")
_PHONE = re.compile(
    r"(?<![\w+-])(?:"
    # US style: an optional +1, a 3-digit area code (maybe in parentheses), 3 and 4 digits.
    r"(?:\+?1[ .-]?)?(?:\(\d{3}\)\s?|\d{3}[ .-])\d{3}[ .-]\d{4}"
    r"|1?\d{10}"  # the same digits without separators
    r"|\+\d{1,3}(?:[ .-]?\(?\d{1,4}\)?){2,5}"  # international, from the "+"
    r")(?![\w-])"
)
_INTERNATIONAL_DIGITS = range(8, 16)  # E.164: at most 15 digits


def mask(text: str) -> str:
    """Emails as [EMAIL], phone numbers as [PHONE]."""
    return _replace(text, lambda kind, _: f"[{kind.upper()}]")


def tokenize(text: str) -> tuple[str, dict[str, str]]:
    """The text with [EMAIL_1], [PHONE_1]… in place of the values (the same value, the same
    placeholder), and placeholder -> value."""
    values: dict[str, str] = {}
    counts: dict[PersonalKind, int] = {"email": 0, "phone": 0}

    def placeholder(kind: PersonalKind, value: str) -> str:
        for existing, known in values.items():
            if known == value:
                return existing
        counts[kind] += 1
        name = f"[{kind.upper()}_{counts[kind]}]"
        values[name] = value
        return name

    return _replace(text, placeholder), values


def restore(text: str, values: dict[str, str] | None) -> str:
    for placeholder, value in (values or {}).items():
        text = text.replace(placeholder, value)
    return text


def _replace(text: str, replacement: Callable[[PersonalKind, str], str]) -> str:
    text = _EMAIL.sub(lambda match: replacement("email", match.group()), text)

    def phone(match: re.Match[str]) -> str:
        value = match.group()
        digits = sum(char.isdigit() for char in value)
        if value.startswith("+") and digits not in _INTERNATIONAL_DIGITS:
            return value
        return replacement("phone", value)

    return _PHONE.sub(phone, text)
