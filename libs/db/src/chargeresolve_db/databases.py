"""Creates the simulated systems' databases beside ChargeResolve's own, on the same server, if
they're missing: locally infra/compose/postgres/init.sql does it when Postgres is first
started; on AWS this runs as a one-off task before the migrations (make aws-up).

python -m chargeresolve_db.databases
"""

from collections.abc import Iterable

from sqlalchemy import create_engine, text

from chargeresolve_db.settings import Settings

SIMULATED = ("store", "processor", "carrier", "support")


def create(database_url: str, names: Iterable[str] = SIMULATED) -> list[str]:
    """Creates each database that doesn't exist yet; returns the ones it created."""
    engine = create_engine(database_url, isolation_level="AUTOCOMMIT")
    created = []
    try:
        with engine.connect() as conn:
            for name in names:
                exists = conn.scalar(
                    text("SELECT 1 FROM pg_database WHERE datname = :name"), {"name": name}
                )
                if not exists:
                    conn.execute(text(f'CREATE DATABASE "{name}"'))
                    created.append(name)
    finally:
        engine.dispose()
    return created


def main() -> None:
    created = create(Settings().database_url)
    print(f"Databases created: {', '.join(created) or 'none (all there)'}")


if __name__ == "__main__":
    main()
