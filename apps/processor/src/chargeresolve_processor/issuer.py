"""The simple issuer: decides a dispute when its evidence is submitted.

Each dispute has a hidden rule, planted by the seed with the facts that decide it:
- `winnable`: whether any evidence can win it (a package delivered elsewhere can't);
- `any_of_sources`: the evidence must cite at least `min_sources` (default 1) of these
  sources, for example the tracking event that shows delivery, or the refund already given;
- `field` and `value`: optionally, a field that must be filled, and text it must contain
  (for example the tracking number in `shipping_tracking_number`); a `value` with no `field`
  must appear in any field (for example the name of who signed for the delivery).

Then a share of decisions (`noise`) is flipped, as real issuers are not fully predictable.
The flip is drawn from a generator seeded by the dispute id and the evidence's hash, so the
same submission always gets the same decision, while different evidence for the same dispute
gets a fresh draw: no dispute is lost or won by noise whatever is submitted.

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
    if len(cited & set(rule["any_of_sources"])) < rule.get("min_sources", 1):
        return "lost"
    field_name = rule.get("field")
    value = rule.get("value")
    if field_name is None and value is not None:
        texts = (field.get("text", "") for field in evidence.values())
        return "won" if any(value in text for text in texts) else "lost"
    if field_name is not None:
        field = evidence.get(field_name)
        if not field or not field.get("text", "").strip():
            return "lost"
        value = rule.get("value")
        if value is not None and value not in field["text"]:
            return "lost"
    return "won"


def flipped(dispute_id: str, evidence_hash: str, noise: float) -> bool:
    """Whether noise flips the decision on this evidence for this dispute."""
    digest = hashlib.sha256(f"{dispute_id}:{evidence_hash}".encode()).digest()
    return random.Random(int.from_bytes(digest[:8], "big")).random() < noise


def decide(
    dispute_id: str, rule: Json, evidence: Json, evidence_hash: str, noise: float
) -> tuple[Outcome, Outcome]:
    """The decision by the rules, and the final one after noise."""
    outcome = by_the_rules(rule, evidence)
    if flipped(dispute_id, evidence_hash, noise):
        return outcome, "lost" if outcome == "won" else "won"
    return outcome, outcome
