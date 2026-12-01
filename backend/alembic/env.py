"""Migration credentials are supplied separately from tenant runtime credentials."""

import os

from alembic import context
from sqlalchemy import create_engine
from app.persistence.models import Base


def run() -> None:
    url = os.environ["KVM_MIGRATION_DATABASE_URL"]
    engine = create_engine(url)
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=Base.metadata, compare_type=True)
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


run()
