"""The carrier's data, built from the store's shipments by `make seed`
(chargeresolve_processor.seed), after the disputes' facts are planted, so a delivery moved to
another city is moved here too.

Some deliveries get a proof of delivery: a doorstep photo, and a signature where the seed
plants one (`signed`: shipment id -> who signed).
"""

import random
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import Engine

from chargeresolve_carrier import schema
from chargeresolve_store.generator import Dataset

Row = dict[str, Any]
PROOF_SHARE = 0.5  # deliveries with a proof of delivery, besides the signed ones
FILES = "https://tracking.carrier.example/pod"


@dataclass
class CarrierData:
    shipments: list[Row] = field(default_factory=list)
    tracking_events: list[Row] = field(default_factory=list)
    proofs_of_delivery: list[Row] = field(default_factory=list)


def build(data: Dataset, signed: Mapping[str, str], rng: random.Random) -> CarrierData:
    orders = {o["id"]: o for o in data.orders}
    events: dict[str, list[Row]] = {}
    for event in data.tracking_events:
        events.setdefault(event["fulfillment_id"], []).append(event)
    carrier = CarrierData()
    for f in data.fulfillments:
        number, address = f["tracking_number"], orders[f["order_id"]]["shipping_address"]
        shipment_events = sorted(events.get(f["id"], []), key=lambda e: e["seq"])
        carrier.shipments.append(
            {
                "tracking_number": number,
                "shipment_id": f["id"],
                "service": "Ground",
                "ship_to_city": f"{address['city']}, {address['region']}",
                "status": f["status"],
            }
        )
        carrier.tracking_events += [
            {
                "tracking_number": number,
                "seq": e["seq"],
                "event_id": f"{f['id']}:{e['seq']}",
                "occurred_at": e["occurred_at"],
                "status": e["status"],
                "location": e["location"],
                "description": e["description"],
            }
            for e in shipment_events
        ]
        delivered = [e for e in shipment_events if e["status"] == "delivered"]
        signer = signed.get(f["id"])
        if delivered and (signer or rng.random() < PROOF_SHARE):
            carrier.proofs_of_delivery.append(
                {
                    "tracking_number": number,
                    "delivered_at": delivered[-1]["occurred_at"],
                    "location": delivered[-1]["location"],
                    "signed_by": signer,
                    "signature_url": f"{FILES}/{number}/signature.png" if signer else None,
                    "photo_url": f"{FILES}/{number}/photo.jpg",
                    "document_url": f"{FILES}/{number}/proof-of-delivery.pdf",
                }
            )
    return carrier


def load(engine: Engine, carrier: CarrierData) -> None:
    schema.metadata.drop_all(engine)
    schema.metadata.create_all(engine)
    with engine.begin() as conn:
        for name in ("shipments", "tracking_events", "proofs_of_delivery"):
            rows = getattr(carrier, name)
            if rows:
                conn.execute(schema.metadata.tables[name].insert(), rows)
