"""Who is calling the console's API (DESIGN.md section 10.8).

The console sends the signed-in user's access token from the identity provider (Keycloak
locally). A token is accepted when its signature checks out against the issuer's published
keys and its issuer, audience, and expiry are right. The user's role and merchants come from
their groups in the token's `groups` claim:

  /roles/analyst, /roles/supervisor    the role; a supervisor is also an analyst
  /merchants/<merchant id>             a merchant whose disputes the user works on

A user in several role groups has the higher; one in none has no access.
"""

import time
from dataclasses import dataclass
from typing import Any, Literal, Protocol

import httpx2
import jwt

Role = Literal["analyst", "supervisor"]
ROLES: tuple[Role, ...] = ("analyst", "supervisor")
ROLE_GROUP = "/roles/"
MERCHANT_GROUP = "/merchants/"
KEYS_REFETCH_SECONDS = 60  # at most this often when a token names a key not seen yet
LEEWAY_SECONDS = 30  # allowed clock difference with the issuer


class InvalidToken(Exception):
    pass


@dataclass(frozen=True)
class User:
    id: str
    username: str
    name: str
    role: Role | None
    merchants: frozenset[str]

    def can(self, role: Role) -> bool:
        return self.role is not None and ROLES.index(self.role) >= ROLES.index(role)


class Keys(Protocol):
    async def get(self, key_id: str) -> jwt.PyJWK:
        """Raises InvalidToken if the issuer has no such key."""
        ...


class IssuerKeys:
    """The issuer's signing keys, from its OpenID configuration. Fetched again when a token
    names a key not seen yet (the issuer rotated its keys), at most once a minute."""

    def __init__(self, http: httpx2.AsyncClient, issuer: str):
        self._http = http
        self._issuer = issuer
        self._keys: dict[str, jwt.PyJWK] = {}
        self._fetched_at = 0.0

    async def get(self, key_id: str) -> jwt.PyJWK:
        if key_id not in self._keys and time.monotonic() - self._fetched_at > KEYS_REFETCH_SECONDS:
            await self._fetch()
        try:
            return self._keys[key_id]
        except KeyError:
            raise InvalidToken(f"Unknown signing key {key_id!r}") from None

    async def _fetch(self) -> None:
        try:
            config = await self._http.get(f"{self._issuer}/.well-known/openid-configuration")
            config.raise_for_status()
            keys = await self._http.get(config.json()["jwks_uri"])
            keys.raise_for_status()
        except httpx2.HTTPError as exc:
            raise InvalidToken(f"Couldn't get the signing keys from {self._issuer}") from exc
        self._fetched_at = time.monotonic()
        found = jwt.PyJWKSet.from_dict(keys.json()).keys
        self._keys = {key.key_id: key for key in found if key.key_id}


class TokenVerifier:
    def __init__(self, keys: Keys, issuer: str, audience: str):
        self._keys = keys
        self._issuer = issuer
        self._audience = audience

    async def user(self, token: str) -> User:
        """Raises InvalidToken unless the token is valid."""
        try:
            key_id = jwt.get_unverified_header(token).get("kid")
            if not isinstance(key_id, str):
                raise InvalidToken("The token names no signing key")
            claims: dict[str, Any] = jwt.decode(
                token,
                await self._keys.get(key_id),
                algorithms=["RS256"],
                audience=self._audience,
                issuer=self._issuer,
                leeway=LEEWAY_SECONDS,
                options={"require": ["exp", "iss", "aud", "sub"]},
            )
        except jwt.PyJWTError as exc:
            raise InvalidToken(str(exc)) from exc
        groups = [g for g in claims.get("groups", []) if isinstance(g, str)]
        roles = [r for r in ROLES if f"{ROLE_GROUP}{r}" in groups]
        username = claims.get("preferred_username", claims["sub"])
        return User(
            id=claims["sub"],
            username=username,
            name=claims.get("name", username),
            role=roles[-1] if roles else None,
            merchants=frozenset(
                g.removeprefix(MERCHANT_GROUP) for g in groups if g.startswith(MERCHANT_GROUP)
            ),
        )
