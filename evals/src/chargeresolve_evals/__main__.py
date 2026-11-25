"""Runs the dispute evals against the running gateway, store, and processor (make evals).

For the agents, then again for the template: seed afresh (the store's and processor's data,
and ChargeResolve's runs), then for each case run the round, approve the draft
automatically, submit, and read the issuer's decision. Prints the report and writes it to
evals/reports/; with --write-baseline the run also becomes evals/baselines/disputes.json.

Model calls cost about $0.05 a case for the agents; the template makes none.
"""

import argparse
import asyncio
import os
import socket
import subprocess
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import func, select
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
    unknown_citations,
)
from chargeresolve_evals.report import render, results_json, write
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
    try:
        view = await w.rounds.start_round(s.dispute_id)
        decided = await w.rounds.resume_round(view.thread_id, "approve")
    except Exception as exc:
        result.error = repr(exc)[:300]
        result.facts = facts_found(s.facts, [])
        return result
    evidence = decided.state.get("evidence", [])
    result.facts = facts_found(s.facts, evidence)
    result.unknown_citations = unknown_citations(decided.state.get("draft", {}), evidence)
    result.outcome = decided.outcome
    if decided.outcome is None:
        result.error = str(decided.state.get("submission"))
    return result


async def _template(w: Wired, case: Case, s: Seeded) -> Result:
    result = Result(case.id, s.dispute_id, s.reason_code, s.amount_cents, s.winnable, s.facts)
    try:
        result.outcome = await template.respond(
            w.systems.store, w.systems.processor, s.dispute_id, s.order_id
        )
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
        for r in agents:
            print(
                f"agents   {r.case_id:<22} {r.dispute_id} {r.outcome or 'failed: ' + str(r.error)}"
            )
    seeded = await _seeded(cases, settings)
    async with wired(settings) as w:
        templated = [await _template(w, c, seeded[c.id]) for c in cases]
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
