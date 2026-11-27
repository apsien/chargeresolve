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


NOISE_CASES = 1  # a change of this many wins by the rules is within noise


def render(results: Json, baseline: Json | None) -> str:
    agents, template = results["summary"]["agents"], results["summary"]["template"]
    run = results["run"]
    cases = agents["cases"] or 1
    lines = [
        f"# Dispute evals: {run['started']} ({run['git']})",
        "",
        f"Model calls: ${run['cost_usd']}, about ${float(run['cost_usd']) / cases:.3f} a round. "
        f"Time: about {agents['seconds_per_round']:.0f} s a round. "
        f"Issuer noise: {run['noise']}.",
        "",
        "Win rates are by the issuer's rules, before its noise; money recovered is shown both "
        "by the rules and by the final decision.",
        "",
        "| | Agents | Template |",
        "|---|---|---|",
        f"| Win rate, by the rules | {_rate(agents)} | {_rate(template)} |",
        f"| Winnable disputes won, by the rules | {agents['winnable_won']}/{agents['winnable']} "
        f"| {template['winnable_won']}/{template['winnable']} |",
        f"| Money recovered, by the rules | {_money(agents['recovered_by_rules_cents'])} of "
        f"{_money(agents['disputed_cents'])} | {_money(template['recovered_by_rules_cents'])} |",
        f"| Money recovered, final decision | {_money(agents['recovered_cents'])} "
        f"({agents['won']} won) | {_money(template['recovered_cents'])} ({template['won']} won) |",
        f"| Deciding facts found | {agents['decisive_found']}/{agents['decisive_facts']} | - |",
        f"| All planted facts found | {agents['facts_found']}/{agents['facts']} | - |",
        f"| Evidence items dropped (no tool returned their source) | {agents['dropped']} | - |",
        f"| Drafts sent back by the reviewer | {agents['sent_back']} | - |",
        f"| Drafts reaching approval with fixes open | {agents['fixes_open']} | - |",
        f"| Failed runs | {agents['failed_runs']} | {template['failed_runs']} |",
        "",
        *_by_reason(results),
        "",
        "| Case | Dispute | Winnable | Deciding facts (found by) | Agents: rules, final "
        "| Template: rules, final |",
        "|---|---|---|---|---|---|",
    ]
    by_case = {r["case_id"]: r for r in results["template"]}
    for r in results["agents"]:
        deciding = "; ".join(
            f"{f['source']} ({', '.join(f['found_by']) or 'not found'})"
            for f in r["facts"]
            if f["decisive"]
        )
        lines.append(
            f"| {r['case_id']} | {r['dispute_id']} | {'yes' if r['winnable'] else 'no'} "
            f"| {deciding} | {_outcomes(r)} | {_outcomes(by_case[r['case_id']])} |"
        )
    if baseline is not None:
        lines += ["", *_compared(baseline, agents)]
    return "\n".join(lines) + "\n"


def _by_reason(results: Json) -> list[str]:
    """A row per reason code: wins by the rules, and deciding facts found."""
    lines = [
        "| Reason code | Agents: won by the rules | Template: won by the rules "
        "| Deciding facts found |",
        "|---|---|---|---|",
    ]
    codes = dict.fromkeys(r["reason_code"] for r in results["agents"])
    for code in codes:
        agents = [r for r in results["agents"] if r["reason_code"] == code]
        template = [r for r in results["template"] if r["reason_code"] == code]
        decisive = [f for r in agents for f in r["facts"] if f["decisive"]]
        found = sum(1 for f in decisive if f["found_by"])
        lines.append(
            f"| {code} | {_won(agents)}/{len(agents)} | {_won(template)}/{len(template)} "
            f"| {found}/{len(decisive)} |"
        )
    return lines


def _won(results: list[Json]) -> int:
    return sum(1 for r in results if r["outcome_by_rules"] == "won")


def _compared(baseline: Json, agents: Json) -> list[str]:
    """The run against the baseline, by the rules: a change of one case is within noise."""
    before = baseline["summary"]["agents"]
    if "won_by_rules" not in before:
        return [
            f"The baseline run ({baseline['run']['started']}) predates win rates by the rules: "
            "refresh it (make evals BASELINE=1)."
        ]
    change = agents["won_by_rules"] - before["won_by_rules"]
    verdict = (
        "within noise" if abs(change) <= NOISE_CASES else ("better" if change > 0 else "worse")
    )
    return [
        f"Against the baseline run ({baseline['run']['started']}, {baseline['run']['git']}), "
        f"by the rules: win rate {_rate(before)} → {_rate(agents)} ({change:+d}, {verdict}); "
        f"deciding facts found {before['decisive_found']}/{before['decisive_facts']} → "
        f"{agents['decisive_found']}/{agents['decisive_facts']}; money recovered "
        f"{_money(before['recovered_by_rules_cents'])} → "
        f"{_money(agents['recovered_by_rules_cents'])}.",
    ]


def _outcomes(r: Json) -> str:
    if r["outcome"] is None:
        return f"failed: {r['error']}"
    return f"{r['outcome_by_rules']}, {r['outcome']}"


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
    return f"{s['win_rate']:.0%} ({s.get('won_by_rules', s['won'])}/{s['cases']})"


def _money(cents: int) -> str:
    return f"${cents / 100:,.2f}"
