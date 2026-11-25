"""PII out of the logs: install() has every log record from then on, from
any logger, created with card numbers, ID numbers, and passwords removed from its message
and its traceback, and emails and phone numbers masked ([EMAIL], [PHONE]). Done where
records are made rather than in a handler, so no handler (uvicorn's, Temporal's, a test's)
sees the original. Records with nothing to remove are left exactly as they were.
"""

import logging
import traceback
from typing import Any

from chargeresolve_pii.personal import mask
from chargeresolve_pii.prohibited import redact


def install() -> None:
    """For the whole process; installing again does nothing."""
    previous = logging.getLogRecordFactory()
    if getattr(previous, "removes_pii", False):
        return

    def factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
        record = previous(*args, **kwargs)
        _redact(record)
        return record

    factory.removes_pii = True  # type: ignore[attr-defined]
    logging.setLogRecordFactory(factory)


def _redact(record: logging.LogRecord) -> None:
    try:
        message = record.getMessage()
    except Exception:  # a bad format string: logging reports it later, as it always does
        return
    cleaned = _clean(message)
    if cleaned != message:
        record.msg, record.args = cleaned, ()
    if record.exc_info and record.exc_info[1] is not None:
        text = "".join(traceback.format_exception(*record.exc_info)).rstrip("\n")
        cleaned = _clean(text)
        if cleaned != text:
            record.exc_text = cleaned  # formatters use it instead of formatting the traceback


def _clean(text: str) -> str:
    return mask(redact(text).text)
