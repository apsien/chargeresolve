"""Stripe's disputes and charges in the processor's shapes (the MCP tools' Backend), and
answering a dispute through Stripe's API.

- Statuses map to Stripe's main four: needs_response, under_review, won, lost.
- Our idempotency key, when the evidence was submitted, and that the merchant accepted the
  dispute are kept in the dispute's metadata, since Stripe has no field for them and keeps
  idempotency keys only about a day. A submission made outside ChargeResolve shows from
  Stripe's evidence details (submission_count), without a key.
- The order is the charge's metadata order_id, set by `make stripe-seed`.
- A charge has no IP address in Stripe; the other charges on its card come from Stripe's
  search by the card's fingerprint.
- Evidence: text fields go as text. customer_communication and refund_policy are files in
  Stripe, so they go as PDFs, as do the shipping records cited (shipping_documentation) and
  an index of every field with its sources (uncategorized_file).
"""

import hashlib
import json
from collections.abc import Awaitable
from datetime import UTC, datetime
from typing import Any, TypeVar

from chargeresolve_processor.mcp_server import Refusal
from chargeresolve_processor.models import REASONS
from chargeresolve_stripe import pdf
from chargeresolve_stripe.stripe_api import NotFound, StripeApi, StripeFailed

Json = dict[str, Any]
T = TypeVar("T")

TEXT_LIMIT = 150_000  # Stripe: "the combined character count of all fields"
STATUSES = {
    "warning_needs_response": "needs_response",
    "needs_response": "needs_response",
    "warning_under_review": "under_review",
    "under_review": "under_review",
    "appeal_needs_response": "under_review",
    "appeal_under_review": "under_review",
    "won": "won",
    "lost": "lost",
    "warning_closed": "lost",
}  # any other status (e.g. prevented) is shown as Stripe gives it
FILE_FIELDS = {
    "customer_communication": "Communication with the customer",
    "refund_policy": "Refund policy",
}
SHIPPING_FIELDS = (
    "shipping_carrier",
    "shipping_tracking_number",
    "shipping_date",
    "shipping_address",
)


class StripeBackend:
    def __init__(self, api: StripeApi, merchant: str):
        self._api, self._merchant = api, merchant

    async def list_disputes(self, merchant: str, created_since: str | None) -> list[Json]:
        self._check(merchant)
        gte = int(datetime.fromisoformat(created_since).timestamp()) if created_since else None
        listed = await self._stripe(self._api.list_disputes(gte))
        return sorted((_dispute(d) for d in listed), key=lambda d: (d["created_at"], d["id"]))

    async def get_dispute(self, merchant: str, dispute_id: str) -> Json:
        self._check(merchant)
        return _dispute(await self._stripe(self._api.get_dispute(dispute_id)))

    async def get_charge(self, merchant: str, charge_id: str) -> Json:
        self._check(merchant)
        charge = await self._stripe(self._api.get_charge(charge_id))
        card = (charge.get("payment_method_details") or {}).get("card") or {}
        others: list[Json] = []
        if card.get("fingerprint"):
            try:
                found = await self._api.charges_by_card(card["fingerprint"])
            except StripeFailed:
                found = []  # search isn't available everywhere: no other charges shown
            others = [
                {**_charge(c), "disputed": bool(c.get("disputed"))}
                for c in found
                if c["id"] != charge_id
            ]
        return {**_charge(charge), "other_charges_same_card": others}

    async def submit_evidence(
        self, merchant: str, dispute_id: str, evidence: Json, key: str, sources: Json
    ) -> Json:
        self._check(merchant)
        dispute = await self._stripe(self._api.get_dispute(dispute_id))
        meta = dispute.get("metadata") or {}
        digest = _digest(evidence)
        if meta.get("idempotency_key") == key:
            if meta.get("evidence_hash") != digest:
                raise Refusal("idempotency_key_reused", "This key was used for different evidence.")
            return _dispute(dispute)
        details = dispute.get("evidence_details") or {}
        if meta.get("idempotency_key") or details.get("submission_count"):
            raise Refusal("already_submitted", "Evidence was already submitted.")
        shown = _dispute(dispute)
        if shown["status"] != "needs_response":
            raise Refusal("not_open", f"The dispute is {shown['status']}.")
        if datetime.fromisoformat(shown["evidence_due_by"]) < datetime.now(UTC):
            raise Refusal("deadline_passed", "The deadline for evidence has passed.")
        if not evidence:
            raise Refusal("invalid_request", "The evidence has no fields.")
        length = sum(len(f["text"]) for f in evidence.values())
        if length > TEXT_LIMIT:
            raise Refusal(
                "too_long",
                f"The fields' text is {length:,} characters; Stripe takes {TEXT_LIMIT:,}.",
            )
        fields = await self._evidence(dispute, shown, evidence, sources)
        params = {
            "evidence": fields,
            "metadata": {
                "idempotency_key": key,
                "evidence_hash": digest,
                "submitted_at": datetime.now(UTC).isoformat(timespec="seconds"),
            },
            "submit": True,
        }
        return _dispute(await self._stripe(self._api.update_dispute(dispute_id, params, key)))

    async def accept_dispute(self, merchant: str, dispute_id: str) -> Json:
        self._check(merchant)
        dispute = await self._stripe(self._api.get_dispute(dispute_id))
        shown = _dispute(dispute)
        if shown["closed_by"] == "merchant":
            return shown
        if shown["status"] != "needs_response":
            raise Refusal("not_open", f"The dispute is {shown['status']}.")
        closed = await self._stripe(self._api.close_dispute(dispute_id))
        try:  # Stripe has no field for it; without it, accepting is read from the evidence
            params = {"metadata": {"closed_by": "merchant"}, "submit": False}
            closed = await self._api.update_dispute(dispute_id, params, f"{dispute_id}:accepted")
        except StripeFailed:
            pass
        return _dispute(closed)

    async def _evidence(self, dispute: Json, shown: Json, evidence: Json, sources: Json) -> Json:
        """Stripe's evidence fields: text as text, the file fields and documents as PDFs."""
        fields: Json = {}
        subtitle = (
            f"Dispute {shown['id']} ({shown['reason_code']}), charge {shown['charge_id']}, "
            f"order {shown['order_id'] or '-'}"
        )
        for name, field in evidence.items():
            if name in FILE_FIELDS:
                section = pdf.Section(FILE_FIELDS[name], field["text"], _cited(field, sources))
                document = pdf.render(FILE_FIELDS[name], subtitle, [section])
                fields[name] = await self._upload(f"{name}.pdf", document)
            elif name == "duplicate_charge_id":
                fields[name] = _charge_id(field)
            else:
                fields[name] = field["text"]
        shipping = [
            (label, link)
            for f in evidence.values()
            for label, link in _cited(f, sources, kinds=("tracking", "pod"))
        ]
        if shipping:
            texts = [evidence[n]["text"] for n in SHIPPING_FIELDS if n in evidence]
            section = pdf.Section("Delivery", "\n".join(texts), list(dict.fromkeys(shipping)))
            document = pdf.render("Shipping and delivery", subtitle, [section])
            fields["shipping_documentation"] = await self._upload("shipping.pdf", document)
        index = [
            pdf.Section(name.replace("_", " ").capitalize(), f["text"], _cited(f, sources))
            for name, f in evidence.items()
        ]
        document = pdf.render("The response and its records", subtitle, index)
        fields["uncategorized_file"] = await self._upload("records.pdf", document)
        return fields

    async def _upload(self, name: str, document: bytes) -> str:
        return await self._stripe(self._api.upload(name, document))

    def _check(self, merchant: str) -> None:
        if merchant != self._merchant:
            raise Refusal("not_found", f"No Stripe account for {merchant}.")

    @staticmethod
    async def _stripe(call: Awaitable[T]) -> T:
        try:
            return await call
        except NotFound as exc:
            raise Refusal("not_found", str(exc)) from None
        except StripeFailed as exc:
            raise Refusal("unavailable", f"Stripe couldn't answer: {exc}") from None


