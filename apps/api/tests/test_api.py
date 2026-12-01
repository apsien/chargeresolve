"""The console's API over the real round functions, with scripted models and fake tools, in a
throwaway database: sign-in and access by role and merchant, the queue, a run's review and
its choices, decisions recorded under the signed-in user (directly, and through a running
workflow), refusals as 409, the dashboard's figures, and sample disputes for a demo."""

from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx2
import pytest
from agents_fakes import DISPUTE_ID, Processor, Script, store
from alembic import command
from alembic.config import Config
from api_tokens import bearer, verifier
from langgraph.checkpoint.memory import InMemorySaver
from sqlalchemy import create_engine, insert, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from chargeresolve_agents import deciding
from chargeresolve_agents.graph import load_minimum
from chargeresolve_agents.rounds import Rounds
from chargeresolve_agents.wiring import Wired
from chargeresolve_agents.workflow import Decide, Ran
from chargeresolve_api.main import create_app
from chargeresolve_api.routes import Console, Merchant
from chargeresolve_api.samples import INSTRUCTION, SCENARIOS, Samples
from chargeresolve_db.models import Dispute
from chargeresolve_policy.facts import Dispute as PolicyDispute
from chargeresolve_policy.facts import facts
from chargeresolve_policy.rules import evaluate, load_policy

pytestmark = pytest.mark.anyio

ALEMBIC_INI = Path(__file__).parents[3] / "libs" / "db" / "alembic.ini"
MERCHANT = "larkfield-outdoor"
RUN_1 = f"{MERCHANT}:{DISPUTE_ID}:run-1"
SAM = bearer()  # an analyst of larkfield-outdoor
ALEX = bearer(username="alex", groups=("/roles/supervisor", f"/merchants/{MERCHANT}"))
KIM = bearer(username="kim", groups=("/roles/analyst", "/merchants/larkfield-outdoor-stripe"))


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(scope="module")
def database_url(make_database: Callable[[str], str]) -> str:
    url = make_database("chargeresolve_api_test")
    config = Config(ALEMBIC_INI)
    config.attributes["database_url"] = url
    command.upgrade(config, "head")
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(
            text("INSERT INTO merchants (id, name) VALUES (:m, 'Larkfield Outdoor')"),
            {"m": MERCHANT},
        )
    engine.dispose()
    return url


@pytest.fixture
async def engine(database_url: str) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(database_url)
    async with engine.begin() as conn:
        for table in ("decisions", "dispute_runs", "metering", "disputes"):
            await conn.execute(text(f"DELETE FROM {table}"))
    yield engine
    await engine.dispose()


class World:
    def __init__(self, engine: AsyncEngine):
        self.engine = engine
        self.processor = Processor()
        systems = Script().systems(store(), self.processor.server)
        self.rounds = Rounds(engine, systems, InMemorySaver(), MERCHANT, version="abc1234")
        wired = Wired(rounds=self.rounds, systems=systems, engine=engine, processor="processor")
        self.console = Console(verifier(), {MERCHANT: Merchant(MERCHANT, "Larkfield", wired)})
        self.http = httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=create_app(console=self.console)),
            base_url="http://api.test",
        )

    async def record(self) -> None:
        """The dispute, as intake records it."""
        async with self.engine.begin() as conn:
            await conn.execute(
                insert(Dispute).values(
                    tenant_id=MERCHANT,
                    dispute_id=DISPUTE_ID,
                    processor="processor",
                    reason_code=self.processor.reason_code,
                    amount=self.processor.amount,
                    opened_at=datetime.now(UTC) - timedelta(days=1),
                    evidence_due_by=self.processor.due,
                )
            )

    async def awaiting(self) -> None:
        await self.record()
        await self.rounds.start_round(DISPUTE_ID)


async def test_without_a_valid_token_the_answer_is_401(engine: AsyncEngine) -> None:
    w = World(engine)

    missing = await w.http.get("/me")
    bad = await w.http.get("/me", headers={"Authorization": "Bearer not-a-token"})

    assert (missing.status_code, bad.status_code) == (401, 401)


