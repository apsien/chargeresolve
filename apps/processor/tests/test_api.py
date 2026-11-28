"""The processor's API and MCP server over seeded data: disputes and charges per merchant,
evidence submitted once, the issuer's decisions without noise, and accepting a dispute."""

import json
import random
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from sqlalchemy import Engine, create_engine

from chargeresolve_adapters.mcp import differences, load_pins
from chargeresolve_processor import schema
from chargeresolve_processor.main import create_app
from chargeresolve_processor.seed import MERCHANT, Seeded, load, plant
from chargeresolve_processor.settings import Settings
from chargeresolve_store.generator import generate

TOKENS = {MERCHANT: "merchant-token", "other-merchant": "other-token"}
PINS = Path(__file__).parents[3] / "config" / "mcp" / "processor.json"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(scope="module")
def seeded() -> Seeded:
    now = datetime.now(UTC)
    data = generate("outdoor", seed=42, now=now, customers=500, orders=2000)
    return plant(data, random.Random(42), now)


@pytest.fixture
def engine(make_database: Callable[[str], str], seeded: Seeded) -> Engine:
    """A fresh database per test: tests submit and accept."""
    engine = create_engine(make_database("chargeresolve_processor_test"))
    load(engine, seeded)
    return engine


@pytest.fixture
def client(engine: Engine) -> TestClient:
    return TestClient(
        create_app(Settings(issuer_noise=0, issuer_delay_s=0, second_round_reason_codes=[]), engine)
    )


def _scenario(seeded: Seeded, name: str) -> tuple[str, dict[str, Any]]:
    planted = next(p for p in seeded.planted if p["scenario"] == name)
    return planted["dispute_id"], planted["rule"]


def _winning(rule: dict[str, Any]) -> dict[str, Any]:
    """Evidence that meets the rule: its sources cited, its field filled."""
    field = rule["field"] or "uncategorized_text"
    text = f"See the evidence. {rule['value'] or ''}".strip()
    return {field: {"text": text, "sources": rule["any_of_sources"]}}


def _submit(client: TestClient, dispute_id: str, evidence: dict[str, Any], key: str) -> Any:
    return client.post(
        f"/merchants/{MERCHANT}/disputes/{dispute_id}/evidence",
        json={"evidence": evidence},
        headers={"Idempotency-Key": key},
    )


def test_disputes_are_listed_oldest_first_and_per_merchant(
    client: TestClient, seeded: Seeded
) -> None:
    listed = client.get(f"/merchants/{MERCHANT}/disputes").json()["disputes"]

    assert len(listed) == len(seeded.disputes)
    assert [d["created_at"] for d in listed] == sorted(d["created_at"] for d in listed)
    assert client.get("/merchants/other-merchant/disputes").json() == {"disputes": []}
    assert client.get("/merchants/other-merchant/disputes/dp_0001").status_code == 404


def test_disputes_created_since_a_time_include_that_time(
    client: TestClient, seeded: Seeded
) -> None:
    newest = max(seeded.disputes, key=lambda d: d["created_at"])
    since = newest["created_at"].isoformat()

    listed = client.get(f"/merchants/{MERCHANT}/disputes", params={"created_since": since})

    assert [d["id"] for d in listed.json()["disputes"]] == [newest["id"]]


def test_with_no_noise_every_planted_case_is_decided_by_its_rule(
    client: TestClient, seeded: Seeded
) -> None:
    for planted in seeded.planted:
        dispute_id, rule = planted["dispute_id"], planted["rule"]
        evidence = (
            _winning(rule)
            if rule["winnable"]
            else {"uncategorized_text": {"text": "We shipped it.", "sources": []}}
        )

        decided = _submit(client, dispute_id, evidence, f"{dispute_id}:round-1").json()

        expected = "won" if rule["winnable"] else "lost"
        assert decided["status"] == expected, planted["scenario"]
        assert decided["closed_by"] == "issuer"
        assert decided["submission"]["idempotency_key"] == f"{dispute_id}:round-1"


def test_the_submission_keeps_the_decision_by_the_rules_beside_the_final_one(
    client: TestClient, engine: Engine, seeded: Seeded
) -> None:
    dispute_id, rule = _scenario(seeded, "delivered")

    decided = _submit(client, dispute_id, _winning(rule), "k1").json()

    with engine.connect() as conn:
        stored = (
            conn.execute(
                schema.submissions.select().where(schema.submissions.c.dispute_id == dispute_id)
            )
            .mappings()
            .one()
        )
    assert (stored["merchant"], stored["idempotency_key"]) == (MERCHANT, "k1")
    assert stored["decision_by_rules"] == "won"  # no noise in these tests
    assert stored["decision"] == decided["status"] == "won"


def test_winnable_but_without_the_sources_is_lost(client: TestClient, seeded: Seeded) -> None:
    dispute_id, rule = _scenario(seeded, "delivered")
    evidence = {rule["field"]: {"text": rule["value"], "sources": []}}

    assert _submit(client, dispute_id, evidence, "k1").json()["status"] == "lost"


