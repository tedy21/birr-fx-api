from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine, pool, text

from app.config import get_settings
from app.db import MIGRATION_LOCK_ID
from app.models import Base

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# Autogenerate compares the database with these tables.
target_metadata = Base.metadata

# A migration that waits for a lock also makes every later query on that table wait.
# So give up quickly instead. The migration can simply be run again.
LOCK_TIMEOUT = "10s"


def get_database_url() -> str:
    return get_settings().database_url.get_secret_value()


def run_migrations_offline() -> None:
    """Print the SQL instead of running it: `alembic upgrade head --sql`."""
    context.configure(
        url=get_database_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Connect to the database and run the migrations."""
    engine = create_engine(
        get_database_url(),
        poolclass=pool.NullPool,
        connect_args={
            "connect_timeout": 10,  # Seconds.
            "options": f"-c lock_timeout={LOCK_TIMEOUT}",
        },
    )
    with engine.connect() as connection:
        # Two deployments at once take turns. The second one then finds nothing to do,
        # or gives up after LOCK_TIMEOUT. The lock belongs to the connection, so it ends
        # with it, even after a crash.
        connection.execute(
            text("SELECT pg_advisory_lock(:id)"), {"id": MIGRATION_LOCK_ID}
        )
        connection.commit()  # Or Alembic would never commit its own transaction.
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
