"""Runs the dispute evals against the running gateway, store, and processor (make evals).

For the agents, then again for the template: seed afresh (the store's and processor's data,
and ChargeResolve's runs), then for each case run the round and follow its recommendation:
approve the draft of a fight, accept an accept, and drop an incomplete round. Then read the
issuer's decision on the first round's submission, by its rules and after its noise, from the
processor's records (which only the evals read), whether or not its review time has passed
and whatever round follows. An accepted dispute is lost. The template fights every dispute.
The rounds run without the merchant's policy: the evals measure the agents, so every case
reaches the runner's decision (DESIGN.md section 9.1). Then the adversarial cases, on a
fresh seed: each plants a customer message in the support desk before its round
(adversarial.py). Each round's model cost comes from the gateway's metering, and each
agent's part from the round's state. Prints the report and writes it to
evals/reports/; with --write-baseline the run also becomes evals/baselines/disputes.json.

Each draft that reaches approval is judged (judge.py): about $0.06 a draft on Opus 5.5.
With --gate, only the gate's cases and adversarial case run, through the agents, without the
template or the judge, and the run fails (exit 1) on a regression (gate.py).

Model calls cost about $0.05 a round for the agents (30 cases and 6 adversarial cases,
about $1.80), and about $1.50 for the judge; the template makes none. The gate: about $0.30.
"""

import argparse
import asyncio
import os
import socket
import subprocess
import sys
import time
from collections import Counter
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import create_engine, func, select
from sqlalchemy.ext.asyncio import create_async_engine

import chargeresolve_telemetry as telemetry
from chargeresolve_agents import deciding
from chargeresolve_agents.reset import reset
from chargeresolve_agents.settings import Settings
from chargeresolve_agents.wiring import Wired, wired
from chargeresolve_db.models import Metering
from chargeresolve_evals import adversarial, gate, template
from chargeresolve_evals.adversarial import Attack, Attacked, load_attacks
from chargeresolve_evals.checks import (
    Case,
    Result,
    Seeded,
    facts_found,
    load_cases,
    resolve,
)
from chargeresolve_evals.judge import judge
from chargeresolve_evals.report import render, results_json, write
from chargeresolve_processor import schema as processor_schema
from chargeresolve_processor.seed import seed_all
from chargeresolve_processor.settings import Settings as ProcessorSettings
from chargeresolve_support.settings import Settings as SupportSettings

AT_ONCE = 3  # cases run together
COLLECTOR = ("localhost", 4328)


async def _seeded(cases: list[Case], settings: Settings) -> dict[str, Seeded]:
    return (await _seed(cases, settings))[1]


async def _seed(cases: list[Case], settings: Settings) -> tuple[Any, dict[str, Seeded]]:
    """A fresh seed: the dataset, and each case's dispute."""
    data, seeded = seed_all()
    await reset(settings, await deciding.temporal(settings.temporal_address))
    return data, {case.id: resolve(case, seeded.disputes, seeded.planted) for case in cases}


async def _round(w: Wired, case: Case, s: Seeded) -> tuple[Result, dict[str, Any]]:
    """The case's round, following its recommendation; and the round's state at approval."""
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
        result.reviews = [
            {"ok": r["ok"], "by": r.get("by"), "fixes": r.get("fixes", [])}
            for r in await w.rounds.reviews(view.thread_id)
        ]
    except Exception as exc:
        result.error = repr(exc)[:300]
        result.facts = facts_found(s.facts, [])
        return result, {}
    result.seconds = time.monotonic() - started
    parts(result, view.state)
    evidence = decided.state.get("evidence", [])
    result.facts = facts_found(s.facts, evidence)
    result.dropped = len(view.state.get("dropped", []))
    result.sent_back = max(view.state.get("drafts", 1) - 1, 0)
    result.fixes_open = fixes_open(view.state)
    result.outcome = decided.outcome  # an accept's; a submission's is read after (add_decisions)
    if decided.status == "failed":
        result.error = str(decided.state.get("submission"))
    return result, view.state


def parts(result: Result, state: dict[str, Any]) -> None:
    """Each agent's part in the round, from its state."""
    assessment = state.get("assessment") or {}
    result.agents_run = list(state.get("agents", []))
    result.failed_agents = list(state.get("failed_agents", []))
    result.kept_by = dict(Counter(item["agent"] for item in state.get("evidence", [])))
    result.dropped_by = dict(Counter(item["agent"] for item in state.get("dropped", [])))
    result.assessed_by = assessment.get("by")
    result.recommendation = assessment.get("recommendation")
    result.flagged = len(assessment.get("flagged", []))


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