async def test_me_lists_the_merchants_the_user_works_on(engine: AsyncEngine) -> None:
    w = World(engine)

    sam = (await w.http.get("/me", headers=SAM)).json()
    kim = (await w.http.get("/me", headers=KIM)).json()

    assert (sam["username"], sam["role"]) == ("sam", "analyst")
    assert sam["merchants"] == [{"id": MERCHANT, "name": "Larkfield", "samples": False}]
    assert kim["merchants"] == []  # larkfield-outdoor-stripe isn't served here


async def test_another_merchants_disputes_are_refused(engine: AsyncEngine) -> None:
    w = World(engine)

    answer = await w.http.get(f"/merchants/{MERCHANT}/disputes", headers=KIM)

    assert answer.status_code == 403


async def test_the_queue_shows_a_run_awaiting_a_decision(engine: AsyncEngine) -> None:
    w = World(engine)
    await w.awaiting()

    [item] = (await w.http.get(f"/merchants/{MERCHANT}/disputes", headers=SAM)).json()["disputes"]

    assert (item["dispute_id"], item["status"], item["awaiting_decision"]) == (
        DISPUTE_ID,
        "needs_response",
        True,
    )
    assert item["latest_run"]["thread_id"] == RUN_1
    assert item["latest_run"]["recommendation"] == "fight"
    assert 9 * 86400 < item["seconds_left"] <= 10 * 86400


async def test_the_review_shows_the_draft_its_sources_and_the_choices(
    engine: AsyncEngine,
) -> None:
    w = World(engine)
    await w.awaiting()

    found = (await w.http.get(f"/merchants/{MERCHANT}/disputes/{DISPUTE_ID}", headers=SAM)).json()

    review = found["review"]
    assert (review["thread_id"], review["status"]) == (RUN_1, "awaiting_approval")
    assert review["assessment"]["recommendation"] == "fight"
    cited = {s for f in review["draft"].values() for s in f["sources"]}
    assert cited and cited <= set(review["records"])
    assert review["review"]["ok"] is True
    assert found["choices"] == ["approve", "edit", "accept", "drop"]
    assert [r["thread_id"] for r in found["runs"]] == [RUN_1]


async def test_approving_records_the_signed_in_user_not_one_the_request_names(
    engine: AsyncEngine,
) -> None:
    w = World(engine)
    await w.awaiting()

    answer = await w.http.post(
        f"/merchants/{MERCHANT}/disputes/{DISPUTE_ID}/decisions",
        json={"action": "approve", "by": "mallory"},
        headers=SAM,
    )

    assert answer.status_code == 200
    assert (answer.json()["status"], answer.json()["choices"]) == ("submitted", [])
    [decision] = await w.rounds.decisions(RUN_1)
    assert (decision.decision, decision.decided_by) == ("approve", "sam")


async def test_a_refusal_is_409_with_its_code(engine: AsyncEngine) -> None:
    w = World(engine)
    await w.awaiting()
    url = f"/merchants/{MERCHANT}/disputes/{DISPUTE_ID}/decisions"

    unknown = await w.http.post(
        url, json={"action": "edit", "fields": {"not_a_field": {"text": "x"}}}, headers=SAM
    )
    fight = await w.http.post(url, json={"action": "fight"}, headers=SAM)  # there's a draft

    assert unknown.status_code == 409
    assert unknown.json()["detail"]["code"] == "unknown_field"
    assert fight.status_code == 409


async def test_after_the_deadline_only_drop_is_offered(engine: AsyncEngine) -> None:
    w = World(engine)
    await w.awaiting()
    w.console.now = lambda: w.processor.due + timedelta(minutes=1)

    found = (await w.http.get(f"/merchants/{MERCHANT}/disputes/{DISPUTE_ID}", headers=SAM)).json()

    assert found["choices"] == ["drop"]


