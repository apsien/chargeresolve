"""The simple issuer: decides a dispute when its evidence is submitted.

Each dispute has a hidden rule, planted by the seed with the facts that decide it:
- `winnable`: whether any evidence can win it (a package delivered elsewhere can't);
- `any_of_sources`: the evidence must cite at least one of these sources, for example the
  tracking event that shows delivery, or the refund already given;
- `field` and `value`: optionally, a field that must be filled, and text it must contain
  (for example the tracking number in `shipping_tracking_number`).

Then a share of decisions (`noise`) is flipped, as real issuers are not fully predictable.
The flip is drawn from a generator seeded by the dispute id, so the same submission always
gets the same decision.

Nothing outside the processor imports this module: the agents must not see the rules.
"""

import hashlib
import random
from typing import Any, Literal

Json = dict[str, Any]
Outcome = Literal["won", "lost"]


def by_the_rules(rule: Json, evidence: Json) -> Outcome:
    """The decision before noise."""
    if not rule["winnable"]:
        return "lost"
    cited = {source for field in evidence.values() for source in field.get("sources", [])}
    if not cited & set(rule["any_of_sources"]):
        return "lost"
    field_name = rule.get("field")
    if field_name is not None:
        field = evidence.get(field_name)
        if not field or not field.get("text", "").strip():
            return "lost"
        value = rule.get("value")
        if value is not None and value not in field["text"]:
            return "lost"
    return "won"


def flipped(dispute_id: str, noise: float) -> bool:
    """Whether noise flips this dispute's decision."""
    seed = int.from_bytes(hashlib.sha256(dispute_id.encode()).digest()[:8], "big")
    return random.Random(seed).random() < noise


def decide(dispute_id: str, rule: Json, evidence: Json, noise: float) -> Outcome:
    outcome = by_the_rules(rule, evidence)
    if flipped(dispute_id, noise):
        return "lost" if outcome == "won" else "won"
    return outcome
