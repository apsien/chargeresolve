"""The simulated payment processor's API: a merchant's charges and disputes, submitting
evidence for a dispute (decided by the simple issuer), and accepting one.

Statuses are Stripe's: needs_response, under_review, won, lost. A submission is under_review
until the issuer's review time has passed (ISSUER_DELAY_S), then won or lost. A lost first
round of a reason code that allows it (SECOND_ROUND_REASON_CODES) is reopened instead:
needs_response again, round 2, with a new deadline. Accepting makes a dispute lost, closed by
the merchant; a dispute past its deadline with no response reads as lost, closed by the
deadline.

Modelled on processors' dispute APIs: a dispute has a reason code and a deadline for
evidence; evidence is a set of named fields, each text with the sources it rests on; it can
be submitted once. Its MCP server (mcp_server.py) is what ChargeResolve's agents call.
"""

import contextlib
import hashlib
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import Engine, create_engine, select
from sqlalchemy.dialects.postgresql import insert
from starlette.applications import Starlette

import chargeresolve_telemetry as telemetry
from chargeresolve_processor import issuer, schema
from chargeresolve_processor.mcp_server import create_mcp_app
from chargeresolve_processor.models import REASONS, Evidence
from chargeresolve_processor.open import SAMPLE_LIMIT, awaiting_recent, open_dispute
from chargeresolve_processor.seed import EVIDENCE_DAYS, MERCHANT, SCENARIOS
from chargeresolve_processor.settings import Settings

Json = dict[str, Any]


class Submission(BaseModel):
    evidence: Evidence


class Sample(BaseModel):
    scenario: str


class Refused(Exception):
    """The processor refuses: 409 with a code, and nothing is changed."""

    def __init__(self, code: str, message: str):
        self.code, self.message = code, message


