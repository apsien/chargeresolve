"""Opens new disputes at the simulated processor, now, for trying intake and a dispute's
workflow: each a copy of the scenario's first seeded dispute, on the same charge and order (so
the agents find the same evidence, and the issuer decides by the same planted rule), with the
next id, opened now, and due after --due-in (21 days by default, as seeded). One per
--scenario given (delivered if none); --to-try opens the five that make aws-up opens for a
demo's visitors (TO_TRY), unless as many opened in the last day still wait. The console's
sample disputes open one each through the processor's API (main.py), at most SAMPLE_LIMIT at
a time (DESIGN.md section 6.2). The disputes to try and the samples copy the first seeded
dispute within the scenario's AMOUNTS, as the merchant's policy needs.

uv run python -m chargeresolve_processor.open [--scenario delivered ...] [--to-try] [--due-in 10m]
(make open-dispute [SCENARIO=delivered] [DUE_IN=10m])
"""

import argparse
import re
from datetime import UTC, datetime, timedelta

from sqlalchemy import Connection, create_engine, func, insert, select

from chargeresolve_processor import schema
from chargeresolve_processor.seed import EVIDENCE_DAYS, MERCHANT, SCENARIOS
from chargeresolve_processor.settings import Settings

UNITS = {"m": "minutes", "h": "hours", "d": "days"}
# For a demo's visitors, one per reason code (make aws-up): four wait for an analyst (a
# fraud dispute, a fight over $300, and two accepts), and one the policy submits on its own.
TO_TRY = (
    "delivered",
    "return_not_received",
    "reported_damaged",
    "same_card_history",
    "charged_twice",
)
# At most this many of the merchant's disputes opened in the last day still need a response:
# the five above, and three more from the console's button.
SAMPLE_LIMIT = 8
RECENT = timedelta(days=1)
# The amounts, in cents, the disputes to try and the samples are copied within, so Larkfield
# Outdoor's policy (config/merchants/larkfield-outdoor/policy.yaml) decides them the same
# whatever the seed: it submits a passed fight of $50 to $300 without a person, and asks an
# analyst over $300. The seed's amounts change with the time of day it ran; at each half hour
# of a day, it had a dispute within each range.
AMOUNTS: dict[str, tuple[int, int | None]] = {
    "delivered": (5_000, 30_000),
    "return_not_received": (30_001, None),
    "refunded_before_dispute": (30_001, None),
}


def due_in(text: str) -> timedelta:
    """10m, 2h, or 3d."""
    match = re.fullmatch(r"(\d+)([mhd])", text)
    if match is None:
        raise argparse.ArgumentTypeError(f"{text!r}: a number and m, h, or d (10m, 2h, 3d)")
    return timedelta(**{UNITS[match[2]]: int(match[1])})


def open_dispute(
    conn: Connection, scenario: str, due: timedelta, now: datetime, by_amount: bool = False
) -> str:
    """A new dispute copied from the scenario's first seeded one (by_amount: the first within
    the scenario's AMOUNTS, if it has any); returns its id."""
    d, p = schema.disputes, schema.planted
    query = (
        select(d, p.c.rule, p.c.facts)
        .join(p, p.c.dispute_id == d.c.id)
        .where(d.c.merchant == MERCHANT, p.c.scenario == scenario)
        .order_by(d.c.id)
        .limit(1)
    )
    low, high = AMOUNTS.get(scenario, (None, None)) if by_amount else (None, None)
    if low is not None:
        query = query.where(d.c.amount_cents >= low)
    if high is not None:
        query = query.where(d.c.amount_cents <= high)
    source = conn.execute(query).first()
    if source is None and (low, high) != (None, None):
        raise LookupError(
            f"No seeded dispute of the scenario {scenario!r} within {_dollars(low, high)}"
        )
    if source is None:
        raise LookupError(f"No seeded dispute of the scenario {scenario!r}: run make seed")
    ids = conn.scalars(select(d.c.id).where(d.c.merchant == MERCHANT)).all()
    dispute_id = f"dp_{max(int(i.removeprefix('dp_')) for i in ids) + 1:04d}"
    conn.execute(
        insert(d).values(
            id=dispute_id,
            merchant=MERCHANT,
            charge_id=source.charge_id,
            order_id=source.order_id,
            amount_cents=source.amount_cents,
            currency=source.currency,
            reason_code=source.reason_code,
            status="needs_response",
            closed_by=None,
            created_at=now,
            evidence_due_by=now + due,
            decided_at=None,
        )
    )
    conn.execute(
        insert(p).values(
            dispute_id=dispute_id, scenario=scenario, rule=source.rule, facts=source.facts
        )
    )
    return dispute_id


def _dollars(low: int | None, high: int | None) -> str:
    if high is None:
        return f"${(low or 0) / 100:,.2f} or more"
    return f"${(low or 0) / 100:,.2f} to ${high / 100:,.2f}"


def awaiting_recent(conn: Connection, now: datetime) -> int:
    """The merchant's disputes opened in the last day that still need a response."""
    d = schema.disputes
    return (
        conn.scalar(
            select(func.count()).where(
                d.c.merchant == MERCHANT,
                d.c.status == "needs_response",
                d.c.created_at > now - RECENT,
            )
        )
        or 0
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--scenario", choices=sorted(SCENARIOS), action="append")
    parser.add_argument("--to-try", action="store_true", help="the five of TO_TRY")
    parser.add_argument("--due-in", type=due_in, default=timedelta(days=EVIDENCE_DAYS))
    args = parser.parse_args()
    now = datetime.now(UTC)
    engine = create_engine(Settings().database_url)
    try:
        with engine.begin() as conn:
            # Each deploy runs aws-up: the disputes to try are opened once, not again while
            # they still wait.
            if args.to_try and awaiting_recent(conn, now) >= len(TO_TRY):
                print(f"The disputes to try are open already for {MERCHANT}")
                return
            to_try = [(s, True) for s in TO_TRY] if args.to_try else []
            asked = [(s, False) for s in args.scenario or ([] if args.to_try else ["delivered"])]
            opened = [
                (s, open_dispute(conn, s, args.due_in, now, by_amount))
                for s, by_amount in to_try + asked
            ]
    except LookupError as exc:
        raise SystemExit(str(exc)) from None
    finally:
        engine.dispose()
    due = (now + args.due_in).astimezone().strftime("%Y-%m-%d %H:%M")
    for scenario, dispute_id in opened:
        reason_code = SCENARIOS[scenario][0]
        print(f"Opened {dispute_id} for {MERCHANT} ({scenario}, {reason_code}), due {due}")


if __name__ == "__main__":
    main()
