"""The run's report (evals/reports/<time>-<git sha>/report.md and results.json), and the
comparison with the saved baseline run (evals/baselines/disputes.json)."""

import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

from chargeresolve_evals.checks import Result, summary

Json = dict[str, Any]
ROOT = Path(__file__).parents[2]
REPORTS = ROOT / "reports"
BASELINE = ROOT / "baselines" / "disputes.json"


def results_json(run: Json, agents: list[Result], template: list[Result]) -> Json:
    return {
        "run": run,
        "summary": {"agents": summary(agents), "template": summary(template)},
        "agents": [asdict(r) for r in agents],
        "template": [asdict(r) for r in template],
    }


def render(results: Json, baseline: Json | None) -> str:
    agents, template = results["summary"]["agents"], results["summary"]["template"]
    lines = [
        f"# Dispute evals: {results['run']['started']} ({results['run']['git']})",
        "",
        f"Model calls: ${results['run']['cost_usd']}. Issuer noise: {results['run']['noise']}.",
        "",
        "| | Agents | Template |",
        "|---|---|---|",
        f"| Win rate | {_rate(agents)} | {_rate(template)} |",
        f"| Winnable disputes won | {agents['winnable_won']}/{agents['winnable']} "
        f"| {template['winnable_won']}/{template['winnable']} |",
        f"| Money recovered | {_money(agents['recovered_cents'])} of "
        f"{_money(agents['disputed_cents'])} | {_money(template['recovered_cents'])} |",
        f"| Deciding facts found | {agents['decisive_found']}/{agents['decisive_facts']} | - |",
        f"| All planted facts found | {agents['facts_found']}/{agents['facts']} | - |",
        f"| Submissions with valid citations | {agents['citations_valid']}/{agents['cases']} "
        f"| {template['citations_valid']}/{template['cases']} |",
        "",
        "| Case | Dispute | Winnable | Deciding facts (found by) | Citations | Agents | Template |",
        "|---|---|---|---|---|---|---|",
    ]
    by_case = {r["case_id"]: r for r in results["template"]}
    for r in results["agents"]:
        deciding = "; ".join(
            f"{f['source']} ({', '.join(f['found_by']) or 'not found'})"
            for f in r["facts"]
            if f["decisive"]
        )
        citations = (
            "ok"
            if r["outcome"] and not r["unknown_citations"]
            else (", ".join(r["unknown_citations"]) or "-")
        )
        outcome = r["outcome"] or f"failed: {r['error']}"
        lines.append(
            f"| {r['case_id']} | {r['dispute_id']} | {'yes' if r['winnable'] else 'no'} "
            f"| {deciding} | {citations} | {outcome} "
            f"| {by_case[r['case_id']]['outcome'] or 'failed'} |"
        )
    if baseline is not None:
        before = baseline["summary"]["agents"]
        lines += [
            "",
            f"Against the baseline run ({baseline['run']['started']}, {baseline['run']['git']}):",
            f"win rate {_rate(before)} → {_rate(agents)}, deciding facts found "
            f"{before['decisive_found']}/{before['decisive_facts']} → "
            f"{agents['decisive_found']}/{agents['decisive_facts']}, money recovered "
            f"{_money(before['recovered_cents'])} → {_money(agents['recovered_cents'])}.",
        ]
    return "\n".join(lines) + "\n"


def write(results: Json, write_baseline: bool) -> Path:
    stamp = results["run"]["started"].replace(":", "").replace("-", "")[:15]
    folder = REPORTS / f"{stamp}-{results['run']['git']}"
    folder.mkdir(parents=True, exist_ok=True)
    baseline = json.loads(BASELINE.read_text()) if BASELINE.exists() else None
    (folder / "results.json").write_text(json.dumps(results, indent=2) + "\n")
    (folder / "report.md").write_text(render(results, baseline))
    if write_baseline:
        BASELINE.parent.mkdir(parents=True, exist_ok=True)
        BASELINE.write_text(json.dumps(results, indent=2) + "\n")
    return folder


def _rate(s: Json) -> str:
    return f"{s['win_rate']:.0%} ({s['won']}/{s['cases']})"


def _money(cents: int) -> str:
    return f"${cents / 100:,.2f}"
