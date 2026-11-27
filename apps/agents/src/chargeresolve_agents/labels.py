"""What each cited source is, for a reader: made from the round's records and sent with the
submission (submit_evidence's `sources`), so a processor that renders documents shows
"Tracking event 4: 2026-11-12, delivered, Portland, OR", not `tracking:LO-100123-F1:4`."""

from collections.abc import Iterable, Mapping
from typing import Any

Json = dict[str, Any]
MESSAGE_CHARS = 160  # of a message's text, in its label


def labels(cited: Iterable[str], records: Mapping[str, Json]) -> dict[str, Json]:
    """Source id -> {label, document_url}, for each cited source; a source with no record
    is labelled by its id."""
    found: dict[str, Json] = {}
    for source in sorted(set(cited)):
        record = (records.get(source) or {}).get("record") or {}
        label, document = _label(source, record)
        found[source] = {"label": label[:300], "document_url": document}
    return found


def _label(source: str, r: Json) -> tuple[str, str | None]:
    kind, _, key = source.partition(":")
    if not r:
        return source, None
    if kind == "tracking":
        seq = key.rsplit(":", 1)[-1]
        where = f", {r['location']}" if r.get("location") else ""
        return f"Tracking event {seq}: {_day(r.get('date'))}, {r.get('status')}{where}", None
    if kind == "pod":
        signed = f", signed by {r['signed_by']}" if r.get("signed_by") else ", no signature"
        return (
            f"Proof of delivery: delivered {_day(r.get('delivered_at'))} at "
            f"{r.get('location')}{signed}",
            r.get("document_url"),
        )
    if kind == "order":
        return f"Order {key}: placed {_day(r.get('placed_at'))}, total {r.get('total')}", None
    if kind == "refund":
        return f"Refund {key}: {r.get('amount')} on {r.get('date')}", None
    if kind == "return":
        received = f", received {r['received_on']}" if r.get("received_on") else ""
        return f"Return {key}: {r.get('status')}{received}", None
    if kind == "charge":
        return f"Charge {key}: {r.get('amount')} on {r.get('charged_on')}", None
    if kind == "message":
        text = " ".join(str(r.get("text", "")).split())
        if len(text) > MESSAGE_CHARS:
            text = text[: MESSAGE_CHARS - 1] + "…"
        return f'Message from the {r.get("sender")}, {_day(r.get("sent_at"))}: "{text}"', None
    if kind == "policy":
        return f"The store's {key} policy, version {r.get('version')}", None
    if kind == "product":
        return f"Product {key}: {r.get('name')}", None
    return source, None


def _day(value: Any) -> str:
    return str(value or "")[:10]
