"""The simulated systems' databases, created once beside ChargeResolve's own."""

import uuid
from collections.abc import Callable

from sqlalchemy import create_engine, make_url, text

from chargeresolve_db.databases import create


def test_missing_databases_are_created_and_existing_ones_left(
    make_database: Callable[[str], str],
) -> None:
    url = make_database("chargeresolve_databases_test")
    names = [f"cr_test_{uuid.uuid4().hex[:8]}" for _ in range(2)]
    try:
        assert create(url, names) == names
        assert create(url, names) == []
    finally:
        engine = create_engine(url, isolation_level="AUTOCOMMIT")
        with engine.connect() as conn:
            for name in names:
                conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        engine.dispose()
    assert make_url(url).database == "chargeresolve_databases_test"