def create_app(settings: Settings | None = None, engine: Engine | None = None) -> FastAPI:
    settings = settings or Settings()
    engine = engine or create_engine(settings.database_url, pool_pre_ping=True)
    telemetry.instrument_engine(engine)
    mcp_app: Starlette | None = None

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if mcp_app is None:
            yield
            return
        async with mcp_app.router.lifespan_context(mcp_app):
            yield

    app = FastAPI(title="Payment processor API (simulated)", lifespan=lifespan)
    telemetry.instrument_app(app)

    @app.exception_handler(Refused)
    async def refused(request: Request, exc: Refused) -> JSONResponse:
        return JSONResponse({"error": {"code": exc.code, "message": exc.message}}, 409)

    if settings.mcp_tokens:
        mcp_app = create_mcp_app(app, settings.mcp_tokens)
        app.mount("/mcp", mcp_app)

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok", "version": telemetry.VERSION}

    @app.get("/merchants/{merchant}/disputes")
    def list_disputes(merchant: str, created_since: datetime | None = None) -> Json:
        d = schema.disputes
        query = select(d).where(d.c.merchant == merchant).order_by(d.c.created_at, d.c.id)
        if created_since is not None:
            query = query.where(d.c.created_at >= created_since)
        now = datetime.now(UTC)
        with engine.begin() as conn:
            rows = conn.execute(query).mappings().all()
            advanced = [_advance(conn, row, settings, now) for row in rows]
            return {"disputes": [_dispute(conn, row, now) for row in advanced]}

    @app.get("/merchants/{merchant}/disputes/{dispute_id}")
    def get_dispute(merchant: str, dispute_id: str) -> Json:
        now = datetime.now(UTC)
        with engine.begin() as conn:
            row = _advance(conn, _find_dispute(conn, merchant, dispute_id), settings, now)
            return _dispute(conn, row, now)

    @app.get("/merchants/{merchant}/charges/{charge_id}")
    def get_charge(merchant: str, charge_id: str) -> Json:
        c, d = schema.charges, schema.disputes
        with engine.connect() as conn:
            row = (
                conn.execute(select(c).where(c.c.merchant == merchant, c.c.id == charge_id))
                .mappings()
                .first()
            )
            if row is None:
                raise HTTPException(404, "charge not found")
            others = (
                conn.execute(
                    select(c)
                    .where(
                        c.c.merchant == merchant,
                        c.c.card_fingerprint == row["card_fingerprint"],
                        c.c.id != charge_id,
                    )
                    .order_by(c.c.created_at.desc())
                    .limit(25)
                )
                .mappings()
                .all()
            )
            disputed = set(
                conn.execute(
                    select(d.c.charge_id).where(d.c.charge_id.in_([o["id"] for o in others]))
                ).scalars()
            )
        return {
            **_charge(row),
            "other_charges_same_card": [
                {**_charge(other), "disputed": other["id"] in disputed} for other in others
            ],
        }

    # A sample dispute for the console's "Open a sample dispute" (DESIGN.md section 6.2): a
    # copy of the scenario's first seeded one within its AMOUNTS (open.py), opened now; at
    # most SAMPLE_LIMIT of the merchant's disputes opened in the last day may still need a
    # response. Reached only by ChargeResolve's services, never from outside.
    @app.post("/merchants/{merchant}/disputes", status_code=201)
    def open_sample(merchant: str, body: Sample) -> Json:
        if merchant != MERCHANT:
            raise HTTPException(404, "merchant not found")
        if body.scenario not in SCENARIOS:
            raise HTTPException(422, f"unknown scenario {body.scenario!r}")
        now = datetime.now(UTC)
        with engine.begin() as conn:
            if awaiting_recent(conn, now) >= SAMPLE_LIMIT:
                raise Refused(
                    "too_many",
                    f"{SAMPLE_LIMIT} disputes opened today still need a response: decide one first",
                )
            try:
                dispute_id = open_dispute(
                    conn, body.scenario, timedelta(days=EVIDENCE_DAYS), now, by_amount=True
                )
            except LookupError as exc:
                raise Refused("not_seeded", str(exc)) from None
            d = schema.disputes
            row = conn.execute(select(d).where(d.c.id == dispute_id)).mappings().one()
        return {
            "dispute_id": dispute_id,
            "order_id": row["order_id"],
            "reason_code": row["reason_code"],
            "created_at": row["created_at"].isoformat(),
        }

    @app.post("/merchants/{merchant}/disputes/{dispute_id}/evidence")
    def submit_evidence(
        merchant: str,
        dispute_id: str,
        body: Submission,
        idempotency_key: str = Header(min_length=1, max_length=200),
    ) -> Json:
        """Submits the evidence once and returns the issuer's decision. The same key and the
        same evidence again returns the first result; anything else is refused."""
        evidence = body.evidence.model_dump(exclude_none=True)
        if not evidence:
            raise Refused("invalid_request", "The evidence has no fields.")
        evidence_hash = hashlib.sha256(json.dumps(evidence, sort_keys=True).encode()).hexdigest()
        d, s, p = schema.disputes, schema.submissions, schema.planted
        now = datetime.now(UTC)
        with engine.begin() as conn:
            dispute = _find_dispute(conn, merchant, dispute_id, for_update=True)
            dispute = _advance(conn, dispute, settings, now)
            by_key = (
                conn.execute(
                    select(s).where(
                        s.c.merchant == merchant, s.c.idempotency_key == idempotency_key
                    )
                )
                .mappings()
                .first()
            )
            if by_key is not None:
                if by_key["dispute_id"] != dispute_id:
                    raise Refused(
                        "idempotency_key_reused", "This key was used for another dispute."
                    )
                if by_key["evidence_hash"] != evidence_hash:
                    raise Refused(
                        "idempotency_key_reused", "This key was used for different evidence."
                    )
                return _dispute(conn, dispute, now)
            if _submission(conn, dispute_id, dispute["round"]) is not None:
                raise Refused("already_submitted", "Evidence was already submitted.")
            _refuse_unless_open(dispute, now)
            rule = conn.execute(select(p.c.rule).where(p.c.dispute_id == dispute_id)).scalar_one()
            by_rules, outcome = issuer.decide(
                dispute_id, rule, evidence, evidence_hash, settings.issuer_noise
            )
            conn.execute(
                insert(s).values(
                    merchant=merchant,
                    idempotency_key=idempotency_key,
                    dispute_id=dispute_id,
                    round=dispute["round"],
                    evidence_hash=evidence_hash,
                    evidence=evidence,
                    decision_by_rules=by_rules,
                    decision=outcome,
                    submitted_at=now,
                )
            )
            # under_review until the issuer's review time has passed (none: decided at once).
            conn.execute(d.update().where(d.c.id == dispute_id).values(status="under_review"))
            row = _find_dispute(conn, merchant, dispute_id)
            return _dispute(conn, _advance(conn, row, settings, now), now)

    @app.post("/merchants/{merchant}/disputes/{dispute_id}/accept")
    def accept_dispute(merchant: str, dispute_id: str) -> Json:
        """Accepts the dispute: lost, closed by the merchant. Accepting it again returns it
        unchanged; a dispute closed any other way is refused."""
        d = schema.disputes
        now = datetime.now(UTC)
        with engine.begin() as conn:
            dispute = _find_dispute(conn, merchant, dispute_id, for_update=True)
            dispute = _advance(conn, dispute, settings, now)
            _, closed_by = _status(dispute, now)
            if closed_by == "merchant":
                return _dispute(conn, dispute, now)
            _refuse_unless_open(dispute, now)
            conn.execute(
                d.update()
                .where(d.c.id == dispute_id)
                .values(status="lost", closed_by="merchant", decided_at=now)
            )
            return _dispute(conn, _find_dispute(conn, merchant, dispute_id), now)

    return app


