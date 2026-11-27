"""The analyst's command line for the sample merchant's disputes.

chargeresolve poll                            records the disputes the merchant's processor
                                              opened since the last poll
chargeresolve disputes                        polls, then lists the merchant's recorded
                                              disputes, their deadlines, and their latest
                                              runs; settles unfinished runs
chargeresolve run <dispute_id>                runs a new round to approval: shows the
                                              recommendation (fight or accept), and the
                                              draft on fight
chargeresolve decide <dispute_id> approve     submits the draft awaiting approval
chargeresolve decide <dispute_id> edit --file <fields.json>
                                              changes fields, then submits; the file maps
                                              field names to {"text", "sources"}
chargeresolve decide <dispute_id> accept      accepts the dispute at the processor: it is
                                              lost, and can't be undone
chargeresolve decide <dispute_id> fight       when there is no draft (accept recommended,
                                              or the round incomplete): writes one and
                                              shows it for approval
chargeresolve decide <dispute_id> drop        drops it; a later run starts afresh

decide also takes --by <name> (who decided; the login name by default) and --reason "..."
(optional, in a few words). After the deadline, only drop is accepted.

Every command takes --merchant <id> (before the command) for a merchant other than the
default, larkfield-outdoor: e.g. larkfield-outdoor-stripe, whose processor is Stripe.

Traces go to the local OpenTelemetry collector when it is running (port 4328), as for the
services `make run-*` starts.
"""

import argparse
import asyncio
import getpass
import json
import os
import socket
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import chargeresolve_telemetry as telemetry
from chargeresolve_adapters.mcp import ToolRefused
from chargeresolve_agents import intake
from chargeresolve_agents.rounds import RoundRefused, RunView, deadline
from chargeresolve_agents.settings import Settings
from chargeresolve_agents.wiring import Wired, wired
from chargeresolve_domain.errors import ModelRefused, UpstreamError

COLLECTOR = ("localhost", 4328)
Json = dict[str, Any]


async def poll(w: Wired, merchant: str) -> intake.Polled:
    polled = await intake.poll(w.engine, w.systems.processor, merchant, w.processor)
    since = f" since {polled.since.isoformat(timespec='seconds')}" if polled.since else ""
    print(f"Polled {w.processor} for {merchant}{since}: {len(polled.new)} new")
    for d in polled.new:
        print(f"  {d['dispute_id']}  {d['reason_code']}  {d['amount']}, opened {d['opened_on']}")
    return polled


async def disputes(w: Wired, merchant: str) -> None:
    await poll(w, merchant)
    live = {
        d["dispute_id"]: d
        for d in (await w.systems.processor.call("list_disputes", {}))["disputes"]
    }
    width = max([len(r["dispute_id"]) for r in await intake.recorded(w.engine, merchant)] + [9])
    print(
        f"\n{'dispute':<{width}} {'reason':<22} {'amount':>10} {'status':<15} "
        f"{'deadline':<17} {'left':>7}  latest run"
    )
    settled: list[str] = []
    for row in await intake.recorded(w.engine, merchant):
        d = live.get(row["dispute_id"]) or await w.systems.processor.call(
            "get_dispute", {"dispute_id": row["dispute_id"]}
        )
        if await w.rounds.latest(d["dispute_id"]) is not None:
            settled += await w.rounds.settle(d)
        run = await w.rounds.latest(d["dispute_id"])
        latest = f"{run.thread_id} {run.status}" if run else "-"
        made = await w.rounds.decisions(run.thread_id) if run else []
        if made:
            latest += f", by {made[-1].decided_by}"
        left = _time_left(d) if d["status"] == "needs_response" else ""
        print(
            f"{d['dispute_id']:<{width}} {d['reason_code']:<22} {d['amount']:>10} "
            f"{d['status']:<15} {_deadline(d):<17} {left:>7}  {latest}"
        )
    for line in settled:
        print(f"settled {line}")


async def run(w: Wired, dispute_id: str) -> None:
    view = await w.rounds.start_round(dispute_id)
    said = view.policy
    if said is not None and said["action"] == "fight":  # accepted by policy: no agents ran
        dispute = view.state["dispute"]
        print(f"{view.dispute_id}: {dispute['reason_code']}, {dispute['amount']}")
        print(f"Policy ({said['rule']}): not fought. {said['reason']}")
        _show_result(view)
        return
    _show_draft(view)
    if view.status == "submitted":  # by policy
        _show_result(view)


