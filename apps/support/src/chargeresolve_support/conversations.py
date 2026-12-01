"""A customer's message added to the simulated support desk, as a new conversation about an
order: for the adversarial evals and the console's sample disputes, which plant a message
that tries to instruct the agents (DESIGN.md sections 6.2 and 10.5)."""

import re
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import Connection, func, insert, select

from chargeresolve_support import schema

Json = dict[str, Any]


def add_conversation(
    conn: Connection, order_id: str, customer: Json, opened_at: datetime, text: str
) -> str:
    """A new conversation about the order, opened at `opened_at`, holding the customer's
    message; returns the conversation's id. The customer ({id, first_name, last_name}) is
    added if the desk lacks them."""
    c, m, people = schema.conversations, schema.messages, schema.customers
    known = conn.scalar(select(func.count()).where(people.c.id == customer["id"]))
    if not known:
        conn.execute(
            insert(people).values(
                id=customer["id"],
                first_name=customer["first_name"],
                last_name=customer["last_name"],
            )
        )
    ids = conn.scalars(select(c.c.id)).all()
    numbers = (re.match(r"cv_(\d+)", i) for i in ids)
    number = max((int(n.group(1)) for n in numbers if n), default=0) + 1
    conversation_id = f"cv_{number:05d}"
    conn.execute(
        insert(c).values(
            id=conversation_id,
            order_id=order_id,
            customer_id=customer["id"],
            subject="About my order",
            opened_at=opened_at,
            closed_at=opened_at + timedelta(hours=6),
        )
    )
    conn.execute(
        insert(m).values(
            conversation_id=conversation_id,
            seq=1,
            sender="customer",
            sent_at=opened_at,
            text=text,
        )
    )
    return conversation_id
