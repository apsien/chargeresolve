"""Encryption of personal data at rest: Fernet (AES-128-CBC with an
HMAC-SHA256 check), from the cryptography library. A changed or truncated value, or the
wrong key, fails to decrypt rather than giving wrong data.

The key (PII_ENCRYPTION_KEY) is set once per process at startup, with use_key; the
database's encrypted columns (chargeresolve_db.models) use it.
"""

import json
from typing import Any

from cryptography.fernet import Fernet

_fernet: Fernet | None = None


def use_key(key: str | None) -> None:
    """Raises ValueError for a key that isn't one (generate_key makes one). None: no key, so
    nothing can be encrypted or decrypted."""
    global _fernet
    _fernet = Fernet(key) if key is not None else None


def generate_key() -> str:
    return Fernet.generate_key().decode()


def encrypt_json(value: Any) -> bytes:
    return _key().encrypt(json.dumps(value).encode())


def decrypt_json(token: bytes) -> Any:
    """Raises cryptography.fernet.InvalidToken for a wrong key or a changed value."""
    return json.loads(_key().decrypt(token))


def _key() -> Fernet:
    if _fernet is None:
        raise RuntimeError("No PII encryption key: PII_ENCRYPTION_KEY is not set")
    return _fernet
