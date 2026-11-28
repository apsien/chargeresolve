"""Opens one new dispute at the simulated processor, now, for trying intake and a dispute's
workflow: a copy of the scenario's first seeded dispute, on the same charge and order (so the
agents find the same evidence, and the issuer decides by the same planted rule), with the
next id, opened now, and due after --due-in (21 days by default, as seeded).

uv run python -m chargeresolve_processor.open [--scenario delivered] [--due-in 10m]
(make open-dispute [SCENARIO=delivered] [DUE_IN=10m])
"""

import argparse
import re
from datetime import UTC, datetime, timedelta

from sqlalchemy import Connection, create_engine, insert, select

from chargeresolve_processor import schema
from chargeresolve_processor.seed import EVIDENCE_DAYS, MERCHANT, SCENARIOS
from chargeresolve_processor.settings import Settings

UNITS = {"m": "minutes", "h": "hours", "d": "days"}


def due_in(text: str) -> timedelta:
    """10m, 2h, or 3d."""
    match = re.fullmatch(r"(\d+)([mhd])", text)
    if match is None:
        raise argparse.ArgumentTypeError(f"{text!r}: a number and m, h, or d (10m, 2h, 3d)")
    return timedelta(**{UNITS[match[2]]: int(match[1])})


def open_dispute(conn: Connection, scenario: str, due: timedelta, now: datetime) -> str:
    """A new dispute copied from the scenario's first seeded one; returns its id."""
    d, p = schema.disputes, schema.planted
    source = conn.execute(
        select(d, p.c.rule, p.c.facts)
        .join(p, p.c.dispute_id == d.c.id)
        .where(d.c.merchant == MERCHANT, p.c.scenario == scenario)
        .order_by(d.c.id)
        .limit(1)
    ).first()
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


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--scenario", choices=sorted(SCENARIOS), default="delivered")
    parser.add_argument("--due-in", type=due_in, default=timedelta(days=EVIDENCE_DAYS))
    args = parser.parse_args()
    now = datetime.now(UTC)
    engine = create_engine(Settings().database_url)
    try:
        with engine.begin() as conn:
            dispute_id = open_dispute(conn, args.scenario, args.due_in, now)
    except LookupError as exc:
        raise SystemExit(str(exc)) from None
    finally:
        engine.dispose()
    due = (now + args.due_in).astimezone().strftime("%Y-%m-%d %H:%M")
    reason_code = SCENARIOS[args.scenario][0]
    print(f"Opened {dispute_id} for {MERCHANT} ({args.scenario}, {reason_code}), due {due}")


if __name__ == "__main__":
    main()
