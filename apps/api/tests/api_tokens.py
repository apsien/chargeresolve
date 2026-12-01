"""Sign-in tokens for the API's tests: signed with a test key, as Keycloak signs them."""

import time
from typing import Any

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

from chargeresolve_api.auth import InvalidToken, TokenVerifier

ISSUER = "http://keycloak.test/realms/chargeresolve"
AUDIENCE = "chargeresolve-api"
KEY_ID = "test-key"
PRIVATE = rsa.generate_private_key(public_exponent=65537, key_size=2048)


class StaticKeys:
    async def get(self, key_id: str) -> jwt.PyJWK:
        if key_id != KEY_ID:
            raise InvalidToken(f"Unknown signing key {key_id!r}")
        return jwt.PyJWK.from_dict(
            {
                **jwt.algorithms.RSAAlgorithm.to_jwk(PRIVATE.public_key(), as_dict=True),
                "kid": KEY_ID,
                "alg": "RS256",
                "use": "sig",
            }
        )


def verifier() -> TokenVerifier:
    return TokenVerifier(StaticKeys(), ISSUER, AUDIENCE)


def token(
    username: str = "sam",
    groups: tuple[str, ...] = ("/roles/analyst", "/merchants/larkfield-outdoor"),
    **changes: Any,
) -> str:
    now = int(time.time())
    claims = {
        "sub": f"id-{username}",
        "preferred_username": username,
        "name": username.title(),
        "iss": ISSUER,
        "aud": AUDIENCE,
        "iat": now,
        # An hour: test_api.py makes its tokens when the tests load, and a slow full run
        # reached them after five minutes. Expiry itself is tested with its own exp.
        "exp": now + 3600,
        "groups": list(groups),
    }
    key_id = changes.pop("kid", KEY_ID)
    claims.update(changes)
    return jwt.encode(claims, PRIVATE, algorithm="RS256", headers={"kid": key_id})


def bearer(**kwargs: Any) -> dict[str, str]:
    return {"Authorization": f"Bearer {token(**kwargs)}"}
