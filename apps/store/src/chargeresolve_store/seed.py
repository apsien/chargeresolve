"""Create (or rebuild) the store's database from a generated dataset. `make seed` calls this
with the disputes' facts planted (chargeresolve_processor.seed)."""

from sqlalchemy import Engine, create_engine, make_url, text

from chargeresolve_store import schema
from chargeresolve_store.generator import Dataset


def ensure_database(database_url: str) -> None:
    url = make_url(database_url)
    admin = create_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        exists = conn.execute(
            text("SELECT 1 FROM pg_database WHERE datname = :name"), {"name": url.database}
        ).first()
        if not exists:
            conn.execute(text(f'CREATE DATABASE "{url.database}"'))
    admin.dispose()


def load(engine: Engine, datasets: list[Dataset]) -> None:
    schema.metadata.drop_all(engine)
    schema.metadata.create_all(engine)
    tables = (
        "products",
        "policies",
        "customers",
        "orders",
        "order_lines",
        "order_policies",
        "fulfillments",
        "tracking_events",
        "refunds",
        "returns",
    )
    with engine.begin() as conn:
        for name in tables:
            rows = [row for dataset in datasets for row in getattr(dataset, name)]
            if rows:
                conn.execute(schema.metadata.tables[name].insert(), rows)
