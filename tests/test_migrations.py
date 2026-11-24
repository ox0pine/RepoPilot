from __future__ import annotations

import os
from uuid import uuid4

import pytest
import pytest_asyncio
from conftest import schema_database
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import create_async_engine

import repopilot.persistence.database as database_module
from repopilot.persistence.database import _load_migrations, _migration_statements


@pytest_asyncio.fixture
async def migration_database():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL must point to a dedicated test PostgreSQL")
    schema = "test_" + uuid4().hex
    admin = create_async_engine(url, hide_parameters=True)
    isolated = None
    try:
        async with admin.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        isolated = schema_database(url, schema)
        yield isolated
    finally:
        if isolated is not None:
            await isolated.close()
        async with admin.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await admin.dispose()


async def applied_migrations(database):
    async with database.engine.connect() as connection:
        result = await connection.execute(
            text("SELECT version, applied_at FROM schema_migrations ORDER BY version")
        )
        return result.all()


async def create_legacy_schema(database):
    migration = _load_migrations()[0]
    assert migration[0] == 1
    async with database.engine.begin() as connection:
        for statement in _migration_statements(migration[2]):
            await connection.exec_driver_sql(statement)


async def test_empty_database_executes_initial_migration(migration_database):
    await migration_database.initialize()

    expected_versions = [version for version, _, _ in _load_migrations()]
    assert [row[0] for row in await applied_migrations(migration_database)] == expected_versions
    async with migration_database.engine.connect() as connection:
        result = await connection.execute(text("""
            SELECT tablename FROM pg_catalog.pg_tables
            WHERE schemaname = current_schema()
        """))
        tables = {row[0] for row in result.all()}
        assert tables == database_module._INITIAL_TABLES | {"schema_migrations", "worker_heartbeats"}
        assert await connection.scalar(text("SELECT COUNT(*) FROM model_settings")) == 1
        assert await connection.scalar(text("SELECT COUNT(*) FROM github_settings")) == 1


async def test_repeated_initialization_does_not_reapply_migrations(migration_database):
    await migration_database.initialize()
    first = await applied_migrations(migration_database)

    await migration_database.initialize()

    assert await applied_migrations(migration_database) == first


async def test_complete_legacy_schema_is_baselined_without_rebuilding(migration_database):
    await create_legacy_schema(migration_database)
    async with migration_database.engine.begin() as connection:
        await connection.execute(text("""
            INSERT INTO model_settings (id, base_url, model, api_key)
            VALUES (1, 'https://legacy.example.invalid/v1', 'legacy-model', 'legacy-key')
        """))

    await migration_database.initialize()

    expected_versions = [version for version, _, _ in _load_migrations()]
    assert [row[0] for row in await applied_migrations(migration_database)] == expected_versions
    async with migration_database.engine.connect() as connection:
        assert await connection.scalar(text("SELECT model FROM model_settings")) == "legacy-model"
        assert await connection.scalar(text("SELECT api_key FROM model_settings")) == "legacy-key"


async def test_later_migration_runs_once_after_legacy_baseline(migration_database, monkeypatch):
    await create_legacy_schema(migration_database)
    next_version = max(version for version, _, _ in _load_migrations()) + 1
    migrations = [
        *_load_migrations(),
        (next_version, f"{next_version:04d}_test.sql", """
            CREATE TABLE migration_probe (id INTEGER PRIMARY KEY);
            INSERT INTO migration_probe (id) VALUES (1);
        """),
    ]
    monkeypatch.setattr(database_module, "_load_migrations", lambda: migrations)

    await migration_database.initialize()
    first = await applied_migrations(migration_database)
    await migration_database.initialize()

    assert [row[0] for row in first] == [version for version, _, _ in migrations]
    assert await applied_migrations(migration_database) == first
    async with migration_database.engine.connect() as connection:
        assert await connection.scalar(text("SELECT COUNT(*) FROM migration_probe")) == 1


@pytest.mark.parametrize("legacy_ddl", [
    "CREATE TABLE tasks (id UUID PRIMARY KEY)",
    "CREATE TABLE unrelated_table (id INTEGER PRIMARY KEY)",
], ids=["partial", "unknown"])
async def test_unrecognized_legacy_schema_fails_without_creating_history(
    migration_database, legacy_ddl,
):
    async with migration_database.engine.begin() as connection:
        await connection.exec_driver_sql(legacy_ddl)

    with pytest.raises(RuntimeError, match="do not match 0001"):
        await migration_database.initialize()

    async with migration_database.engine.connect() as connection:
        assert await connection.scalar(text("SELECT to_regclass('schema_migrations')")) is None


async def test_failed_migration_leaves_no_applied_history(migration_database, monkeypatch):
    next_version = max(version for version, _, _ in _load_migrations()) + 1
    migrations = [
        *_load_migrations(),
        (next_version, f"{next_version:04d}_test.sql", """
            CREATE TABLE migration_probe (id INTEGER PRIMARY KEY);
            INSERT INTO missing_migration_table (id) VALUES (1);
        """),
    ]
    monkeypatch.setattr(database_module, "_load_migrations", lambda: migrations)

    with pytest.raises(SQLAlchemyError):
        await migration_database.initialize()

    async with migration_database.engine.connect() as connection:
        assert await connection.scalar(text("SELECT to_regclass('schema_migrations')")) is None
        assert await connection.scalar(text("SELECT to_regclass('migration_probe')")) is None