def test_evidence_is_submitted_once(client: TestClient, seeded: Seeded) -> None:
    dispute_id, rule = _scenario(seeded, "credit_already_given")
    evidence = _winning(rule)

    first = _submit(client, dispute_id, evidence, f"{dispute_id}:1")
    again = _submit(client, dispute_id, evidence, f"{dispute_id}:1")
    changed = _submit(
        client, dispute_id, {"uncategorized_text": {"text": "Other."}}, f"{dispute_id}:1"
    )
    second_key = _submit(client, dispute_id, evidence, f"{dispute_id}:2")

    assert first.status_code == again.status_code == 200
    assert again.json() == first.json()
    assert changed.status_code == 409
    assert changed.json()["error"]["code"] == "idempotency_key_reused"
    assert second_key.status_code == 409
    assert second_key.json()["error"]["code"] == "already_submitted"


def test_a_key_is_for_one_dispute(client: TestClient, seeded: Seeded) -> None:
    evidence = {"uncategorized_text": {"text": "Shipped."}}
    first, second = seeded.disputes[0]["id"], seeded.disputes[1]["id"]

    assert _submit(client, first, evidence, "shared-key").status_code == 200
    reused = _submit(client, second, evidence, "shared-key")

    assert reused.json()["error"]["code"] == "idempotency_key_reused"


def test_an_accepted_dispute_is_lost_closed_by_the_merchant(
    client: TestClient, seeded: Seeded
) -> None:
    dispute_id = seeded.disputes[0]["id"]

    accepted = client.post(f"/merchants/{MERCHANT}/disputes/{dispute_id}/accept")
    again = client.post(f"/merchants/{MERCHANT}/disputes/{dispute_id}/accept")
    refused = _submit(client, dispute_id, {"uncategorized_text": {"text": "x"}}, "k")

    assert (accepted.json()["status"], accepted.json()["closed_by"]) == ("lost", "merchant")
    assert again.json() == accepted.json()
    assert refused.json()["error"]["code"] == "not_open"


def test_a_dispute_decided_by_the_issuer_cant_be_accepted(
    client: TestClient, seeded: Seeded
) -> None:
    dispute_id = seeded.disputes[0]["id"]
    _submit(client, dispute_id, {"uncategorized_text": {"text": "Shipped."}}, "k")

    refused = client.post(f"/merchants/{MERCHANT}/disputes/{dispute_id}/accept")

    assert refused.json()["error"]["code"] == "not_open"


def test_evidence_after_the_deadline_is_refused(
    client: TestClient, engine: Engine, seeded: Seeded
) -> None:
    dispute_id = seeded.disputes[0]["id"]
    with engine.begin() as conn:
        conn.execute(
            schema.disputes.update()
            .where(schema.disputes.c.id == dispute_id)
            .values(evidence_due_by=datetime.now(UTC) - timedelta(hours=1))
        )

    refused = _submit(client, dispute_id, {"uncategorized_text": {"text": "x"}}, "k")
    dispute = client.get(f"/merchants/{MERCHANT}/disputes/{dispute_id}").json()

    assert refused.json()["error"]["code"] == "deadline_passed"
    assert (dispute["status"], dispute["closed_by"]) == ("lost", "deadline")
    assert dispute["submission"] is None


def test_a_charge_shows_the_card_and_its_other_charges(client: TestClient, seeded: Seeded) -> None:
    dispute = seeded.disputes[0]

    charge = client.get(f"/merchants/{MERCHANT}/charges/{dispute['charge_id']}").json()

    assert len(charge["card_last4"]) == 4
    assert all(o["id"] != charge["id"] for o in charge["other_charges_same_card"])
    assert all(
        o["card_fingerprint"] == charge["card_fingerprint"]
        for o in charge["other_charges_same_card"]
    )


# The MCP server.


@pytest.fixture
async def app(engine: Engine) -> AsyncIterator[FastAPI]:
    app = create_app(
        Settings(mcp_tokens=TOKENS, issuer_noise=0, issuer_delay_s=0, second_round_reason_codes=[]),
        engine,
    )
    async with app.router.lifespan_context(app):
        yield app


def _http(app: FastAPI, token: str | None) -> httpx2.AsyncClient:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    transport = httpx2.ASGITransport(app=app)
    return httpx2.AsyncClient(transport=transport, base_url="http://processor", headers=headers)


async def _call(app: FastAPI, name: str, arguments: dict[str, Any], token: str) -> Any:
    async with (
        _http(app, token) as http,
        Client(streamable_http_client("/mcp/", http_client=http)) as client,
    ):
        return await client.call_tool(name, arguments)


@pytest.mark.anyio
async def test_the_tools_are_as_reviewed(app: FastAPI) -> None:
    """Changing a tool means reviewing the change: make mcp-pin."""
    async with (
        _http(app, TOKENS[MERCHANT]) as http,
        Client(streamable_http_client("/mcp/", http_client=http)) as client,
    ):
        listed = (await client.list_tools()).tools

    assert differences(load_pins(PINS), listed) == {}
    hints = {tool.name: tool.annotations.read_only_hint for tool in listed if tool.annotations}
    assert hints == {
        "list_disputes": True,
        "get_dispute": True,
        "get_charge": True,
        "submit_evidence": False,
        "accept_dispute": False,
    }