def _dispute(d: Json) -> Json:
    charge = d.get("charge") if isinstance(d.get("charge"), dict) else {}
    charge_id = charge.get("id") if charge else str(d.get("charge") or "")
    details = d.get("evidence_details") or {}
    meta = d.get("metadata") or {}
    status = str(STATUSES.get(d["status"], d["status"]))
    due = details.get("due_by") or d["created"]
    submitted = None
    if meta.get("idempotency_key"):
        submitted = {
            "idempotency_key": meta["idempotency_key"],
            "submitted_at": meta.get("submitted_at"),
        }
    elif details.get("submission_count"):
        submitted = {"idempotency_key": None, "submitted_at": None}
    return {
        "id": d["id"],
        "status": status,
        "closed_by": _closed_by(status, meta, details, due),
        "submission": submitted,
        "reason_code": d["reason"],
        "reason": REASONS.get(d["reason"], d["reason"].replace("_", " ")),
        "amount_cents": d["amount"],
        "charge_id": charge_id,
        "order_id": str((charge.get("metadata") or {}).get("order_id", "")) if charge else "",
        "created_at": _time(d["created"]),
        "evidence_due_by": _time(due),
        "decided_at": None,  # Stripe doesn't say when the issuer decided
    }


def _closed_by(status: str, meta: Json, details: Json, due: int) -> str | None:
    if status not in ("won", "lost"):
        return None
    if meta.get("closed_by") == "merchant":
        return "merchant"
    if details.get("submission_count"):
        return "issuer"
    # Lost with no evidence: past the deadline, or accepted (closed) before it.
    return "deadline" if due <= datetime.now(UTC).timestamp() else "merchant"


def _charge(c: Json) -> Json:
    card = (c.get("payment_method_details") or {}).get("card") or {}
    checks = card.get("checks") or {}
    return {
        "id": c["id"],
        "order_id": str((c.get("metadata") or {}).get("order_id", "")),
        "amount_cents": c["amount"],
        "refunded_cents": c.get("amount_refunded", 0),
        "created_at": _time(c["created"]),
        "card_brand": card.get("brand") or "",
        "card_last4": card.get("last4") or "",
        "card_fingerprint": card.get("fingerprint") or "",
        "address_check": checks.get("address_line1_check")
        or checks.get("address_postal_code_check")
        or "unchecked",
        "cvc_check": checks.get("cvc_check") or "unchecked",
        "ip_address": None,  # not on Stripe's charges
    }


def _cited(
    field: Json, sources: Json, kinds: tuple[str, ...] | None = None
) -> list[tuple[str, str | None]]:
    cited = []
    for source in field.get("sources", []):
        if kinds is not None and source.split(":", 1)[0] not in kinds:
            continue
        label = sources.get(source) or {}
        cited.append((str(label.get("label") or source), label.get("document_url")))
    return cited


def _charge_id(field: Json) -> str:
    """Stripe takes the other charge's id: the charge the field cites, else its text."""
    for source in field.get("sources", []):
        if source.startswith("charge:"):
            return str(source).removeprefix("charge:")
    return str(field["text"]).strip()


def _digest(evidence: Json) -> str:
    return hashlib.sha256(json.dumps(evidence, sort_keys=True).encode()).hexdigest()[:32]


def _time(seconds: int) -> str:
    return datetime.fromtimestamp(seconds, UTC).isoformat()
