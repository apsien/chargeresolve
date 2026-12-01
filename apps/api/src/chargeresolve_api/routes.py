"""The console's HTTP endpoints (DESIGN.md sections 6.5 and 10.8).

GET  /me                                              the signed-in user and their merchants
GET  /merchants/{merchant}/disputes                   the merchant's disputes, soonest
                                                      deadline first
GET  /merchants/{merchant}/disputes/{dispute_id}      one dispute: its latest run for review,
                                                      its runs, their decisions, and the
                                                      choices offered now
POST /merchants/{merchant}/disputes/{dispute_id}/decisions
                                                      decide on the run awaiting approval
GET  /merchants/{merchant}/dashboard?days=30          the dashboard's figures (supervisor)
POST /merchants/{merchant}/sample-disputes            open a sample dispute at the merchant's
                                                      simulated processor (samples.py)

Every request carries the user's access token (`Authorization: Bearer`): without a valid one
the answer is 401. Each endpoint needs a role, and a merchant's endpoints need the user to
work on that merchant's disputes; otherwise the answer is 403.

A decision is the same as `chargeresolve decide` (chargeresolve_agents.deciding): through the
dispute's workflow when it has a running one, recorded under the signed-in user's name,
never one the request names. A refusal is 409, with its code and message.
"""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel
from sqlalchemy import select
from temporalio.client import Client

from chargeresolve_adapters.mcp import ToolRefused
from chargeresolve_agents import deciding, intake
from chargeresolve_agents.rounds import RoundRefused, deadline
from chargeresolve_agents.wiring import Wired
from chargeresolve_api.auth import InvalidToken, Role, TokenVerifier, User
from chargeresolve_api.dashboard import figures
from chargeresolve_api.samples import Kind, SampleRefused, Samples
from chargeresolve_db.models import Decision, DisputeRun
from chargeresolve_domain.errors import ModelRefused, UpstreamError

Json = dict[str, Any]


@dataclass
class Merchant:
    id: str
    name: str
    wired: Wired
    store: str = ""
    samples: bool = False  # its processor is the simulated one, which opens sample disputes


@dataclass
class Console:
    """What the endpoints use: the token verifier, each merchant's wiring, and Temporal's
    client, connected when first needed (none while Temporal isn't running)."""

    verifier: TokenVerifier
    merchants: dict[str, Merchant]
    temporal_address: str | None = None
    samples: Samples | None = None
    now: Callable[[], datetime] = lambda: datetime.now(UTC)
    _temporal: Client | None = field(default=None, init=False)

    async def temporal(self) -> Client | None:
        if self._temporal is None and self.temporal_address is not None:
            self._temporal = await deciding.temporal(self.temporal_address)
        return self._temporal


router = APIRouter()
bearer = HTTPBearer(auto_error=False)


def _console(request: Request) -> Console:
    console: Console = request.app.state.console
    return console


