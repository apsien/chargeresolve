"""Log records are created without prohibited data, and with emails and phone numbers
masked, in their message and their traceback."""

import logging
from collections.abc import Iterator

import pytest

from chargeresolve_pii import logs

CARD = "4111 1111 1111 1111"


@pytest.fixture
def installed() -> Iterator[None]:
    original = logging.getLogRecordFactory()
    logs.install()
    logs.install()  # again: once is enough
    yield
    logging.setLogRecordFactory(original)


def test_messages_and_tracebacks_are_logged_without_prohibited_data(
    installed: None, caplog: pytest.LogCaptureFixture
) -> None:
    logger = logging.getLogger("test.pii")
    with caplog.at_level(logging.INFO):
        logger.info("Customer said: %s", f"my card is {CARD}, password: hunter2")
        try:
            raise ValueError(f"could not parse {CARD}")
        except ValueError:
            logger.exception("Turn failed")

    text = caplog.text
    assert CARD not in text and "hunter2" not in text
    assert "Customer said: my card is [REDACTED_CARD], password: [REDACTED_PASSWORD]" in text
    assert "ValueError: could not parse [REDACTED_CARD]" in text


def test_emails_and_phone_numbers_are_masked(
    installed: None, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO):
        logging.getLogger("test.pii").warning(
            "No customer for %s (%s), order %s", "jane.doe@example.com", "415-555-0132", "LO-101631"
        )

    assert caplog.records[0].getMessage() == "No customer for [EMAIL] ([PHONE]), order LO-101631"


def test_other_records_are_left_as_they_were(
    installed: None, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO):
        logging.getLogger("test.pii").info("Order %s refunded %s", "LO-101631", "$120.00")

    (record,) = caplog.records
    assert record.args == ("LO-101631", "$120.00")  # formatters that use args still can
    assert record.getMessage() == "Order LO-101631 refunded $120.00"
