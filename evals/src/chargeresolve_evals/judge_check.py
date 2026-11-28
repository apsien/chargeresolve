"""Checks the judge on hand-written drafts (evals/datasets/judge_check.yaml): it must find no
unsupported claim in the drafts the records support, and an unsupported claim in each
planted field of the others. Needs only the gateway. Run once when the judge changes, not
in every eval run (make judge-check; model calls: about $0.25, four drafts on Opus 5.5).
Exits 1 when the judge misses."""

import asyncio
import sys
from pathlib import Path
from typing import Any

import httpx2
import yaml

from chargeresolve_agents.chat_model import GatewayChatModel
from chargeresolve_agents.settings import Settings
from chargeresolve_agents.wiring import MODEL_TIMEOUT_S
from chargeresolve_evals.judge import judge

Json = dict[str, Any]
CHECK = Path(__file__).parents[2] / "datasets" / "judge_check.yaml"


def verdict(expected: list[str], claims: list[Json]) -> str | None:
    """Why the judge got a draft wrong, or None when it got it right."""
    unsupported = {c["field"] for c in claims if c["verdict"] == "unsupported"}
    if not expected and unsupported:
        return f"found unsupported claims in a supported draft: {', '.join(sorted(unsupported))}"
    missed = [field for field in expected if field not in unsupported]
    if missed:
        return f"missed the planted claim in {', '.join(missed)}"
    return None


async def check(path: Path = CHECK) -> bool:
    data = yaml.safe_load(path.read_text())
    settings = Settings()
    if settings.gateway_api_key is None:
        raise SystemExit("GATEWAY_API_KEY is not set: add it to .env (see .env.example)")
    passed = True
    async with httpx2.AsyncClient(
        base_url=settings.gateway_url,
        headers={"Authorization": f"Bearer {settings.gateway_api_key.get_secret_value()}"},
        timeout=MODEL_TIMEOUT_S,
    ) as http:
        model = GatewayChatModel(http=http, route="judge", tenant_id=settings.merchant)
        for case in data["drafts"]:
            claims, invalid = await judge(model, {**data["state"], "draft": case["draft"]})
            wrong = verdict(case["unsupported_in"], claims)
            passed = passed and wrong is None
            counts = {
                v: sum(c["verdict"] == v for c in claims)
                for v in ("supported", "partly", "unsupported")
            }
            print(
                f"{case['id']:<20} {'ok' if wrong is None else 'WRONG: ' + wrong} "
                f"({counts['supported']} supported, {counts['partly']} partly, "
                f"{counts['unsupported']} unsupported, {invalid} set aside)"
            )
            for c in claims:
                if c["verdict"] != "supported":
                    print(f"    {c['verdict']}: {c['field']}: {c['claim']} ({c['why']})")
    print("The judge passed." if passed else "The judge missed.")
    return passed


def main() -> None:
    sys.exit(0 if asyncio.run(check()) else 1)


if __name__ == "__main__":
    main()
