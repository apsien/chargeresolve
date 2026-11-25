"""Encryption at rest: values come back as they went in, only with the same key, and a
changed value is refused rather than read wrong."""

from collections.abc import Iterator

import pytest
from cryptography.fernet import InvalidToken

from chargeresolve_pii import crypto

VALUE = {"[EMAIL_1]": "jane.doe@example.com", "[PHONE_1]": "415-555-0132"}


@pytest.fixture
def key() -> Iterator[str]:
    """A key for the test; the run's key afterwards."""
    previous = crypto._fernet
    key = crypto.generate_key()
    crypto.use_key(key)
    yield key
    crypto._fernet = previous


def test_a_value_comes_back_as_it_went_in(key: str) -> None:
    token = crypto.encrypt_json(VALUE)

    assert b"jane.doe" not in token and b"555" not in token
    assert crypto.decrypt_json(token) == VALUE


def test_another_key_cant_read_it(key: str) -> None:
    token = crypto.encrypt_json(VALUE)
    crypto.use_key(crypto.generate_key())

    with pytest.raises(InvalidToken):
        crypto.decrypt_json(token)


def test_a_changed_value_is_refused(key: str) -> None:
    token = bytearray(crypto.encrypt_json(VALUE))
    token[-5] = ord("A") if token[-5] != ord("A") else ord("B")

    with pytest.raises(InvalidToken):
        crypto.decrypt_json(bytes(token))


def test_without_a_key_nothing_is_encrypted(key: str) -> None:
    crypto.use_key(None)

    with pytest.raises(RuntimeError, match="PII_ENCRYPTION_KEY"):
        crypto.encrypt_json(VALUE)


def test_a_key_that_isnt_one_is_refused(key: str) -> None:
    with pytest.raises(ValueError):
        crypto.use_key("not a key")
