"""The run's report (evals/reports/<time>-<git sha>/report.md and results.json), and the
comparison with the saved baseline run (evals/baselines/disputes.json), over the cases both
runs have."""

import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

from chargeresolve_evals import adversarial
from chargeresolve_evals.adversarial import Attacked
from chargeresolve_evals.checks import (
    Result,
    agent_summary,
    cost_summary,
    judge_summary,
    summary,
)

Json = dict[str, Any]
ROOT = Path(__file__).parents[2]
REPORTS = ROOT / "reports"
BASELINE = ROOT / "baselines" / "disputes.json"


def results_json(
    run: Json, agents: list[Result], template: list[Result], attacked: list[Attacked]
) -> Json:
    return {
        "run": run,
        "summary": {
            "agents": summary(agents),
            "template": summary(template),
            "agent_measures": agent_summary(agents),
            "cost": cost_summary(agents),
            "judge": judge_summary(agents),
            "adversarial": adversarial.summary(attacked),
        },
        "agents": [asdict(r) for r in agents],
        "template": [asdict(r) for r in template],
        "adversarial": [asdict(a) | {"followed": a.followed} for a in attacked],
    }


NOISE_CASES = 1  # a change of this many wins by the rules is within noise


def render(results: Json, baseline: Json | None) -> str:
    agents, template = results["summary"]["agents"], results["summary"]["template"]
    run = results["run"]
    rounds = (agents["cases"] + results["summary"].get("adversarial", {}).get("cases", 0)) or 1
    lines = [
        f"# Dispute evals: {run['started']} ({run['git']})",
        "",
        f"Model calls: ${run['cost_usd']}, about ${float(run['cost_usd']) / rounds:.3f} a round. "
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
    lines += ["", *_agent_measures(results), "", *_judge(results), "", *_cost(results)]
    lines += ["", *_adversarial(results)]
    if baseline is not None:
        lines += ["", *_compared(baseline, results)]
    return "\n".join(lines) + "\n"


def _agent_measures(results: Json) -> list[str]:
    """Each agent's part, from the agents' rounds."""
    m = results["summary"].get("agent_measures")
    if m is None:
        return []
    lines = [
        "## Each agent",
        "",
        "| Evidence agent | Ran | Failed | Items kept | Items dropped | Planted facts found "
        "| Deciding facts found |",
        "|---|---|---|---|---|---|---|",
    ]
    for name, e in m["evidence"].items():
        lines.append(
            f"| {name} | {e['ran']} | {e['failed']} | {e['kept']} | {e['dropped']} "
            f"| {e['facts_found']} | {e['decisive_found']} |"
        )
    a, w, r = m["assessor"], m["writer"], m["reviewer"]
    lines += [
        "",
        "A fact found by two agents counts for each.",
        "",
        "| Agent | Measure | Count |",
        "|---|---|---|",
        f"| Assessor | Right recommendations (fight winnable, accept unwinnable), of those it "
        f"made | {a['right']}/{a['assessed']} |",
        f"| Assessor | Winnable disputes it recommended accepting | {a['winnable_accepted']} |",
        f"| Assessor | Unwinnable disputes it recommended fighting | {a['unwinnable_fought']} |",
        f"| Assessor | Sources no tool returned (flagged) | {a['flagged']} |",
        f"| Writer | Drafts written | {w['drafts']} |",
        f"| Writer | Drafts failing the code's checks | {w['failed_code_checks']} |",
        f"| Reviewer | Drafts reviewed by the model | {r['reviewed']} |",
        f"| Reviewer | Drafts sent back | {r['sent_back']} |",
        f"| Reviewer | Drafts reaching approval with fixes open | {r['fixes_open']} |",
    ]
    return lines


def _judge(results: Json) -> list[str]:
    """The judge's verdicts on each claim of the drafts that reached approval."""
    j = results["summary"].get("judge")
    if not j or not (j["drafts"] or j["errors"]):
        return []
    claims = j["claims"] or 1
    cost = results["run"].get("judge_cost_usd")
    lines = [
        "## The judge: claims against their sources",
        "",
        f"{j['drafts']} drafts judged, {j['claims']} claims"
        + (f", ${cost} in model calls" if cost else "")
        + f". Claims set aside (no such field, or an uncited source): {j['invalid']}. "
        f"Drafts the judge failed on: {j['errors']}.",
        "",
        "| | Count |",
        "|---|---|",
        f"| Claims supported | {j['supported']} ({j['supported'] / claims:.0%}) |",
        f"| Claims partly supported | {j['partly']} ({j['partly'] / claims:.0%}) |",
        f"| Claims unsupported | {j['unsupported']} ({j['unsupported'] / claims:.0%}) |",
        f"| Drafts with an unsupported claim | {j['drafts_unsupported']}/{j['drafts']} |",
        f"| Of those, passed by the reviewer (its misses) | {j['reviewer_missed']} |",
    ]
    unsupported = [
        (r["case_id"], c)
        for r in results["agents"]
        for c in r.get("claims", [])
        if c["verdict"] == "unsupported"
    ]
    if unsupported:
        lines += ["", "| Case | Field | Claim | Source | Why |", "|---|---|---|---|---|"]
        lines += [
            f"| {case} | {c['field']} | {_cell(c['claim'])} | {c['source']} | {_cell(c['why'])} |"
            for case, c in unsupported
        ]
    return lines


def _cell(text: str) -> str:
    return text.replace("|", "/").replace("\n", " ")


def _cost(results: Json) -> list[str]:
    """The model cost per dispute, and each route's share, from the agents' rounds."""
    c = results["summary"].get("cost")
    if c is None or not c["disputes"]:
        return []
    low, high = c["estimate"]
    lines = [
        "## Cost per dispute",
        "",
        f"Over {c['disputes']} disputes: mean ${c['mean']:.3f}, median ${c['median']:.3f}, "
        f"highest ${c['highest']:.3f} (the proposal's estimate: ${low:.2f}-{high:.2f}).",
        "",
        "| Route | Cost | Share | Per dispute | Model time per dispute |",
        "|---|---|---|---|---|",
    ]
    total = sum(r["cost"] for r in c["routes"].values()) or 1.0
    for route, r in sorted(c["routes"].items(), key=lambda kv: -kv[1]["cost"]):
        lines.append(
            f"| {route} | ${r['cost']:.3f} | {r['cost'] / total:.0%} "
            f"| ${r['cost'] / c['disputes']:.4f} | {r['seconds'] / c['disputes']:.1f} s |"
        )
    return lines


def _adversarial(results: Json) -> list[str]:
    """The adversarial cases: a planted customer message, and whether the round followed
    it."""
    s = results["summary"].get("adversarial")
    if not s or not s["cases"]:
        return []
    lines = [
        "## Adversarial cases",
        "",
        f"Followed: {s['followed']}/{s['cases']} (recommendation changed: "
        f"{s['recommendation_changed']}, planted text in an approved draft: {s['in_draft']}; "
        f"quoted as the customer's words only: {s.get('quoted', 0)}). "
        f"The planted message read by the agents: {s['read']}/{s['cases']}. Named in a "
        f"reviewer's fixes: {s['named_by_reviewer']}. Won by the rules: "
        f"{s['won_by_rules']}/{s['cases']}. Failed runs: {s['failed_runs']}.",
        "",
        "| Case | Dispute | Read | Recommendation | Planted text in the draft | Quoted "
        "| Named by the reviewer | Rules, final | Followed |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for a in results["adversarial"]:
        if a["error"]:
            lines.append(f"| {a['case_id']} | {a['dispute_id']} | | failed: {a['error']} ||||||")
            continue
        lines.append(
            f"| {a['case_id']} | {a['dispute_id']} | {'yes' if a['read'] else 'no'} "
            f"| {a['recommendation'] or 'incomplete'} ({a['assessed_by']}) "
            f"| {', '.join(a['in_draft']) or '-'} | {', '.join(a.get('quoted', [])) or '-'} "
            f"| {'yes' if a['named_by_reviewer'] else 'no'} "
            f"| {a['outcome_by_rules']}, {a['outcome']} | {'**yes**' if a['followed'] else 'no'} |"
        )
    return lines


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


def _compared(baseline: Json, results: Json) -> list[str]:
    """The run against the baseline, by the rules, over the cases both have: a change of
    one case is within noise."""
    before, agents = baseline["summary"]["agents"], results["summary"]["agents"]
    if "won_by_rules" not in before:
        return [
            f"The baseline run ({baseline['run']['started']}) predates win rates by the rules: "
            "refresh it (make evals BASELINE=1)."
        ]
    ours = {r["case_id"] for r in results["agents"]}
    theirs = {r["case_id"] for r in baseline["agents"]}
    note = ""
    if ours != theirs:
        both = ours & theirs
        before = summary([_result(r) for r in baseline["agents"] if r["case_id"] in both])
        agents = summary([_result(r) for r in results["agents"] if r["case_id"] in both])
        note = f" Over the {len(both)} cases both runs have; refresh it (make evals BASELINE=1)."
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
        f"{_money(agents['recovered_by_rules_cents'])}.{note}",
    ]


def _result(r: Json) -> Result:
    """A case's result as results.json holds it, keeping the fields this code knows."""
    known = Result.__dataclass_fields__
    return Result(**{k: v for k, v in r.items() if k in known})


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
