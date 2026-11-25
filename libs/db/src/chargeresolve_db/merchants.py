"""Writes the merchants in config/merchants/<id>/merchant.yaml to the database: new ones
are added and names updated. Merchants no longer in the config are left as they are.

uv run python -m chargeresolve_db.merchants
"""

from pathlib import Path

import yaml
from sqlalchemy import Engine, create_engine
from sqlalchemy.dialects.postgresql import insert

from chargeresolve_db.models import Merchant
from chargeresolve_db.settings import Settings

MERCHANTS_DIR = Path("config/merchants")


def load(merchants_dir: Path) -> dict[str, str]:
    """Merchant id -> name, from each merchant's merchant.yaml. The id must match its folder."""
    merchants = {}
    for path in sorted(merchants_dir.glob("*/merchant.yaml")):
        data = yaml.safe_load(path.read_text())
        if data["id"] != path.parent.name:
            raise ValueError(f"{path}: id {data['id']!r} doesn't match its folder")
        merchants[data["id"]] = str(data["name"])
    return merchants


def sync(engine: Engine, merchants: dict[str, str]) -> None:
    with engine.begin() as conn:
        for merchant_id, name in merchants.items():
            statement = insert(Merchant).values(id=merchant_id, name=name)
            conn.execute(
                statement.on_conflict_do_update(index_elements=["id"], set_={"name": name})
            )


def main() -> None:
    merchants = load(MERCHANTS_DIR)
    engine = create_engine(Settings().database_url)
    sync(engine, merchants)
    engine.dispose()
    print(f"Merchants: {', '.join(merchants) or 'none'}")


if __name__ == "__main__":
    main()
