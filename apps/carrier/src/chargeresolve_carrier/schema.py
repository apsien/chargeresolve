"""Tables of the simulated carrier: what its tracking service knows about each shipment.

A stand-in for a carrier's own systems, so it is created directly from metadata rather than
through migrations; reseeding rebuilds it.
"""

from sqlalchemy import Column, DateTime, Integer, MetaData, String, Table

metadata = MetaData()

shipments = Table(
    "shipments",
    metadata,
    Column("tracking_number", String, primary_key=True),
    Column("shipment_id", String, nullable=False),  # the store's id for the shipment
    Column("service", String, nullable=False),
    Column("ship_to_city", String, nullable=False),
    Column("status", String, nullable=False),
)

tracking_events = Table(
    "tracking_events",
    metadata,
    Column("tracking_number", String, primary_key=True),
    Column("seq", Integer, primary_key=True),
    Column("event_id", String, nullable=False),  # <shipment_id>:<seq>, as in the store
    Column("occurred_at", DateTime(timezone=True), nullable=False),
    Column("status", String, nullable=False),
    Column("location", String),
    Column("description", String, nullable=False),
)

proofs_of_delivery = Table(
    "proofs_of_delivery",
    metadata,
    Column("tracking_number", String, primary_key=True),
    Column("delivered_at", DateTime(timezone=True), nullable=False),
    Column("location", String, nullable=False),
    Column("signed_by", String),  # none when the package was left without a signature
    Column("signature_url", String),
    Column("photo_url", String, nullable=False),
    Column("document_url", String, nullable=False),
)
