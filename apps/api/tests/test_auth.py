"""A sign-in token is accepted only when its signature, issuer, audience, and expiry check
out; the role and merchants come from its groups."""

import time

import pytest
from api_tokens import ISSUER, token, verifier

from chargeresolve_api.auth import InvalidToken

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


async def test_a_good_token_gives_the_user_their_role_and_merchants() -> None:
    groups = ("/roles/supervisor", "/roles/analyst", "/merchants/a", "/merchants/b", "/other")

    user = await verifier().user(token("alex", groups))

    assert (user.username, user.name, user.role) == ("alex", "Alex", "supervisor")
    assert user.merchants == frozenset({"a", "b"})
    assert user.can("analyst") and user.can("supervisor")


async def test_without_a_role_group_the_user_can_do_nothing() -> None:
    user = await verifier().user(token(groups=("/merchants/a",)))

    assert user.role is None and not user.can("analyst")


@pytest.mark.parametrize(
    "changes",
    [
        {"exp": int(time.time()) - 120},  # expired, past the leeway
        {"iss": ISSUER + "-other"},
        {"aud": "another-api"},
        {"kid": "another-key"},
    ],
    ids=["expired", "issuer", "audience", "key"],
)
async def test_a_bad_token_is_refused(changes: dict[str, object]) -> None:
    with pytest.raises(InvalidToken):
        await verifier().user(token(**changes))


async def test_a_token_signed_with_another_key_is_refused() -> None:
    good = token()
    head, body, signature = good.split(".")
    forged = f"{head}.{body}.{signature[::-1]}"

    with pytest.raises(InvalidToken):
        await verifier().user(forged)
