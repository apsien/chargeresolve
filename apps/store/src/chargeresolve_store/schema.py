"""Tables of the simulated store. Amounts are integer cents.

This is a stand-in for a merchant's own systems, so it is created directly from metadata
rather than through migrations; reseeding rebuilds it.
"""

from sqlalchemy import (
    ARRAY,
    Boolean,
    Column,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    MetaData,
    String,
    Table,
)
from sqlalchemy.dialects.postgresql import JSONB

metadata = MetaData()

products = Table(
    "products",
    metadata,
    Column("sku", String, primary_key=True),
    Column("store", String, nullable=False, index=True),
    Column("name", String, nullable=False),
    Column("description", String, nullable=False),
    Column("category", String, nullable=False),
    Column("price_cents", Integer, nullable=False),
    Column("final_sale", Boolean, nullable=False),
    Column("warranty_months", Integer, nullable=False),
)

# The store's policies (returns, refunds, shipping), as the customer saw them at checkout.
policies = Table(
    "policies",
    metadata,
    Column("store", String, primary_key=True),
    Column("name", String, primary_key=True),
    Column("version", String, nullable=False),
    Column("text", String, nullable=False),
    Column("effective_from", Date, nullable=False),
)

customers = Table(
    "customers",
    metadata,
    Column("id", String, primary_key=True),
    Column("store", String, nullable=False, index=True),
    Column("email", String, nullable=False),
    Column("first_name", String, nullable=False),
    Column("last_name", String, nullable=False),
    Column("phone", String),
    Column("address", JSONB),
    Column("created_at", DateTime(timezone=True), nullable=False),
)

orders = Table(
    "orders",
    metadata,
    Column("id", String, primary_key=True),
    Column("store", String, nullable=False, index=True),
    Column("customer_id", String, ForeignKey("customers.id"), nullable=False, index=True),
    Column("status", String, nullable=False),
    Column("placed_at", DateTime(timezone=True), nullable=False),
    Column("subtotal_cents", Integer, nullable=False),
    Column("shipping_cents", Integer, nullable=False),
    Column("tax_cents", Integer, nullable=False),
    Column("total_cents", Integer, nullable=False),
    Column("shipping_address", JSONB, nullable=False),
    Column("cancelled_at", DateTime(timezone=True)),
)

order_lines = Table(
    "order_lines",
    metadata,
    Column("order_id", String, ForeignKey("orders.id"), primary_key=True),
    Column("line_no", Integer, primary_key=True),
    Column("sku", String, ForeignKey("products.sku"), nullable=False),
    Column("quantity", Integer, nullable=False),
    Column("unit_price_cents", Integer, nullable=False),
)

# The policies each customer accepted at checkout.
order_policies = Table(
    "order_policies",
    metadata,
    Column("order_id", String, ForeignKey("orders.id"), primary_key=True),
    Column("policy", String, primary_key=True),
    Column("version", String, nullable=False),
    Column("accepted_at", DateTime(timezone=True), nullable=False),
)

fulfillments = Table(
    "fulfillments",
    metadata,
    Column("id", String, primary_key=True),
    Column("order_id", String, ForeignKey("orders.id"), nullable=False, index=True),
    Column("carrier", String, nullable=False),
    Column("tracking_number", String, nullable=False),
    Column("status", String, nullable=False),
    Column("skus", ARRAY(String), nullable=False),
    Column("shipped_at", DateTime(timezone=True)),
    Column("estimated_delivery", Date),
    Column("delivered_at", DateTime(timezone=True)),
)

tracking_events = Table(
    "tracking_events",
    metadata,
    Column("fulfillment_id", String, ForeignKey("fulfillments.id"), primary_key=True),
    Column("seq", Integer, primary_key=True),
    Column("occurred_at", DateTime(timezone=True), nullable=False),
    Column("status", String, nullable=False),
    Column("location", String),
    Column("description", String, nullable=False),
)

refunds = Table(
    "refunds",
    metadata,
    Column("id", String, primary_key=True),
    Column("order_id", String, ForeignKey("orders.id"), nullable=False, index=True),
    Column("amount_cents", Integer, nullable=False),
    Column("reason", String, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
)

returns = Table(
    "returns",
    metadata,
    Column("id", String, primary_key=True),
    Column("order_id", String, ForeignKey("orders.id"), nullable=False, index=True),
    Column("skus", ARRAY(String), nullable=False),
    Column("reason", String, nullable=False),
    Column("status", String, nullable=False),
    Column("return_shipping_cents", Integer, nullable=False),
    Column("label_url", String, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    # When the warehouse received the returned items; none while they are on their way.
    Column("received_at", DateTime(timezone=True)),
)
