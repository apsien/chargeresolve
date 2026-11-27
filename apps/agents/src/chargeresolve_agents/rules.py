"""Fight or accept, the part in code: what the round's records show, read by rules rather
than a model, so a fact against the store is found even when no agent cited it.

`records` holds every record the evidence agents' tools returned, by source id
({source: {tool, record}}, see `collect`). `check` reads them for the reason code's
requirements (config/rules/requirements.yaml), the customer's messages, and the facts that
tell against the store. With no requirement met and no message, the rules alone recommend
accepting; otherwise the assessor weighs what they found.
"""

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import yaml

from chargeresolve_agents.tools import SOURCE_KEYS

Json = dict[str, Any]

# The tool each kind of source comes from in full. When two tools return the same source,
# its record from this tool wins (the carrier's tracking over a copy elsewhere, the order
# from get_order over an order's summary); otherwise the first record found is kept.
HOME = {
    "order": "get_order",
    "refund": "get_order",
    "return": "get_order",
    "tracking": "get_tracking",
    "pod": "get_proof_of_delivery",
    "charge": "get_charge",
    "message": "get_conversation",
    "product": "get_product",
    "policy": "get_policy",
}


def load_requirements(path: Path) -> dict[str, list[str]]:
    """Reason code -> the names of its requirements, each a check in this module."""
    data: dict[str, list[str]] = yaml.safe_load(path.read_text())
    unknown = {name for names in data.values() for name in names} - set(CHECKS)
    if unknown:
        raise ValueError(f"{path}: unknown requirements {sorted(unknown)}")
    return data


def collect(tool: str, result: Any, into: dict[str, Json]) -> None:
    """Adds each record in a tool result under its source id: every dict holding an id
    (SOURCE_KEYS) is the record of that id, so refunds and returns inside an order, and the
    other charges inside a charge, are records of their own."""
    if isinstance(result, list):
        for item in result:
            collect(tool, item, into)
        return
    if not isinstance(result, dict):
        return
    for key, value in result.items():
        if key in SOURCE_KEYS and isinstance(value, str) and value:
            _keep(into, f"{SOURCE_KEYS[key]}:{value}", {"tool": tool, "record": result})
        else:
            collect(tool, value, into)


def merge(held: dict[str, Json], new: dict[str, Json]) -> dict[str, Json]:
    """The graph's reducer for records: the agents' records together, by the same rule."""
    merged = dict(held)
    for source, record in new.items():
        _keep(merged, source, record)
    return merged


def _keep(into: dict[str, Json], source: str, record: Json) -> None:
    home = HOME[source.split(":", 1)[0]]
    held = into.get(source)
    if held is None or (held["tool"] != home and record["tool"] == home):
        into[source] = record


def check(dispute: Json, records: Mapping[str, Json], requirements: Sequence[str]) -> Json:
    """The rules' reading of the records: {requirements: [{name, met, sources}], messages,
    against: [{fact, sources}], usable}. Usable means a requirement is met or the customer
    wrote about the order."""
    view = _Records(dispute, records)
    found = [{"name": name, **CHECKS[name](view)} for name in requirements]
    messages = sorted(view.of("message"))
    return {
        "requirements": found,
        "messages": messages,
        "against": _against(view),
        "usable": any(r["met"] for r in found) or bool(messages),
    }


class _Records:
    """The records as the checks read them, with the dispute's order and charge."""

    def __init__(self, dispute: Json, records: Mapping[str, Json]):
        self.dispute, self.records = dispute, records
        order = records.get(f"order:{dispute.get('order_id')}")
        self.order: Json = order["record"] if order and order["tool"] == "get_order" else {}
        charge = records.get(f"charge:{dispute.get('charge_id')}")
        self.charge: Json = charge["record"] if charge and charge["tool"] == "get_charge" else {}

    def of(self, kind: str) -> dict[str, Json]:
        """Source -> record, for one kind of source."""
        prefix = f"{kind}:"
        return {s: r["record"] for s, r in self.records.items() if s.startswith(prefix)}

    def on_order(self, kind: str) -> dict[str, Json]:
        """Records of the dispute's order: its refunds, returns, tracking events, and proofs
        of delivery have ids that start with the order's id."""
        order_id = self.dispute.get("order_id", "")
        return {s: r for s, r in self.of(kind).items() if s.split(":", 1)[1].startswith(order_id)}

    def city(self) -> str | None:
        ships_to = self.order.get("ships_to")
        return _place(ships_to) if ships_to else None

    def delivered(self) -> dict[str, Json]:
        return {
            s: e for s, e in self.on_order("tracking").items() if e.get("status") == "delivered"
        }

    def other_charges(self) -> dict[str, Json]:
        """The other charges on the card, from the dispute's charge record: other ids, with
        an order id (summaries, not the charge itself)."""
        mine = self.dispute.get("charge_id")
        listed = self.charge.get("other_charges_same_card") or []
        return {
            f"charge:{c['charge_id']}": c
            for c in listed
            if isinstance(c, dict) and c.get("charge_id") and c["charge_id"] != mine
        }