def _find_dispute(conn: Any, merchant: str, dispute_id: str, for_update: bool = False) -> Any:
    d = schema.disputes
    query = select(d).where(d.c.merchant == merchant, d.c.id == dispute_id)
    if for_update:
        query = query.with_for_update()
    row = conn.execute(query).mappings().first()
    if row is None:
        raise HTTPException(404, "dispute not found")
    return row


def _status(row: Any, now: datetime) -> tuple[str, str | None]:
    """The dispute's status and who closed it: an open dispute past its deadline is lost,
    closed by the deadline."""
    if row["status"] == "needs_response" and now > row["evidence_due_by"]:
        return "lost", "deadline"
    return row["status"], row["closed_by"]


def _refuse_unless_open(row: Any, now: datetime) -> None:
    if row["status"] == "needs_response" and now > row["evidence_due_by"]:
        raise Refused("deadline_passed", "The deadline for evidence has passed.")
    if row["status"] != "needs_response":
        raise Refused("not_open", f"The dispute is {row['status']}.")


def _advance(conn: Any, row: Any, settings: Settings, now: datetime) -> Any:
    """The dispute once the issuer has decided its round's submission, when the review time
    has passed: won or lost, or, for a lost first round its reason code allows, reopened as
    round 2 with a new deadline. Recorded, so it reads the same from then on."""
    if row["status"] != "under_review":
        return row
    submitted = _submission(conn, row["id"], row["round"])
    decided_at = submitted["submitted_at"] + timedelta(seconds=settings.issuer_delay_s)
    if now < decided_at:
        return row
    reopen = (
        submitted["decision"] == "lost"
        and row["round"] == 1
        and row["reason_code"] in settings.second_round_reason_codes
    )
    values: Json = (
        {
            "round": 2,
            "status": "needs_response",
            "closed_by": None,
            "evidence_due_by": decided_at + timedelta(days=settings.second_round_days),
        }
        if reopen
        else {"status": submitted["decision"], "closed_by": "issuer", "decided_at": decided_at}
    )
    d = schema.disputes
    conn.execute(d.update().where(d.c.id == row["id"]).values(**values))
    return _find_dispute(conn, row["merchant"], row["id"])


def _submission(conn: Any, dispute_id: str, round_: int) -> Any:
    """The submission for the dispute's round, if any."""
    s = schema.submissions
    query = select(s).where(s.c.dispute_id == dispute_id, s.c.round == round_)
    return conn.execute(query).mappings().first()


def _dispute(conn: Any, row: Any, now: datetime) -> Json:
    status, closed_by = _status(row, now)
    submitted = _submission(conn, row["id"], row["round"])
    return {
        "id": row["id"],
        "round": row["round"],
        "charge_id": row["charge_id"],
        "order_id": row["order_id"],
        "amount_cents": row["amount_cents"],
        "currency": row["currency"],
        "reason_code": row["reason_code"],
        "reason": REASONS.get(row["reason_code"], ""),
        "status": status,
        "closed_by": closed_by,
        "submission": (
            {
                "idempotency_key": submitted["idempotency_key"],
                "submitted_at": submitted["submitted_at"].isoformat(),
            }
            if submitted is not None
            else None
        ),
        "created_at": row["created_at"].isoformat(),
        "evidence_due_by": row["evidence_due_by"].isoformat(),
        "decided_at": (
            row["decided_at"].isoformat()
            if row["decided_at"]
            else row["evidence_due_by"].isoformat()
            if closed_by == "deadline"
            else None
        ),
    }


def _charge(row: Any) -> Json:
    return {
        "id": row["id"],
        "order_id": row["order_id"],
        "amount_cents": row["amount_cents"],
        "refunded_cents": row["refunded_cents"],
        "currency": row["currency"],
        "card_brand": row["card_brand"],
        "card_last4": row["card_last4"],
        "card_fingerprint": row["card_fingerprint"],
        "address_check": row["address_check"],
        "cvc_check": row["cvc_check"],
        "ip_address": row["ip_address"],
        "created_at": row["created_at"].isoformat(),
    }


telemetry.setup("chargeresolve-processor")
app = create_app()
