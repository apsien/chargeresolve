"""The simulated payment processor's API: a merchant's charges and disputes, submitting
evidence for a dispute (decided at once by the simple issuer), and accepting one.

Modelled on processors' dispute APIs: a dispute has a reason code and a deadline for
evidence; evidence is a set of named fields, each text with the sources it rests on; it can
be submitted once. Its MCP server (mcp_server.py) is what ChargeResolve's agents call.
"""

import contextlib
import hashlib
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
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
from chargeresolve_processor.settings import Settings

Json = dict[str, Any]


class Submission(BaseModel):
    evidence: Evidence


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
    def list_disputes(merchant: str, created_after: datetime | None = None) -> Json:
        d = schema.disputes
        query = select(d).where(d.c.merchant == merchant).order_by(d.c.created_at, d.c.id)
        if created_after is not None:
            query = query.where(d.c.created_at > created_after)
        with engine.connect() as conn:
            rows = conn.execute(query).mappings().all()
        return {"disputes": [_dispute(row) for row in rows]}

    @app.get("/merchants/{merchant}/disputes/{dispute_id}")
    def get_dispute(merchant: str, dispute_id: str) -> Json:
        with engine.connect() as conn:
            return _dispute(_find_dispute(conn, merchant, dispute_id))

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
                    .limit(10)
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
            stored = conn.execute(select(s).where(s.c.dispute_id == dispute_id)).mappings().first()
            if stored is not None:
                if stored["idempotency_key"] != idempotency_key:
                    raise Refused("already_submitted", "Evidence was already submitted.")
                if stored["evidence_hash"] != evidence_hash:
                    raise Refused(
                        "idempotency_key_reused", "This key was used for different evidence."
                    )
                return _dispute(dispute)
            if dispute["status"] != "needs_response":
                raise Refused("not_open", f"The dispute is {dispute['status']}.")
            if now > dispute["evidence_due_by"]:
                raise Refused("deadline_passed", "The deadline for evidence has passed.")
            claimed = conn.execute(
                insert(s)
                .values(
                    dispute_id=dispute_id,
                    idempotency_key=idempotency_key,
                    evidence_hash=evidence_hash,
                    evidence=evidence,
                    submitted_at=now,
                )
                .on_conflict_do_nothing()
                .returning(s.c.dispute_id)
            ).first()
            if claimed is None:  # the key was used for another dispute
                raise Refused("idempotency_key_reused", "This key was used for another dispute.")
            rule = conn.execute(select(p.c.rule).where(p.c.dispute_id == dispute_id)).scalar_one()
            outcome = issuer.decide(dispute_id, rule, evidence, settings.issuer_noise)
            conn.execute(
                d.update().where(d.c.id == dispute_id).values(status=outcome, decided_at=now)
            )
            return _dispute(_find_dispute(conn, merchant, dispute_id))

    @app.post("/merchants/{merchant}/disputes/{dispute_id}/accept")
    def accept_dispute(merchant: str, dispute_id: str) -> Json:
        d = schema.disputes
        with engine.begin() as conn:
            dispute = _find_dispute(conn, merchant, dispute_id, for_update=True)
            if dispute["status"] == "accepted":
                return _dispute(dispute)
            if dispute["status"] != "needs_response":
                raise Refused("not_open", f"The dispute is {dispute['status']}.")
            conn.execute(
                d.update()
                .where(d.c.id == dispute_id)
                .values(status="accepted", decided_at=datetime.now(UTC))
            )
            return _dispute(_find_dispute(conn, merchant, dispute_id))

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


def _dispute(row: Any) -> Json:
    return {
        "id": row["id"],
        "charge_id": row["charge_id"],
        "order_id": row["order_id"],
        "amount_cents": row["amount_cents"],
        "currency": row["currency"],
        "reason_code": row["reason_code"],
        "reason": REASONS.get(row["reason_code"], ""),
        "status": row["status"],
        "created_at": row["created_at"].isoformat(),
        "evidence_due_by": row["evidence_due_by"].isoformat(),
        "decided_at": row["decided_at"].isoformat() if row["decided_at"] else None,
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
        "created_at": row["created_at"].isoformat(),
    }


telemetry.setup("chargeresolve-processor")
app = create_app()
