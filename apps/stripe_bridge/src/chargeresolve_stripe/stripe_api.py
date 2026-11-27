"""The few calls the bridge makes to Stripe, as plain dicts: a port, so the tests can fake
Stripe. The real one uses Stripe's Python library with the merchant's test key, in a thread,
since the library's calls block."""

import asyncio
import io
from collections.abc import Callable
from typing import Any, Protocol, TypeVar

import stripe

Json = dict[str, Any]
T = TypeVar("T")


class StripeApi(Protocol):
    async def list_disputes(self, created_gte: int | None) -> list[Json]:
        """Every dispute created at or after the time (Unix seconds), with its charge."""
        ...

    async def get_dispute(self, dispute_id: str) -> Json:
        """The dispute, with its charge expanded."""
        ...

    async def update_dispute(self, dispute_id: str, params: Json, idempotency_key: str) -> Json:
        """Updates the dispute (evidence, metadata, submit) and returns it, charge expanded."""
        ...

    async def close_dispute(self, dispute_id: str) -> Json:
        """Accepts the dispute: Stripe makes it lost."""
        ...

    async def get_charge(self, charge_id: str) -> Json: ...

    async def charges_by_card(self, fingerprint: str) -> list[Json]:
        """The charges on the card with this fingerprint, newest first (Stripe's search)."""
        ...

    async def upload(self, name: str, pdf: bytes) -> str:
        """Uploads a PDF as dispute evidence; returns the file's id."""
        ...


class NotFound(Exception):
    pass


class StripeFailed(Exception):
    """Stripe refused or couldn't answer; the message is Stripe's."""


class LiveStripe:
    """Stripe's API with a test-mode secret key (sk_test_...); a live key is refused."""

    def __init__(self, secret_key: str):
        if not secret_key.startswith("sk_test_"):
            raise ValueError("Only a Stripe test-mode key (sk_test_...) is accepted")
        self._client = stripe.StripeClient(secret_key, max_network_retries=2)

    async def list_disputes(self, created_gte: int | None) -> list[Json]:
        params: Any = {"limit": 100, "expand": ["data.charge"]}
        if created_gte is not None:
            params["created"] = {"gte": created_gte}

        def every() -> list[Json]:
            page = self._client.v1.disputes.list(params)
            return [d.to_dict() for d in page.auto_paging_iter()]

        return await self._call(every)

    async def get_dispute(self, dispute_id: str) -> Json:
        return await self._call(
            lambda: self._client.v1.disputes.retrieve(dispute_id, {"expand": ["charge"]}).to_dict()
        )

    async def update_dispute(self, dispute_id: str, params: Json, idempotency_key: str) -> Json:
        expanded: Any = {**params, "expand": ["charge"]}
        return await self._call(
            lambda: self._client.v1.disputes.update(
                dispute_id, expanded, {"idempotency_key": idempotency_key}
            ).to_dict()
        )

    async def close_dispute(self, dispute_id: str) -> Json:
        return await self._call(
            lambda: self._client.v1.disputes.close(dispute_id, {"expand": ["charge"]}).to_dict()
        )

    async def get_charge(self, charge_id: str) -> Json:
        return await self._call(lambda: self._client.v1.charges.retrieve(charge_id).to_dict())

    async def charges_by_card(self, fingerprint: str) -> list[Json]:
        query = f"payment_method_details.card.fingerprint:'{fingerprint}'"
        return await self._call(
            lambda: [
                c.to_dict()
                for c in self._client.v1.charges.search({"query": query, "limit": 25}).data
            ]
        )

    async def upload(self, name: str, pdf: bytes) -> str:
        def create() -> str:
            file = io.BytesIO(pdf)
            file.name = name
            params: Any = {"purpose": "dispute_evidence", "file": file}
            return str(self._client.v1.files.create(params).id)

        return await self._call(create)

    @staticmethod
    async def _call(fn: Callable[[], T]) -> T:
        try:
            return await asyncio.to_thread(fn)
        except stripe.InvalidRequestError as exc:
            if exc.http_status == 404:
                raise NotFound(str(exc.user_message or exc)) from None
            raise StripeFailed(str(exc.user_message or exc)) from None
        except stripe.StripeError as exc:
            raise StripeFailed(str(exc.user_message or exc)) from None
