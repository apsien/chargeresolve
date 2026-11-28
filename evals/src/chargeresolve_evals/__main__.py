"""Runs the dispute evals against the running gateway, store, and processor (make evals).

For the agents, then again for the template: seed afresh (the store's and processor's data,
and ChargeResolve's runs), then for each case run the round and follow its recommendation:
approve the draft of a fight, accept an accept, and drop an incomplete round. Then read the
issuer's decision on the first round's submission, by its rules and after its noise, from the
processor's records (which only the evals read), whether or not its review time has passed
and whatever round follows. An accepted dispute is lost. The template fights every dispute.
Prints the report and writes it to evals/reports/; with --write-baseline the run also
becomes evals/baselines/disputes.json.

Model calls cost about $0.075 a case for the agents (20 cases, about $1.50): the assessor
on top of the rounds; the template makes none.
"""

import argparse
import asyncio
import os
import socket
import subprocess
import time
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import create_engine, func, select
from sqlalchemy.ext.asyncio import create_async_engine

import chargeresolve_telemetry as telemetry
from chargeresolve_agents.reset import reset
from chargeresolve_agents.settings import Settings
from chargeresolve_agents.wiring import Wired, wired
from chargeresolve_db.models import Metering
from chargeresolve_evals import template
from chargeresolve_evals.checks import (
    Case,
    Result,
    Seeded,
    facts_found,
    load_cases,
    resolve,
)
from chargeresolve_evals.report import render, results_json, write
from chargeresolve_processor import schema as processor_schema
from chargeresolve_processor.seed import seed_all
from chargeresolve_processor.settings import Settings as ProcessorSettings

AT_ONCE = 3  # cases run together
COLLECTOR = ("localhost", 4328)


async def _seeded(cases: list[Case], settings: Settings) -> dict[str, Seeded]:
    _, seeded = seed_all()
    await reset(settings)
    return {case.id: resolve(case, seeded.disputes, seeded.planted) for case in cases}


async def _agents(w: Wired, case: Case, s: Seeded) -> Result:
    result = Result(case.id, s.dispute_id, s.reason_code, s.amount_cents, s.winnable, s.facts)
    started = time.monotonic()
    try:
        view = await w.rounds.start_round(s.dispute_id)
        assessment = view.state.get("assessment") or {}
        recommendation = assessment.get("recommendation")
        action = {"fight": "approve", "accept": "accept"}.get(recommendation or "", "drop")
        result.decision = {"approve": "fought", "accept": "accepted"}.get(action, "incomplete")
        result.by_rules_alone = assessment.get("by") == "rules"
        decided = await w.rounds.resume_round(view.thread_id, action, by="evals")  # type: ignore[arg-type]
    except Exception as exc:
        result.error = repr(exc)[:300]
        result.facts = facts_found(s.facts, [])
        return result
    result.seconds = time.monotonic() - started
    evidence = decided.state.get("evidence", [])
    result.facts = facts_found(s.facts, evidence)
    result.dropped = len(view.state.get("dropped", []))
    result.sent_back = max(view.state.get("drafts", 1) - 1, 0)
    result.fixes_open = fixes_open(view.state)
    result.outcome = decided.outcome  # an accept's; a submission's is read after (add_decisions)
    if decided.status == "failed":
        result.error = str(decided.state.get("submission"))
    return result


def fixes_open(state: dict[str, Any]) -> bool:
    """A draft reached approval with the reviewer's fixes left; a round with no draft (an
    accept, or an incomplete round) has nothing to fix."""
    return bool(state.get("draft")) and not state.get("review", {}).get("ok", False)


async def _template(w: Wired, case: Case, s: Seeded) -> Result:
    result = Result(case.id, s.dispute_id, s.reason_code, s.amount_cents, s.winnable, s.facts)
    try:
        await template.respond(w.systems.store, w.systems.processor, s.dispute_id, s.order_id)
    except Exception as exc:
        result.error = repr(exc)[:300]
    return result


async def run(write_baseline: bool) -> None:
    settings = Settings()
    cases = load_cases()
    started = datetime.now(UTC)
    gate = asyncio.Semaphore(AT_ONCE)
    seeded = await _seeded(cases, settings)
    async with wired(settings) as w:

        async def one(case: Case) -> Result:
            async with gate:
                return await _agents(w, case, seeded[case.id])

        agents = list(await asyncio.gather(*(one(c) for c in cases)))
        add_decisions(agents)
        for r in agents:
            print(
                f"agents   {r.case_id:<22} {r.dispute_id} {r.outcome or 'failed: ' + str(r.error)}"
            )
    seeded = await _seeded(cases, settings)
    async with wired(settings) as w:
        templated = [await _template(w, c, seeded[c.id]) for c in cases]
    add_decisions(templated)
    for r in templated:
        print(f"template {r.case_id:<22} {r.dispute_id} {r.outcome or 'failed: ' + str(r.error)}")

    results = results_json(
        {
            "started": started.isoformat(timespec="seconds"),
            "seconds": round((datetime.now(UTC) - started).total_seconds()),
            "git": _git(),
            "noise": ProcessorSettings().issuer_noise,
            "cost_usd": str(await _cost(settings, started)),
        },
        agents,
        templated,
    )
    folder = write(results, write_baseline)
    print()
    print(render(results, None))
    print(f"Written to {folder}" + (" and the baseline" if write_baseline else ""))


def add_decisions(results: list[Result], database_url: str | None = None) -> None:
    """Each submitted case's issuer's decision on its first round, by the rules and after
    the noise, from the processor's records."""
    s = processor_schema.submissions
    engine = create_engine(database_url or ProcessorSettings().database_url)
    try:
        with engine.connect() as conn:
            rows = conn.execute(
                select(s.c.dispute_id, s.c.decision_by_rules, s.c.decision).where(
                    s.c.dispute_id.in_([r.dispute_id for r in results]), s.c.round == 1
                )
            )
            decided = {dispute_id: (by_rules, decision) for dispute_id, by_rules, decision in rows}
    finally:
        engine.dispose()
    for r in results:
        if r.decision == "accepted" and r.outcome is not None:
            r.outcome_by_rules = "lost"  # accepted: no submission for the issuer to decide
        elif r.dispute_id in decided:
            r.outcome_by_rules, r.outcome = decided[r.dispute_id]


async def _cost(settings: Settings, since: datetime) -> Decimal:
    """What the run's model calls cost, from the gateway's metering."""
    engine = create_async_engine(settings.database_url)
    try:
        async with engine.connect() as conn:
            total = await conn.scalar(
                select(func.coalesce(func.sum(Metering.cost_usd), 0))
                .where(Metering.tenant_id == settings.merchant)
                .where(Metering.created_at >= since)
            )
    finally:
        await engine.dispose()
    return Decimal(total or 0)


def _git() -> str:
    def git(*args: str) -> str:
        return subprocess.run(["git", *args], capture_output=True, text=True).stdout.strip()

    sha = git("rev-parse", "--short", "HEAD") or "unknown"
    return sha + ("+dirty" if git("status", "--porcelain") else "")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--write-baseline", action="store_true")
    args = parser.parse_args()
    try:
        socket.create_connection(COLLECTOR, timeout=0.2).close()
        os.environ.setdefault(telemetry.ENDPOINT, f"http://{COLLECTOR[0]}:{COLLECTOR[1]}")
    except OSError:
        pass
    telemetry.setup("chargeresolve-evals")
    asyncio.run(run(args.write_baseline))


if __name__ == "__main__":
    main()