def _met(sources: Sequence[str]) -> Json:
    return {"met": bool(sources), "sources": sorted(sources)}


def _delivered_in_city(r: _Records) -> Json:
    city = r.city()
    return _met([s for s, e in r.delivered().items() if city and _place(e.get("location")) == city])


def _proof_in_city(r: _Records) -> Json:
    city = r.city()
    pods = r.on_order("pod")
    return _met([s for s, p in pods.items() if city and _place(p.get("location")) == city])


def _refund_before_dispute(r: _Records) -> Json:
    opened = str(r.dispute.get("opened_on", ""))
    refunds = r.on_order("refund")
    return _met([s for s, f in refunds.items() if f.get("date") and str(f["date"]) < opened])


def _return_not_received(r: _Records) -> Json:
    returns = r.on_order("return")
    return _met([s for s, t in returns.items() if not t.get("received_on")])


def _delivered_no_return(r: _Records) -> Json:
    if r.on_order("return"):
        return _met([])
    return _met(sorted(r.delivered())[-1:])


def _same_card_history(r: _Records) -> Json:
    ip, charged_on = r.charge.get("ip_address"), str(r.charge.get("charged_on", ""))
    order_id = r.dispute.get("order_id")
    earlier = [
        s
        for s, c in r.other_charges().items()
        if not c.get("disputed")
        and c.get("order_id") != order_id
        and ip
        and c.get("ip_address") == ip
        and str(c.get("charged_on", "")) < charged_on
    ]
    return _met(earlier if len(earlier) >= 2 else [])


def _other_order_same_amount(r: _Records) -> Json:
    amount, order_id = r.charge.get("amount"), r.dispute.get("order_id")
    return _met(
        [
            s
            for s, c in r.other_charges().items()
            if amount and c.get("amount") == amount and c.get("order_id") != order_id
        ]
    )


CHECKS = {
    "delivered_in_city": _delivered_in_city,
    "proof_of_delivery_in_city": _proof_in_city,
    "refund_before_dispute": _refund_before_dispute,
    "return_not_received": _return_not_received,
    "delivered_no_return": _delivered_no_return,
    "same_card_history": _same_card_history,
    "other_order_same_amount": _other_order_same_amount,
}


def _against(r: _Records) -> list[Json]:
    """Facts the records show against the store, for the assessor to weigh."""
    facts = []
    city = r.city()
    for source, event in sorted(r.delivered().items()):
        place = _place(event.get("location"))
        if city and place and place != city:
            facts.append(
                {
                    "fact": f"delivered in {event['location']}, not the order's city",
                    "sources": [source],
                }
            )
    events = r.on_order("tracking")
    if events and not r.delivered():
        facts.append(
            {"fact": "the carrier's tracking shows no delivery", "sources": sorted(events)}
        )
    refunded = bool(r.on_order("refund"))
    for source, item in sorted(r.on_order("return").items()):
        if item.get("received_on") and not refunded:
            facts.append({"fact": "a return was received and not refunded", "sources": [source]})
    source = f"charge:{r.dispute.get('charge_id')}"
    failed = [c for c in ("address_check", "cvc_check") if r.charge.get(c) == "fail"]
    if failed:
        names = " and ".join(c.replace("_", " ") for c in failed)
        facts.append({"fact": f"the charge's {names} failed", "sources": [source]})
    order_id = r.dispute.get("order_id")
    for other, c in sorted(r.other_charges().items()):
        if c.get("order_id") == order_id and c.get("amount") == r.charge.get("amount"):
            facts.append(
                {"fact": "the same order was charged again for the same amount", "sources": [other]}
            )
    return facts


def _place(location: Any) -> str:
    return " ".join(str(location or "").lower().split())
