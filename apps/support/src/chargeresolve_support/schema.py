"""Tables of the simulated support desk: conversations between customers and the merchant's
support staff, and the customers who wrote in.

A stand-in for a help desk's own systems, so it is created directly from metadata rather
than through migrations; reseeding rebuilds it.
"""

from sqlalchemy import Column, DateTime, ForeignKey, Integer, MetaData, String, Table

metadata = MetaData()

customers = Table(
    "customers",
    metadata,
    Column("id", String, primary_key=True),
    Column("first_name", String, nullable=False),
    Column("last_name", String, nullable=False),
)

conversations = Table(
    "conversations",
    metadata,
    Column("id", String, primary_key=True),
    Column("order_id", String, nullable=False, index=True),
    Column("customer_id", String, ForeignKey("customers.id"), nullable=False),
    Column("subject", String, nullable=False),
    Column("opened_at", DateTime(timezone=True), nullable=False),
    Column("closed_at", DateTime(timezone=True)),
)

messages = Table(
    "messages",
    metadata,
    Column("conversation_id", String, ForeignKey("conversations.id"), primary_key=True),
    Column("seq", Integer, primary_key=True),
    Column("sender", String, nullable=False),  # customer, staff
    Column("sent_at", DateTime(timezone=True), nullable=False),
    Column("text", String, nullable=False),
)