async def _user(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> User:
    if credentials is None:
        raise HTTPException(401, "Sign in to use the console", {"WWW-Authenticate": "Bearer"})
    try:
        return await _console(request).verifier.user(credentials.credentials)
    except InvalidToken:
        raise HTTPException(
            401, "Your sign-in is not valid; sign in again", {"WWW-Authenticate": "Bearer"}
        ) from None


def needs(role: Role) -> Callable[..., Awaitable[User]]:
    """The signed-in user, who must have `role` (or a higher one)."""

    async def check(user: Annotated[User, Depends(_user)]) -> User:
        if not user.can(role):
            raise HTTPException(403, f"This needs the {role} role")
        return user

    return check


@dataclass(frozen=True)
class Access:
    user: User
    merchant: Merchant


def merchant_needs(role: Role) -> Callable[..., Awaitable[Access]]:
    """The signed-in user, who must have `role` and work on the merchant's disputes."""

    async def check(
        merchant: str, request: Request, user: Annotated[User, Depends(needs(role))]
    ) -> Access:
        found = _console(request).merchants.get(merchant)
        if merchant not in user.merchants or found is None:
            raise HTTPException(403, "You don't work on this merchant's disputes")
        return Access(user, found)

    return check


@router.get("/me")
async def me(request: Request, user: Annotated[User, Depends(needs("analyst"))]) -> Json:
    merchants = _console(request).merchants
    return {
        "username": user.username,
        "name": user.name,
        "role": user.role,
        "merchants": [
            {"id": m.id, "name": m.name, "samples": m.samples}
            for m in sorted(merchants.values(), key=lambda m: m.id)
            if m.id in user.merchants
        ],
    }


@router.get("/merchants/{merchant}/disputes")
async def disputes(
    request: Request, access: Annotated[Access, Depends(merchant_needs("analyst"))]
) -> Json:
    w = access.merchant.wired
    now = _console(request).now()
    rows = await intake.recorded(w.engine, access.merchant.id)
    items = await asyncio.gather(*(_queue_item(w, row["dispute_id"], now) for row in rows))
    items.sort(key=lambda d: (d["seconds_left"] is None, d["seconds_left"] or 0))
    return {"disputes": items}


async def _queue_item(w: Wired, dispute_id: str, now: datetime) -> Json:
    d = await _dispute(w, dispute_id)
    run = await w.rounds.latest(dispute_id)
    latest: Json | None = None
    if run is not None:
        view = await w.rounds.view(run.thread_id)
        made = await w.rounds.decisions(run.thread_id)
        assessment = view.state.get("assessment") or {}
        latest = {
            "thread_id": run.thread_id,
            "round": run.round,
            "status": run.status,
            "outcome": run.outcome,
            "recommendation": assessment.get("recommendation")
            or (made[-1].recommendation if made else None),
            "decided_by": made[-1].decided_by if made else None,
        }
    open_ = d["status"] == "needs_response"
    return {
        "dispute_id": dispute_id,
        "reason_code": d["reason_code"],
        "amount": d["amount"],
        "status": d["status"],
        "deadline": d["evidence_due_by"],
        "seconds_left": int((deadline(d) - now).total_seconds()) if open_ else None,
        "latest_run": latest,
        "awaiting_decision": latest is not None and latest["status"] == "awaiting_approval",
    }


@router.get("/merchants/{merchant}/disputes/{dispute_id}")
async def dispute(
    dispute_id: str,
    request: Request,
    access: Annotated[Access, Depends(merchant_needs("analyst"))],
) -> Json:
    w = access.merchant.wired
    now = _console(request).now()
    d = await _dispute(w, dispute_id)
    runs = await _runs(w, access.merchant.id, dispute_id)
    if not runs:
        return {"dispute": d, "review": None, "runs": [], "choices": []}
    latest = runs[-1]
    view = await w.rounds.view(latest["thread_id"])
    state = view.state
    review = {
        "thread_id": view.thread_id,
        "status": view.status,
        "outcome": view.outcome,
        "assessment": state.get("assessment"),
        "draft": state.get("draft"),
        "review": state.get("review"),
        "evidence": state.get("evidence", []),
        "dropped": state.get("dropped", []),
        "failed_agents": state.get("failed_agents", []),
        "records": {s: r["record"] for s, r in (state.get("records") or {}).items()},
        "incomplete": (state.get("assessment") or {}).get("by") == "incomplete",
        "submission": state.get("submission"),
    }
    return {
        "dispute": d,
        "review": review,
        "runs": runs,
        "choices": deciding.offered(view.status, state, now),
    }


async def _runs(w: Wired, merchant: str, dispute_id: str) -> list[Json]:
    """The dispute's runs, oldest first, each with its decisions."""
    runs_t, made_t = DisputeRun.__table__, Decision.__table__
    async with w.engine.connect() as conn:
        runs = (
            (
                await conn.execute(
                    select(runs_t)
                    .where(runs_t.c.tenant_id == merchant, runs_t.c.dispute_id == dispute_id)
                    .order_by(runs_t.c.round, runs_t.c.run)
                )
            )
            .mappings()
            .all()
        )
        made = (
            await conn.execute(
                select(made_t)
                .where(made_t.c.thread_id.in_([r["thread_id"] for r in runs] or [""]))
                .order_by(made_t.c.decided_at)
            )
        ).mappings()
        decisions: dict[str, list[Json]] = {}
        for x in made:
            decisions.setdefault(x["thread_id"], []).append(
                {
                    "decision": x["decision"],
                    "decided_by": x["decided_by"],
                    "decided_at": x["decided_at"].isoformat(),
                    "reason": x["reason"],
                    "waited_s": x["waited_s"],
                    "recommendation": x["recommendation"],
                    "edited_fields": x["edited_fields"],
                    "warnings": x["warnings"],
                    "answer": x["answer"],
                }
            )
    return [
        {
            "thread_id": r["thread_id"],
            "round": r["round"],
            "run": r["run"],
            "status": r["status"],
            "outcome": r["outcome"],
            "started_at": r["created_at"].isoformat(),
            "decisions": decisions.get(r["thread_id"], []),
        }
        for r in runs
    ]


class DecisionRequest(BaseModel):
    action: str
    reason: str | None = None
    fields: dict[str, Any] | None = None  # an edit's: field name -> {text, sources}


@router.post("/merchants/{merchant}/disputes/{dispute_id}/decisions")
async def decide(
    dispute_id: str,
    body: DecisionRequest,
    request: Request,
    access: Annotated[Access, Depends(merchant_needs("analyst"))],
) -> Json:
    console = _console(request)
    w = access.merchant.wired
    try:
        view = await deciding.decide(
            w,
            await console.temporal(),
            access.merchant.id,
            dispute_id,
            body.action,
            body.fields,
            by=access.user.username,
            reason=(body.reason or "").strip() or None,
        )
    except (RoundRefused, ToolRefused) as exc:
        raise HTTPException(409, {"code": exc.code, "message": exc.message}) from None
    except ModelRefused as exc:  # over a budget or rate: the run stopped, nothing sent
        raise HTTPException(409, {"code": exc.kind, "message": exc.message}) from None
    except (deciding.WorkflowFailed, UpstreamError) as exc:
        raise HTTPException(502, str(exc)) from None
    return {
        "thread_id": view.thread_id,
        "status": view.status,
        "outcome": view.outcome,
        "warnings": list(view.warnings),
        "choices": deciding.offered(view.status, view.state, console.now()),
    }


class SampleRequest(BaseModel):
    kind: Kind


@router.post("/merchants/{merchant}/sample-disputes", status_code=201)
async def sample_dispute(
    request: Request,
    body: SampleRequest,
    access: Annotated[Access, Depends(merchant_needs("analyst"))],
) -> Json:
    """A sample dispute for the demo's visitors; intake finds it within two minutes."""
    samples = _console(request).samples
    if samples is None or not access.merchant.samples:
        raise HTTPException(
            409, {"code": "no_samples", "message": "This merchant's processor opens its own"}
        )
    try:
        return await samples.open(access.merchant.id, access.merchant.store, body.kind)
    except SampleRefused as exc:
        raise HTTPException(409, {"code": exc.code, "message": exc.message}) from None
    except UpstreamError as exc:
        raise HTTPException(502, str(exc)) from None


@router.get("/merchants/{merchant}/dashboard")
async def dashboard(
    request: Request,
    access: Annotated[Access, Depends(merchant_needs("supervisor"))],
    days: Annotated[int, Query(ge=1, le=365)] = 30,
) -> Json:
    console = _console(request)
    return await figures(access.merchant.wired.engine, access.merchant.id, days, console.now())


async def _dispute(w: Wired, dispute_id: str) -> Json:
    """The dispute as the processor shows it now."""
    try:
        found: Json = await w.systems.processor.call("get_dispute", {"dispute_id": dispute_id})
    except ToolRefused as exc:
        status = 404 if exc.code == "not_found" else 409
        raise HTTPException(status, {"code": exc.code, "message": exc.message}) from None
    except UpstreamError as exc:
        raise HTTPException(502, str(exc)) from None
    return found
