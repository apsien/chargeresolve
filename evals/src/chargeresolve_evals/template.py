"""The template response the agents are measured against: what a store sends without
looking into the dispute. It fills uncategorized_text and the order's basic fields from the
order alone, citing the order, and is the same whatever the reason code."""

from typing import Any

from chargeresolve_agents.tools import ToolCaller

Json = dict[str, Any]


def template_evidence(order: Json) -> Json:
    source = [f"order:{order['order_id']}"]
    items = ", ".join(f"{item['quantity']} x {item['name']}" for item in order["items"])
    evidence: Json = {
        "product_description": {"text": items, "sources": source},
        "uncategorized_text": {
            "text": (
                f"Order {order['order_id']} was placed on {order['placed_at']} for "
                f"{order['total']} and is {order['status']}. The customer received what they "
                "ordered, as described."
            ),
            "sources": source,
        },
    }
    shipment = next(iter(order["shipments"]), None)
    if shipment is not None:
        evidence["shipping_carrier"] = {"text": shipment["carrier"], "sources": source}
        if shipment["shipped_at"]:
            evidence["shipping_date"] = {"text": shipment["shipped_at"], "sources": source}
    return evidence


async def respond(store: ToolCaller, processor: ToolCaller, dispute_id: str, order_id: str) -> str:
    """Submits the template for the dispute; returns its status (under_review until the
    issuer has decided: the decision is read from the processor's records)."""
    order = await store.call("get_order", {"order_id": order_id})
    result = await processor.call(
        "submit_evidence",
        {
            "dispute_id": dispute_id,
            "evidence": template_evidence(order),
            "idempotency_key": f"{dispute_id}:template",
        },
    )
    return str(result["status"])
