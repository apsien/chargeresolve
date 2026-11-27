"""What the processor's API and MCP server share: the reason codes and the evidence fields."""

from pydantic import BaseModel, ConfigDict, Field

REASONS = {
    "product_not_received": "The customer says they didn't receive the order.",
    "credit_not_processed": "The customer says a refund or credit they were promised wasn't given.",
    "product_unacceptable": (
        "The customer says the order was damaged, defective, or not as described."
    ),
    "fraudulent": "The cardholder says they didn't make or authorize the purchase.",
    "duplicate": "The customer says they were charged more than once for the same purchase.",
}


class EvidenceField(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=20_000)
    # The sources this text rests on, as the agents cite them: "order:LO-100123",
    # "tracking:LO-100123-F1:6", "refund:LO-100123-R1", "return:LO-100123-RT1", "charge:ch_...",
    # "pod:LO-100123-F1", "message:cv_00042:1", "policy:returns", "product:LO-TNT-0101".
    sources: list[str] = Field(default=[], max_length=50)


class Evidence(BaseModel):
    """The evidence fields a response can fill; each is optional."""

    model_config = ConfigDict(extra="forbid")

    product_description: EvidenceField | None = None
    customer_communication: EvidenceField | None = None
    shipping_carrier: EvidenceField | None = None
    shipping_tracking_number: EvidenceField | None = None
    shipping_date: EvidenceField | None = None
    shipping_address: EvidenceField | None = None
    refund_policy: EvidenceField | None = None
    refund_policy_disclosure: EvidenceField | None = None
    refund_refusal_explanation: EvidenceField | None = None
    billing_address: EvidenceField | None = None
    customer_name: EvidenceField | None = None
    customer_email_address: EvidenceField | None = None
    duplicate_charge_id: EvidenceField | None = None
    duplicate_charge_explanation: EvidenceField | None = None
    uncategorized_text: EvidenceField | None = None