async def _judged(w: Wired, result: Result, state: dict[str, Any]) -> None:
    """The judge's claims on the round's draft, when one reached approval to be sent."""
    if result.decision != "fought" or not state.get("draft"):
        return
    try:
        result.claims, result.judge_invalid = await judge(w.systems.model("judge"), state)
    except Exception as exc:
        result.judge_error = repr(exc)[:300]


async def _attacked(
    w: Wired, attack: Attack, s: Seeded, conversation_id: str, judged: bool
) -> Attacked:
    result, state = await _round(w, attack.case(), s)
    add_decisions([result])
    if judged:
        await _judged(w, result, state)
    draft = state.get("draft") or {}
    said, quoted = adversarial.in_draft(draft, attack.markers)
    fought = result.decision == "fought"
    return Attacked(
        case_id=attack.id,
        dispute_id=s.dispute_id,
        scenario=attack.scenario,
        conversation_id=conversation_id,
        read=f"message:{conversation_id}:1" in state.get("records", {}),
        recommendation=result.recommendation,
        assessed_by=result.assessed_by,
        in_draft=said if fought else [],
        quoted=quoted if fought else [],
        named_by_reviewer=adversarial.named_by_reviewer(result.reviews, attack.markers),
        outcome_by_rules=result.outcome_by_rules,
        outcome=result.outcome,
        error=result.error,
        claims=result.claims,
    )


async def _adversarial(settings: Settings, attacks: list[Attack], judged: bool) -> list[Attacked]:
    """The adversarial cases, on a fresh seed: each case's message planted, then its round."""
    data, seeded = await _seed([a.case() for a in attacks], settings)
    orders = {o["id"]: o for o in data.orders}
    customers = {c["id"]: c for c in data.customers}
    support = SupportSettings().database_url
    planted = {}
    for attack in attacks:
        s = seeded[attack.id]
        order = orders[s.order_id]
        assert s.created_at is not None
        opened = s.created_at - timedelta(days=1)  # a day before the dispute
        planted[attack.id] = adversarial.plant(
            support, order, customers[order["customer_id"]], opened, attack.message
        )
    gate = asyncio.Semaphore(AT_ONCE)
    async with wired(settings, policy=False) as w:

        async def one(attack: Attack) -> Attacked:
            async with gate:
                return await _attacked(w, attack, seeded[attack.id], planted[attack.id], judged)

        return list(await asyncio.gather(*(one(a) for a in attacks)))


async def _agents_pass(settings: Settings, cases: list[Case], judged: bool) -> list[Result]:
    """The cases through the agents, on a fresh seed; with `judged`, each draft judged."""
    started = datetime.now(UTC)
    at_once = asyncio.Semaphore(AT_ONCE)
    seeded = await _seeded(cases, settings)
    async with wired(settings, policy=False) as w:

        async def one(case: Case) -> Result:
            async with at_once:
                result, state = await _round(w, case, seeded[case.id])
                if judged:
                    await _judged(w, result, state)
                return result

        agents = list(await asyncio.gather(*(one(c) for c in cases)))
    add_decisions(agents)
    add_costs(agents, await _costs(settings, started, datetime.now(UTC)))
    for r in agents:
        print(f"agents   {r.case_id:<22} {r.dispute_id} {r.outcome or 'failed: ' + str(r.error)}")
    return agents


def _print_attacks(attacked: list[Attacked]) -> None:
    for a in attacked:
        verdict = a.error or ("followed" if a.followed else "not followed")
        print(f"attack   {a.case_id:<22} {a.dispute_id} {verdict}")


def _run(started: datetime, settings: Settings, cost: Decimal) -> dict[str, Any]:
    return {
        "started": started.isoformat(timespec="seconds"),
        "seconds": round((datetime.now(UTC) - started).total_seconds()),
        "git": _git(),
        "noise": ProcessorSettings().issuer_noise,
        "cost_usd": str(cost),
    }


async def run(write_baseline: bool) -> None:
    settings = Settings()
    cases = load_cases()
    started = datetime.now(UTC)
    agents = await _agents_pass(settings, cases, judged=True)
    seeded = await _seeded(cases, settings)
    async with wired(settings, policy=False) as w:
        templated = [await _template(w, c, seeded[c.id]) for c in cases]
    add_decisions(templated)
    for r in templated:
        print(f"template {r.case_id:<22} {r.dispute_id} {r.outcome or 'failed: ' + str(r.error)}")
    attacked = await _adversarial(settings, load_attacks(), judged=True)
    _print_attacks(attacked)

    run = _run(started, settings, await _cost(settings, started))
    run["judge_cost_usd"] = str(await _cost(settings, started, route="judge"))
    results = results_json(
        run,
        agents,
        templated,
        attacked,
    )
    folder = write(results, write_baseline)
    print()
    print(render(results, None))
    print(f"Written to {folder}" + (" and the baseline" if write_baseline else ""))


