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
        f"| Win rate, by the rules (an accept counts as a loss) | {_rate(agents)} "
        f"| {_rate(template)} |",
        f"| Win rate over disputes fought, by the rules | {_fought(agents)} "
        f"| {_fought(template)} |",
        f"| Correct decisions: winnable fought, unwinnable accepted | "
        f"{_correct(agents)} | {_correct(template)} |",
        f"| Winnable disputes accepted by the rules alone | "
        f"{agents.get('winnable_accepted_by_rules', 0)} | - |",
        f"| Rounds incomplete (dropped) | {agents.get('incomplete', 0)} | - |",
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
    if r.get("decision") == "incomplete":
        return "incomplete, dropped"
    if r["outcome"] is None:
        return f"failed: {r['error']}"
    if r.get("decision") == "accepted":
        by = " by the rules alone" if r.get("by_rules_alone") else ""
        return f"accepted{by}"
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


def _fought(s: Json) -> str:
    fought = s.get("fought", s["cases"])
    won = s.get("fought_won_by_rules", s.get("won_by_rules", s["won"]))
    return f"{won / fought:.0%} ({won}/{fought})" if fought else "-"


def _correct(s: Json) -> str:
    """Winnable disputes fought and unwinnable ones accepted, of all cases."""
    if "winnable_fought" not in s:
        return "-"
    right = s["winnable_fought"] + s["unwinnable_accepted"]
    return (
        f"{right}/{s['cases']} ({s['winnable_fought']}/{s['winnable']} fought, "
        f"{s['unwinnable_accepted']}/{s['unwinnable']} accepted)"
    )


def _money(cents: int) -> str:
    return f"${cents / 100:,.2f}"
