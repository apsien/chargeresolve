"""Tables of the simulated payment processor. Amounts are integer cents.

A stand-in for a processor's own systems, so it is created directly from metadata rather
than through migrations; reseeding rebuilds it.
"""

from sqlalchemy import Column, DateTime, Integer, MetaData, String, Table, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB

metadata = MetaData()

charges = Table(
    "charges",
    metadata,
    Column("id", String, primary_key=True),
    Column("merchant", String, nullable=False, index=True),
    Column("order_id", String, nullable=False),
    Column("amount_cents", Integer, nullable=False),
    Column("refunded_cents", Integer, nullable=False),
    Column("currency", String, nullable=False),
    Column("card_brand", String, nullable=False),
    Column("card_last4", String, nullable=False),
    # The same card gives the same fingerprint on every charge; never a card number.
    Column("card_fingerprint", String, nullable=False, index=True),
    Column("address_check", String, nullable=False),  # pass, fail
    Column("cvc_check", String, nullable=False),  # pass, fail
    Column("ip_address", String, nullable=False),  # where the order was placed from
    Column("created_at", DateTime(timezone=True), nullable=False),
)

disputes = Table(
    "disputes",
    metadata,
    Column("id", String, primary_key=True),
    Column("merchant", String, nullable=False, index=True),
    Column("charge_id", String, nullable=False),
    Column("order_id", String, nullable=False),
    Column("amount_cents", Integer, nullable=False),
    Column("currency", String, nullable=False),
    Column("reason_code", String, nullable=False),
    # Stripe's statuses: needs_response; under_review once evidence is submitted; won or
    # lost once decided. A dispute accepted by the merchant, or left past its deadline, is
    # lost too, and closed_by says which: merchant, issuer, or deadline.
    Column("status", String, nullable=False),
    Column("closed_by", String),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("evidence_due_by", DateTime(timezone=True), nullable=False),
    Column("decided_at", DateTime(timezone=True)),
    # 1; 2 once a lost first round was reopened for another response (settings.py), with a
    # new evidence_due_by.
    Column("round", Integer, nullable=False, default=1),
)

# The evidence submitted for a dispute, once per round: the key and a hash of the evidence,
# so a repeated submission gets the first result and a different one is refused. Keys are
# unique per merchant. decision is the issuer's, made when submitted and shown once the
# issuer's review time has passed; decision_by_rules is before noise, for the evals.
submissions = Table(
    "submissions",
    metadata,
    Column("merchant", String, primary_key=True),
    Column("idempotency_key", String, primary_key=True),
    Column("dispute_id", String, nullable=False),
    Column("round", Integer, nullable=False, default=1),
    Column("evidence_hash", String, nullable=False),
    Column("evidence", JSONB, nullable=False),
    Column("decision_by_rules", String, nullable=False),
    Column("decision", String, nullable=False),
    Column("submitted_at", DateTime(timezone=True), nullable=False),
    UniqueConstraint("dispute_id", "round"),
)

# What decides each dispute, planted by the seed: read by the issuer and the evals, never
# returned by the processor's API or its MCP tools.
planted = Table(
    "planted",
    metadata,
    Column("dispute_id", String, primary_key=True),
    Column("scenario", String, nullable=False),
    Column("rule", JSONB, nullable=False),
    Column("facts", JSONB, nullable=False),
)

# Orders whose payments are at another processor: the store's orders the seed reserves for
# the Stripe merchant (larkfield-outdoor-stripe), paid in Stripe's test mode by
# `make stripe-seed`. The simulated processor has no charge for them and plants nothing on
# them; never returned by its API or its MCP tools.
reserved_orders = Table(
    "reserved_orders",
    metadata,
    Column("order_id", String, primary_key=True),
    Column("merchant", String, nullable=False),
)