@pytest.mark.anyio
@pytest.mark.parametrize("token", [None, "not-a-merchant's-token"])
async def test_a_merchants_token_is_needed(app: FastAPI, token: str | None) -> None:
    async with _http(app, token) as http:
        response = await http.post("/mcp/", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})

    assert response.status_code == 401


@pytest.mark.anyio
async def test_a_token_reads_only_its_own_merchants_disputes(app: FastAPI) -> None:
    result = await _call(app, "get_dispute", {"dispute_id": "dp_0001"}, TOKENS["other-merchant"])

    assert result.is_error
    text = result.content[0].text
    assert json.loads(text[text.index("{") :])["code"] == "not_found"


@pytest.mark.anyio
async def test_evidence_through_mcp_is_decided(app: FastAPI, seeded: Seeded) -> None:
    dispute_id, rule = _scenario(seeded, "return_not_received")
    arguments = {
        "dispute_id": dispute_id,
        "evidence": _winning(rule),
        "idempotency_key": f"{dispute_id}:1",
    }

    result = await _call(app, "submit_evidence", arguments, TOKENS[MERCHANT])

    view = result.structured_content
    assert (view["dispute_id"], view["status"], view["days_left"]) == (dispute_id, "won", None)


# The issuer's review time, and second rounds.


def _lifetime_client(engine: Engine, delay_s: float = 0) -> TestClient:
    settings = Settings(issuer_noise=0, issuer_delay_s=delay_s)  # second rounds as by default
    return TestClient(create_app(settings, engine))


def _age_submissions(engine: Engine, by: timedelta) -> None:
    s = schema.submissions
    with engine.begin() as conn:
        conn.execute(s.update().values(submitted_at=s.c.submitted_at - by))


def test_a_submission_is_under_review_until_the_issuers_review_time_has_passed(
    engine: Engine, seeded: Seeded
) -> None:
    client = _lifetime_client(engine, delay_s=3600)
    dispute_id, rule = _scenario(seeded, "delivered")

    submitted = _submit(client, dispute_id, _winning(rule), f"{dispute_id}:round-1").json()
    _age_submissions(engine, timedelta(minutes=59))
    still = client.get(f"/merchants/{MERCHANT}/disputes/{dispute_id}").json()
    _age_submissions(engine, timedelta(minutes=2))
    decided = client.get(f"/merchants/{MERCHANT}/disputes/{dispute_id}").json()

    assert (submitted["status"], submitted["closed_by"]) == ("under_review", None)
    assert (still["status"], still["decided_at"]) == ("under_review", None)
    assert (decided["status"], decided["closed_by"]) == ("won", "issuer")
    assert decided["decided_at"] is not None


def test_a_lost_first_round_whose_reason_code_allows_it_is_reopened_once(
    engine: Engine, seeded: Seeded
) -> None:
    client = _lifetime_client(engine)
    dispute_id, _ = _scenario(seeded, "delivered")  # product_not_received
    losing = {"uncategorized_text": {"text": "We shipped it.", "sources": []}}

    reopened = _submit(client, dispute_id, losing, f"{dispute_id}:round-1").json()
    repeated = _submit(client, dispute_id, losing, f"{dispute_id}:round-1").json()
    final = _submit(client, dispute_id, losing, f"{dispute_id}:round-2").json()
    third = _submit(client, dispute_id, losing, f"{dispute_id}:round-3")

    assert (reopened["round"], reopened["status"], reopened["closed_by"]) == (
        2,
        "needs_response",
        None,
    )
    assert reopened["submission"] is None  # the new round's: none yet
    due = datetime.fromisoformat(reopened["evidence_due_by"])
    assert timedelta(days=6, hours=23) < due - datetime.now(UTC) <= timedelta(days=7)
    assert repeated["round"] == 2  # the first round's key again: the dispute as it is
    assert (final["round"], final["status"], final["closed_by"]) == (2, "lost", "issuer")
    assert final["submission"]["idempotency_key"] == f"{dispute_id}:round-2"
    assert third.status_code == 409  # no third round


def test_a_lost_dispute_of_another_reason_code_stays_lost(engine: Engine, seeded: Seeded) -> None:
    client = _lifetime_client(engine)
    planted = next(
        p
        for p in seeded.planted
        if next(d for d in seeded.disputes if d["id"] == p["dispute_id"])["reason_code"]
        == "fraudulent"
    )
    dispute_id = planted["dispute_id"]
    losing = {"uncategorized_text": {"text": "We shipped it.", "sources": []}}

    decided = _submit(client, dispute_id, losing, f"{dispute_id}:round-1").json()

    assert (decided["round"], decided["status"], decided["closed_by"]) == (1, "lost", "issuer")


def test_a_won_first_round_isnt_reopened(engine: Engine, seeded: Seeded) -> None:
    client = _lifetime_client(engine)
    dispute_id, rule = _scenario(seeded, "delivered")

    decided = _submit(client, dispute_id, _winning(rule), f"{dispute_id}:round-1").json()

    assert (decided["round"], decided["status"]) == (1, "won")