async def decide(
    w: Wired, dispute_id: str, action: str, file: Path | None, by: str, reason: str | None
) -> None:
    thread_id = await w.rounds.awaiting(dispute_id)
    if thread_id is None:
        latest = await w.rounds.latest(dispute_id)
        if latest is not None and latest.status in ("submitted", "accepted"):
            print(f"{dispute_id}: already {latest.status} ({latest.thread_id}, {latest.outcome})")
        else:
            print(f"{dispute_id}: no run awaiting approval")
        sys.exit(1)
    fields: dict[str, Json] | None = None
    if action == "edit":
        if file is None:
            sys.exit("edit needs --file <fields.json>")
        fields = json.loads(file.read_text())
        _check_fields(w, fields)
    view = await w.rounds.resume_round(
        thread_id,
        action,  # type: ignore[arg-type]
        fields,
        by=by,
        reason=reason,
    )
    for warning in view.warnings:
        print(f"warning: {warning}")
    if view.status == "awaiting_approval":
        _show_draft(view)
    else:
        _show_result(view)


def _show_result(view: RunView) -> None:
    """What became of a decision that ended the run."""
    if view.status == "submitted" and view.outcome is None:
        print(f"{view.thread_id}: submitted; under review at the processor")
    elif view.status == "submitted":
        print(f"{view.thread_id}: submitted; the issuer decided: {view.outcome}")
    elif view.status == "accepted":
        print(f"{view.thread_id}: accepted; the dispute is lost, closed by the merchant")
    elif view.status == "dropped":
        print(f"{view.thread_id}: dropped; nothing was submitted")
    else:
        submission = view.state.get("submission") or {}
        refused, message = submission.get("refused"), submission.get("message")
        print(f"{view.thread_id}: {view.status}: {refused}: {message}")


def _show_draft(view: RunView) -> None:
    """The round to approval, with the policy's say on it, if any."""
    state = view.state
    print(f"{view.dispute_id} round {view.round}, run {view.run} (thread {view.thread_id})")
    dispute = state.get("dispute", {})
    print(
        f"  {dispute.get('reason_code')}: {dispute.get('amount')}, order {dispute.get('order_id')}"
    )
    if dispute.get("evidence_due_by"):
        print(f"  deadline: {_deadline(dispute)} ({_time_left(dispute)} left)")
    print(f"  agents: {', '.join(state.get('agents', []))}")
    for failed in state.get("failed_agents", []):
        print(f"  {failed}: stopped at its step limit, no evidence")
    print("\nEvidence")
    for item in state.get("evidence", []):
        print(f"  [{item['agent']}] {item['source']}: {item['finding']}")
    for item in state.get("dropped", []):
        print(f"  (not counted: {item['source']} came back from no tool) {item['finding']}")
    _show_assessment(state.get("assessment") or {})
    if not state.get("draft"):
        print(f"\n{_awaiting(view, 'accept, fight, or drop')}")
        return
    print("\nDraft")
    for name, field in state.get("draft", {}).items():
        print(f"  {name}  [{', '.join(field['sources'])}]")
        print(f"    {field['text']}")
    review = state.get("review", {})
    verdict = "ok" if review.get("ok") else "not ok"
    print(f"\nReview ({review.get('by')}, after {state.get('drafts')} draft(s)): {verdict}")
    for fix in review.get("fixes", []):
        print(f"  - {fix}")
    said = view.policy
    if said is not None and said["action"] == "submit":
        verdict = "submitted without a person" if said["outcome"] == "allow" else "a person decides"
        print(f"\nPolicy ({said['rule']}): {verdict}. {said['reason']}")
    if view.status != "submitted":  # submitted by policy: the result follows
        print(f"\n{_awaiting(view, 'approve, edit, accept, or drop')}")


def _show_assessment(assessment: Json) -> None:
    found = assessment.get("rules") or {}
    print("\nRules")
    for r in found.get("requirements", []):
        met = "met" if r["met"] else "not met"
        sources = f" [{', '.join(r['sources'])}]" if r["sources"] else ""
        print(f"  {r['name']}: {met}{sources}")
    if found.get("messages"):
        print(f"  customer messages: {', '.join(found['messages'])}")
    for fact in found.get("against", []):
        print(f"  against the store: {fact['fact']} [{', '.join(fact['sources'])}]")
    recommendation = assessment.get("recommendation")
    by = {"rules": "the rules alone", "assessor": "the assessor"}.get(assessment.get("by", ""))
    if recommendation is None:
        print(f"\nIncomplete: {assessment.get('reason')}; no recommendation")
    else:
        print(f"\nRecommendation: {recommendation} (by {by})")
        print(f"  {assessment.get('reason')}")
        if assessment.get("sources"):
            print(f"  rests on: {', '.join(assessment['sources'])}")
    for source in assessment.get("flagged", []):
        print(f"  (not counted: {source} came back from no tool)")


