"""The facts a merchant's policy decides on, all taken from the dispute itself by code, and
the actions it decides.

  fight    denied: the dispute is accepted by policy, before any agent runs
  submit   allowed: a draft the reviewer passed is submitted without a person;
           require_approval: an analyst decides
"""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Literal

ACTIONS = ("fight", "submit")
REASON_CODES = (
    "product_not_received",
    "credit_not_processed",
    "product_unacceptable",
    "fraudulent",
    "duplicate",
)
PROCESSORS = ("processor", "stripe")

Kind = Literal["number", "enum"]
FACTS: dict[str, Kind] = {
    "amount": "number",  # US dollars
    "reason_code": "enum",
    "processor": "enum",
    "days_to_deadline": "number",
}
ENUMS: dict[str, tuple[str, ...]] = {"reason_code": REASON_CODES, "processor": PROCESSORS}

Value = Decimal | str
Facts = dict[str, Value]


@dataclass(frozen=True)
class Dispute:
    amount: Decimal  # US dollars
    reason_code: str
    processor: str
    evidence_due_by: datetime


def facts(dispute: Dispute, now: datetime) -> Facts:
    days = Decimal((dispute.evidence_due_by - now).total_seconds()) / 86400
    return {
        "amount": dispute.amount,
        "reason_code": dispute.reason_code,
        "processor": dispute.processor,
        "days_to_deadline": days.quantize(Decimal("0.01")),
    }
