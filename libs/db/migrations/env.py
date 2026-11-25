from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine

from chargeresolve_db.models import Base
from chargeresolve_db.settings import Settings

if context.config.config_file_name is not None:
    fileConfig(context.config.config_file_name, disable_existing_loggers=False)

# Tests pass a URL via config attributes; otherwise use the settings.
url = context.config.attributes.get("database_url") or Settings().database_url


def run_migrations() -> None:
    engine = create_engine(url)
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=Base.metadata)
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


run_migrations()