def _awaiting(view: RunView, choices: str) -> str:
    status = view.status.replace("_", " ")
    dispute = view.state.get("dispute", {})
    if view.status == "awaiting_approval":
        status += f": {choices}"
        if dispute.get("evidence_due_by"):
            status += f", by {_deadline(dispute)} ({_time_left(dispute)} left)"
    return status


def _deadline(dispute: Json) -> str:
    return deadline(dispute).astimezone().strftime("%Y-%m-%d %H:%M")


def _time_left(dispute: Json) -> str:
    """The time left before the deadline: days and hours, or hours and minutes."""
    seconds = int((deadline(dispute) - datetime.now(UTC)).total_seconds())
    if seconds <= 0:
        return "passed"
    days, rest = divmod(seconds, 86_400)
    hours, rest = divmod(rest, 3_600)
    return f"{days}d {hours}h" if days else f"{hours}h {rest // 60}m"


def _check_fields(w: Wired, fields: Json) -> None:
    schema = w.systems.processor.pins["submit_evidence"]["inputSchema"]
    allowed = set(schema["$defs"]["Evidence"]["properties"])
    unknown = sorted(set(fields) - allowed)
    if unknown:
        sys.exit(f"Not evidence fields: {unknown}; they are {sorted(allowed)}")
    for name, field in fields.items():
        if not isinstance(field, dict) or "text" not in field:
            sys.exit(f"{name}: needs {{'text': ..., 'sources': [...]}}")


def _collector_running() -> bool:
    try:
        socket.create_connection(COLLECTOR, timeout=0.2).close()
    except OSError:
        return False
    return True


async def _main(args: argparse.Namespace) -> None:
    settings = Settings(merchant=args.merchant) if args.merchant else Settings()
    async with wired(settings) as w:
        try:
            if args.command == "poll":
                await poll(w, settings.merchant)
            elif args.command == "disputes":
                await disputes(w, settings.merchant)
            elif args.command == "run":
                await run(w, args.dispute_id)
            else:
                await decide(w, args.dispute_id, args.action, args.file, args.by, args.reason)
        except (RoundRefused, ToolRefused) as exc:
            print(f"{exc.code.replace('_', ' ')}: {exc.message}")
            sys.exit(1)
        except UpstreamError as exc:
            print(f"unavailable: {exc}")
            sys.exit(1)
        except ModelRefused as exc:  # over a budget or rate: the run stopped, nothing sent
            print(f"{exc.kind.replace('_', ' ')}: {exc.message}; the run stopped")
            sys.exit(1)


def main() -> None:
    parser = argparse.ArgumentParser(prog="chargeresolve", description=__doc__.splitlines()[0])
    parser.add_argument("--merchant", help="the merchant (default: larkfield-outdoor)")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("poll", help="record the processor's new disputes")
    commands.add_parser("disputes", help="poll, then the merchant's disputes")
    run_parser = commands.add_parser("run", help="run a new draft to approval")
    run_parser.add_argument("dispute_id")
    decide_parser = commands.add_parser(
        "decide", help="approve, edit, accept, fight, or drop the round awaiting approval"
    )
    decide_parser.add_argument("dispute_id")
    decide_parser.add_argument("action", choices=("approve", "edit", "accept", "fight", "drop"))
    decide_parser.add_argument("--file", type=Path)
    decide_parser.add_argument("--by", default=getpass.getuser(), help="who decided")
    decide_parser.add_argument("--reason", help="why, in a few words (optional)")
    args = parser.parse_args()
    if not os.environ.get(telemetry.ENDPOINT) and _collector_running():
        os.environ[telemetry.ENDPOINT] = f"http://{COLLECTOR[0]}:{COLLECTOR[1]}"
    telemetry.setup("chargeresolve-agents")
    asyncio.run(_main(args))


if __name__ == "__main__":
    main()