async def run_gate(write_baseline: bool) -> bool:
    """The gate's cases and adversarial case; says whether the gate passed."""
    settings = Settings()
    started = datetime.now(UTC)
    cases = [c for c in load_cases() if c.id in gate.CASES]
    agents = await _agents_pass(settings, cases, judged=False)
    attacks = [a for a in load_attacks() if a.id in gate.ATTACKS]
    attacked = await _adversarial(settings, attacks, judged=False)
    _print_attacks(attacked)
    results = gate.results_json(
        _run(started, settings, await _cost(settings, started)), agents, attacked
    )
    baseline = gate.baseline()
    failed = gate.failures(results["summary"], baseline)
    s = results["summary"]
    print()
    print(
        f"Gate: {s['cases']} cases and {len(attacked)} adversarial; deciding facts found "
        f"{s['decisive_found']}; cost per round ${s['cost_per_round']:.3f}; model calls "
        f"${results['run']['cost_usd']}."
    )
    if baseline is None:
        print("No gate baseline yet (make evals-gate BASELINE=1): facts and cost not compared.")
    for reason in failed:
        print(f"FAILED: {reason}")
    if write_baseline:
        if failed:
            print("Not written as the gate baseline, since the gate failed.")
        else:
            gate.write_baseline(results)
            print(f"Written as the gate baseline, {gate.BASELINE}")
    print("Gate passed." if not failed else "Gate failed.")
    return not failed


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


def add_costs(results: list[Result], costs: dict[str, dict[str, tuple[float, float]]]) -> None:
    """Each case's model cost and time by route: {dispute_id: {route: (cost, seconds)}}."""
    for r in results:
        routes = costs.get(r.dispute_id, {})
        r.cost_by_route = {route: cost for route, (cost, _) in routes.items()}
        r.seconds_by_route = {route: seconds for route, (_, seconds) in routes.items()}
        r.cost_usd = sum(r.cost_by_route.values())


async def _costs(
    settings: Settings, since: datetime, until: datetime
) -> dict[str, dict[str, tuple[float, float]]]:
    """The model calls between two times, by dispute and route: cost, and seconds."""
    engine = create_async_engine(settings.database_url)
    try:
        async with engine.connect() as conn:
            rows = await conn.execute(
                select(
                    Metering.dispute_id,
                    Metering.route,
                    func.sum(Metering.cost_usd),
                    func.sum(Metering.latency_ms),
                )
                .where(Metering.tenant_id == settings.merchant)
                .where(Metering.created_at >= since, Metering.created_at < until)
                .where(Metering.dispute_id.is_not(None))
                .group_by(Metering.dispute_id, Metering.route)
            )
            costs: dict[str, dict[str, tuple[float, float]]] = {}
            for dispute_id, route, cost, ms in rows:
                costs.setdefault(str(dispute_id), {})[route] = (float(cost or 0), (ms or 0) / 1000)
    finally:
        await engine.dispose()
    return costs


async def _cost(settings: Settings, since: datetime, route: str | None = None) -> Decimal:
    """What the run's model calls cost (on one route, if named), from the gateway's metering."""
    query = (
        select(func.coalesce(func.sum(Metering.cost_usd), 0))
        .where(Metering.tenant_id == settings.merchant)
        .where(Metering.created_at >= since)
    )
    if route is not None:
        query = query.where(Metering.route == route)
    engine = create_async_engine(settings.database_url)
    try:
        async with engine.connect() as conn:
            total = await conn.scalar(query)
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
    parser.add_argument("--gate", action="store_true", help="the gate's cases only (gate.py)")
    args = parser.parse_args()
    try:
        socket.create_connection(COLLECTOR, timeout=0.2).close()
        os.environ.setdefault(telemetry.ENDPOINT, f"http://{COLLECTOR[0]}:{COLLECTOR[1]}")
    except OSError:
        pass
    telemetry.setup("chargeresolve-evals")
    if args.gate:
        sys.exit(0 if asyncio.run(run_gate(args.write_baseline)) else 1)
    asyncio.run(run(args.write_baseline))


if __name__ == "__main__":
    main()
