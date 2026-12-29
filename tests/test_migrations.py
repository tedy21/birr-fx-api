"""Run the real `alembic` command on a new, empty database, as a deployment does."""

import os
import shutil
import subprocess
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, create_engine, inspect, text
from sqlalchemy.engine import make_url

from app.db import MIGRATION_LOCK_ID, database_is_available
from tests.conftest import _test_database_url

PROJECT = Path(__file__).parent.parent
HEAD = ScriptDirectory.from_config(Config(PROJECT / "alembic.ini")).get_current_head()


@pytest.fixture
def empty_database() -> Iterator[Engine]:
    """A database of its own, so the other tests keep their tables."""
    name = f"migrations_{uuid.uuid4().hex}"
    server = create_engine(_test_database_url(), isolation_level="AUTOCOMMIT")
    with server.connect() as connection:
        connection.execute(text(f"CREATE DATABASE {name}"))
    engine = create_engine(make_url(_test_database_url()).set(database=name))
    try:
        yield engine
    finally:
        engine.dispose()
        with server.connect() as connection:
            connection.execute(text(f"DROP DATABASE {name} WITH (FORCE)"))
        server.dispose()


@pytest.fixture
def project_copy(tmp_path) -> Path:
    """A copy of the migrations, to which a test can add its own."""
    shutil.copy(PROJECT / "alembic.ini", tmp_path)
    shutil.copytree(PROJECT / "migrations", tmp_path / "migrations")
    return tmp_path


def alembic_environment(engine: Engine) -> dict[str, str]:
    return {
        **os.environ,
        "PYTHONPATH": str(PROJECT),
        "DATABASE_URL": engine.url.render_as_string(hide_password=False),
        "REDIS_URL": "redis://127.0.0.1:1/0",
        "JWT_SECRET": "test-only-secret-that-is-long-enough",
        "RATES_SOURCE_URL": "https://feed.example/rates",
    }


def alembic(engine: Engine, *arguments: str, folder: Path = PROJECT):
    return subprocess.run(
        [sys.executable, "-m", "alembic", *arguments],
        cwd=folder,
        env=alembic_environment(engine),
        capture_output=True,
        text=True,
        timeout=60,
    )


def add_migration(folder: Path, upgrade: str) -> None:
    (folder / "migrations" / "versions" / "9999_made_up.py").write_text(
        "from alembic import op\n\n"
        f'revision = "9999"\ndown_revision = "{HEAD}"\n\n'
        f"def upgrade():\n    {upgrade}\n\n"
        "def downgrade():\n    pass\n"
    )


def version(engine: Engine) -> str | None:
    with engine.connect() as connection:
        return connection.scalar(text("SELECT version_num FROM alembic_version"))


def tables(engine: Engine) -> set[str]:
    return set(inspect(engine).get_table_names())


def test_every_migration_runs_up_and_down_from_an_empty_database(empty_database):
    assert alembic(empty_database, "upgrade", "head").returncode == 0
    created = tables(empty_database)
    assert version(empty_database) == HEAD
    assert {"rate_observations", "import_runs", "users", "api_keys"} <= created
    # The tables match app/models.py.
    assert alembic(empty_database, "check").returncode == 0
    # A second deployment with nothing new changes nothing.
    assert alembic(empty_database, "upgrade", "head").returncode == 0

    assert alembic(empty_database, "downgrade", "base").returncode == 0
    assert tables(empty_database) == {"alembic_version"}
    assert alembic(empty_database, "upgrade", "head").returncode == 0
    assert tables(empty_database) == created


def test_a_failed_migration_changes_nothing_and_reports_it(
    empty_database, project_copy
):
    assert alembic(empty_database, "upgrade", "head").returncode == 0
    add_migration(
        project_copy,
        'op.execute("CREATE TABLE half_done (id int)"); op.execute("SELECT 1/0")',
    )

    result = alembic(empty_database, "upgrade", "head", folder=project_copy)

    # A host stops the deployment when this command fails.
    assert result.returncode != 0
    assert "division by zero" in result.stderr
    assert version(empty_database) == HEAD
    assert "half_done" not in tables(empty_database)


def test_a_migration_does_not_wait_long_for_a_lock(empty_database, project_copy):
    assert alembic(empty_database, "upgrade", "head").returncode == 0
    add_migration(
        project_copy,
        'op.execute("CREATE TABLE used AS '
        "SELECT current_setting('lock_timeout') AS lock_timeout\")",
    )

    assert (
        alembic(empty_database, "upgrade", "head", folder=project_copy).returncode == 0
    )

    with empty_database.connect() as connection:
        assert connection.scalar(text("SELECT lock_timeout FROM used")) == "10s"


def test_two_deployments_at_once_take_turns(empty_database, project_copy):
    # Slow enough that the second one certainly starts before the first one ends.
    add_migration(
        project_copy,
        'op.execute("CREATE TABLE made_up (id int)"); op.execute("SELECT pg_sleep(3)")',
    )

    both = [
        subprocess.Popen(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=project_copy,
            env=alembic_environment(empty_database),
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(2)
    ]
    errors = [process.communicate(timeout=60)[1] for process in both]

    assert [process.returncode for process in both] == [0, 0], errors
    assert version(empty_database) == "9999"
    # Only one of them had anything to do.
    assert sorted("Running upgrade" in error for error in errors) == [False, True]


def test_a_deployment_gives_up_if_another_one_never_ends(empty_database):
    with empty_database.connect() as other:
        other.execute(text("SELECT pg_advisory_lock(:id)"), {"id": MIGRATION_LOCK_ID})

        result = alembic(empty_database, "upgrade", "head")

        assert result.returncode != 0
        assert "lock timeout" in result.stderr
        assert tables(empty_database) == set()


# Readiness also depends on the migrations


def test_a_database_is_ready_only_after_its_migrations(empty_database):
    assert not database_is_available(empty_database)  # No tables at all.

    assert alembic(empty_database, "upgrade", "head-1").returncode == 0
    assert not database_is_available(empty_database)

    assert alembic(empty_database, "upgrade", "head").returncode == 0
    assert database_is_available(empty_database)

    assert alembic(empty_database, "downgrade", "base").returncode == 0
    assert not database_is_available(empty_database)


def test_the_old_version_stays_ready_after_a_newer_migration(
    empty_database, project_copy
):
    """During a deployment the old version still runs, and does not know the new one."""
    add_migration(project_copy, "pass")
    assert (
        alembic(empty_database, "upgrade", "head", folder=project_copy).returncode == 0
    )

    assert version(empty_database) == "9999"
    assert database_is_available(empty_database)