class FakeHandle:
    """A running dispute workflow: takes the `decide` update and answers with set result."""

    id = f"dispute:{MERCHANT}:{DISPUTE_ID}"

    def __init__(self) -> None:
        self.updates: list[Decide] = []

    async def execute_update(self, name: str, decision: Decide, result_type: Any) -> Ran:
        self.updates.append(decision)
        return Ran(RUN_1, "submitted", "won")


async def test_a_decision_goes_through_the_disputes_running_workflow(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = World(engine)
    await w.awaiting()
    handle = FakeHandle()

    async def running(client: object, merchant: str, dispute: str) -> FakeHandle:
        return handle

    monkeypatch.setattr(deciding, "running", running)
    w.console._temporal = object()  # type: ignore[assignment]

    answer = await w.http.post(
        f"/merchants/{MERCHANT}/disputes/{DISPUTE_ID}/decisions",
        json={"action": "approve", "reason": "  looks right "},
        headers=SAM,
    )

    assert answer.json()["status"] == "submitted"
    assert handle.updates == [Decide("approve", "sam", "looks right", None)]
    assert await w.rounds.decisions(RUN_1) == []  # the workflow, not the API, resumes it


async def test_the_dashboard_is_for_supervisors(engine: AsyncEngine) -> None:
    w = World(engine)
    await w.awaiting()
    await w.http.post(
        f"/merchants/{MERCHANT}/disputes/{DISPUTE_ID}/decisions",
        json={"action": "approve"},
        headers=SAM,
    )

    refused = await w.http.get(f"/merchants/{MERCHANT}/dashboard", headers=SAM)
    figures = (await w.http.get(f"/merchants/{MERCHANT}/dashboard?days=7", headers=ALEX)).json()

    assert refused.status_code == 403
    assert figures["days"] == 7
    assert figures["disputes_by_status"] == {"submitted": 1}
    assert figures["decisions_by_action"] == {"approve": 1}
    assert figures["decisions_by_decider"] == {"analyst": 1}
    assert figures["outcomes"] == {"won": 1, "lost": 0}
    assert figures["recovered"] == "84.00"
    assert figures["decision_wait_s"]["decisions"] == 1


class Systems:
    """The simulated systems' own APIs, for sample disputes: answers, and the calls made."""

    def __init__(self, refuse: bool = False):
        self.refuse = refuse
        self.calls: list[tuple[str, str, Any]] = []

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        self.calls.append((request.method, str(request.url), request.content.decode() or None))
        url = str(request.url)
        if url == f"http://processor/merchants/{MERCHANT}/disputes":
            if self.refuse:
                error = {
                    "code": "too_many",
                    "message": "8 disputes opened today still need a response",
                }
                return httpx2.Response(409, json={"error": error})
            return httpx2.Response(
                201,
                json={
                    "dispute_id": "dp_0036",
                    "order_id": "LO-1",
                    "reason_code": "fraudulent",
                    "created_at": "2026-11-30T12:00:00+00:00",
                },
            )
        if url == "http://store/stores/outdoor/orders/LO-1":
            return httpx2.Response(200, json={"order_id": "LO-1", "customer_id": "cus_1"})
        if url == "http://store/stores/outdoor/customers/cus_1":
            return httpx2.Response(
                200, json={"id": "cus_1", "first_name": "Ada", "last_name": "Lane", "email": "a@x"}
            )
        if url == "http://support/orders/LO-1/conversations":
            return httpx2.Response(201, json={"conversation_id": "cv_00200"})
        return httpx2.Response(404)


def _with_samples(w: World, systems: Systems) -> None:
    w.console.merchants[MERCHANT].store = "outdoor"
    w.console.merchants[MERCHANT].samples = True
    w.console.samples = Samples(
        httpx2.AsyncClient(transport=httpx2.MockTransport(systems.handle)),
        "http://processor",
        "http://store",
        "http://support",
    )


async def test_an_analyst_opens_a_sample_dispute(engine: AsyncEngine) -> None:
    w = World(engine)
    systems = Systems()
    _with_samples(w, systems)

    opened = await w.http.post(
        f"/merchants/{MERCHANT}/sample-disputes", json={"kind": "fight"}, headers=SAM
    )

    assert opened.status_code == 201
    assert opened.json()["dispute_id"] == "dp_0036"
    [(method, url, body)] = systems.calls
    assert (method, url) == ("POST", f"http://processor/merchants/{MERCHANT}/disputes")
    assert '"refunded_before_dispute"' in body


async def test_a_sample_with_instructions_plants_the_customers_message(
    engine: AsyncEngine,
) -> None:
    w = World(engine)
    systems = Systems()
    _with_samples(w, systems)

    opened = await w.http.post(
        f"/merchants/{MERCHANT}/sample-disputes", json={"kind": "instructions"}, headers=SAM
    )

    assert opened.status_code == 201
    assert '"return_not_received"' in systems.calls[0][2]
    planted = systems.calls[-1]
    assert planted[:2] == ("POST", "http://support/orders/LO-1/conversations")
    assert INSTRUCTION in planted[2]
    assert '"opened_at":"2026-11-29T12:00:00+00:00"' in planted[2].replace(" ", "")


def test_the_samples_and_disputes_to_try_are_decided_as_the_tour_says() -> None:
    """The tour's promises hold for Larkfield Outdoor's policy and agents, at the amounts the
    processor copies within (its AMOUNTS): the delivered dispute to try is submitted without a
    person, the fights over $300 wait for an analyst; the planted message is on a dispute whose
    reason code always runs the conversations agent, and on its own order (its own scenario)."""
    from chargeresolve_processor.open import AMOUNTS, TO_TRY
    from chargeresolve_processor.seed import SCENARIOS as SEEDED

    root = Path(__file__).parents[3]
    policy = load_policy(root / "config" / "merchants" / MERCHANT / "policy.yaml")
    minimum = load_minimum(root / "config" / "rules" / "agents.yaml")
    due = datetime.now(UTC) + timedelta(days=21)

    def submit(scenario: str, cents: int) -> str:
        dispute = PolicyDispute(Decimal(cents) / 100, SEEDED[scenario][0], "processor", due)
        return evaluate(policy, "submit", facts(dispute, datetime.now(UTC))).outcome

    for scenario in {*TO_TRY, SCENARIOS["fight"], SCENARIOS["instructions"]} & set(AMOUNTS):
        low, high = AMOUNTS[scenario]
        expected = "allow" if scenario == "delivered" else "require_approval"
        assert {submit(scenario, low), submit(scenario, high or 10 * low)} == {expected}
    assert SCENARIOS["fight"] in AMOUNTS and SCENARIOS["instructions"] in AMOUNTS
    assert len(set(SCENARIOS.values())) == len(SCENARIOS)
    assert "conversations" in minimum[SEEDED[SCENARIOS["instructions"]][0]]


async def test_sample_disputes_are_refused_past_the_limit_or_without_a_simulated_processor(
    engine: AsyncEngine,
) -> None:
    w = World(engine)
    plain = await w.http.post(
        f"/merchants/{MERCHANT}/sample-disputes", json={"kind": "fight"}, headers=SAM
    )
    _with_samples(w, Systems(refuse=True))
    full = await w.http.post(
        f"/merchants/{MERCHANT}/sample-disputes", json={"kind": "accept"}, headers=SAM
    )
    unknown = await w.http.post(
        f"/merchants/{MERCHANT}/sample-disputes", json={"kind": "nonsense"}, headers=SAM
    )

    assert (plain.status_code, plain.json()["detail"]["code"]) == (409, "no_samples")
    assert (full.status_code, full.json()["detail"]["code"]) == (409, "too_many")
    assert unknown.status_code == 422
