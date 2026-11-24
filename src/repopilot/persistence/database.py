from __future__ import annotations

import re
from datetime import datetime
from importlib import resources
from uuid import UUID

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Index, Integer, Text
from sqlalchemy import text as sql_text
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.dialects.postgresql import UUID as PostgreSQLUUID
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from repopilot.domain.settings import ModelSettings

_INITIAL_TABLES = frozenset({
    "model_settings",
    "github_settings",
    "tasks",
    "task_goals",
    "task_messages",
    "runs",
    "run_events",
    "run_deliveries",
})
_MIGRATION_NAME = re.compile(r"([0-9]{4})(?:_[a-z0-9_]+)?\.sql")
_DOLLAR_QUOTE = re.compile(r"\$(?:[A-Za-z_][A-Za-z0-9_]*)?\$")
_SCHEMA_MIGRATIONS_DDL = """
CREATE TABLE schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT clock_timestamp()
)
"""


def _load_migrations() -> list[tuple[int, str, str]]:
    migrations = []
    root = resources.files("repopilot.persistence").joinpath("migrations")
    for resource in root.iterdir():
        if not resource.is_file() or not resource.name.endswith(".sql"):
            continue
        match = _MIGRATION_NAME.fullmatch(resource.name)
        if match is None:
            raise RuntimeError(f"Invalid schema migration filename: {resource.name}")
        migrations.append((int(match.group(1)), resource.name, resource.read_text(encoding="utf-8")))

    migrations.sort(key=lambda migration: migration[0])
    versions = [migration[0] for migration in migrations]
    if not migrations or versions != list(range(1, len(migrations) + 1)):
        raise RuntimeError("Schema migrations must have unique, contiguous versions starting at 0001")
    return migrations


def _migration_statements(script: str) -> list[str]:
    """Split PostgreSQL SQL without splitting strings, comments, or dollar-quoted bodies."""
    statements = []
    start = 0
    position = 0
    quote = None
    escape_backslashes = False
    dollar_quote = None
    block_comment_depth = 0
    line_comment = False

    while position < len(script):
        char = script[position]
        pair = script[position:position + 2]
        if line_comment:
            if char == "\n":
                line_comment = False
        elif block_comment_depth:
            if pair == "/*":
                block_comment_depth += 1
                position += 2
                continue
            if pair == "*/":
                block_comment_depth -= 1
                position += 2
                continue
        elif dollar_quote is not None:
            if script.startswith(dollar_quote, position):
                position += len(dollar_quote)
                dollar_quote = None
                continue
        elif quote is not None:
            if escape_backslashes and char == "\\":
                position += 2
                continue
            if char == quote:
                if script.startswith(quote * 2, position):
                    position += 2
                    continue
                quote = None
        else:
            if pair == "--":
                line_comment = True
                position += 2
                continue
            if pair == "/*":
                block_comment_depth = 1
                position += 2
                continue
            if char in {"'", '"'}:
                quote = char
                escape_backslashes = (
                    char == "'"
                    and position > 0
                    and script[position - 1] in "eE"
                    and (
                        position == 1
                        or not (script[position - 2].isalnum() or script[position - 2] in "_$")
                    )
                )
            elif char == "$":
                match = _DOLLAR_QUOTE.match(script, position)
                if match is not None:
                    dollar_quote = match.group(0)
                    position = match.end()
                    continue
            elif char == ";":
                statement = script[start:position].strip()
                if statement:
                    statements.append(statement)
                start = position + 1
        position += 1

    if quote is not None or dollar_quote is not None or block_comment_depth:
        raise ValueError("Unterminated quote or comment in schema migration")
    statement = script[start:].strip()
    if statement:
        statements.append(statement)
    return statements


class Base(DeclarativeBase):
    pass


class ModelSettingsRow(Base):
    __tablename__ = "model_settings"
    __table_args__ = (CheckConstraint("id = 1", name="single_model_settings_row"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    base_url: Mapped[str] = mapped_column(Text, nullable=False)
    model: Mapped[str] = mapped_column(Text, nullable=False)
    api_key: Mapped[str] = mapped_column(Text, nullable=False)
    executor_base_url: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    executor_model: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    executor_api_key: Mapped[str] = mapped_column(Text, nullable=False, server_default="")


class GitHubSettingsRow(Base):
    __tablename__ = "github_settings"
    __table_args__ = (CheckConstraint("id = 1", name="single_github_settings_row"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    public_key: Mapped[str] = mapped_column(Text, nullable=False)
    private_key_ciphertext: Mapped[str] = mapped_column(Text, nullable=False)
    api_token_ciphertext: Mapped[str] = mapped_column(Text, nullable=False)


class TaskRow(Base):
    __tablename__ = "tasks"
    __table_args__ = (
        CheckConstraint(
            "status IN ('draft', 'generating', 'awaiting_approval', 'approved', 'generation_failed')",
            name="task_status",
        ),
        CheckConstraint("revision >= 1 AND current_goal_version >= 0", name="task_versions"),
        Index(
            "tasks_generation_lease",
            "generation_deadline",
            postgresql_where=sql_text("status = 'generating'"),
        ),
    )

    id: Mapped[UUID] = mapped_column(PostgreSQLUUID(as_uuid=True), primary_key=True)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    repository_url: Mapped[str] = mapped_column(Text, nullable=False)
    baseline_commit: Mapped[str] = mapped_column(Text, nullable=False)
    issue_url: Mapped[str] = mapped_column(Text, nullable=False)
    source_snapshot: Mapped[dict] = mapped_column(JSONB, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, server_default=sql_text("1"))
    current_goal_version: Mapped[int] = mapped_column(Integer, nullable=False, server_default=sql_text("0"))
    approved_goal_version: Mapped[int | None] = mapped_column(Integer)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    generation_id: Mapped[UUID | None] = mapped_column(PostgreSQLUUID(as_uuid=True))
    generation_deadline: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_feedback: Mapped[str | None] = mapped_column(Text)
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=sql_text("clock_timestamp()"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=sql_text("clock_timestamp()"))
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


Index("tasks_recent", TaskRow.updated_at.desc(), TaskRow.id.desc())
Index(
    "tasks_active_recent", TaskRow.updated_at.desc(), TaskRow.id.desc(),
    postgresql_where=TaskRow.archived_at.is_(None),
)
Index(
    "tasks_archived_recent", TaskRow.updated_at.desc(), TaskRow.id.desc(),
    postgresql_where=TaskRow.archived_at.is_not(None),
)


class TaskGoalRow(Base):
    __tablename__ = "task_goals"

    task_id: Mapped[UUID] = mapped_column(ForeignKey("tasks.id"), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    content: Mapped[dict] = mapped_column(JSONB, nullable=False)
    model: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=sql_text("clock_timestamp()"))


class TaskMessageRow(Base):
    __tablename__ = "task_messages"
    __table_args__ = (
        CheckConstraint("kind IN ('source', 'feedback', 'goal', 'approval')", name="task_message_kind"),
        Index("task_messages_order", "task_id", "id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    task_id: Mapped[UUID] = mapped_column(ForeignKey("tasks.id"), nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    goal_version: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=sql_text("clock_timestamp()"))


class Database:
    def __init__(self, url: str) -> None:
        self.engine: AsyncEngine = create_async_engine(
            url, pool_pre_ping=True, hide_parameters=True, connect_args={"timeout": 10}
        )
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)

    async def initialize(self) -> None:
        defaults = ModelSettings()
        migrations = _load_migrations()
        async with self.engine.begin() as connection:
            # The same lock serializes baseline detection, DDL, and migration history writes.
            await connection.execute(sql_text("SELECT pg_advisory_xact_lock(721804629)"))
            migration_table_exists = await connection.scalar(sql_text("""
                SELECT EXISTS (
                    SELECT 1 FROM pg_catalog.pg_tables
                    WHERE schemaname = current_schema() AND tablename = 'schema_migrations'
                )
            """))
            existing_tables = set()
            if not migration_table_exists:
                result = await connection.execute(sql_text("""
                    SELECT tablename FROM pg_catalog.pg_tables
                    WHERE schemaname = current_schema()
                """))
                existing_tables = {row[0] for row in result.all()}
                await connection.exec_driver_sql(_SCHEMA_MIGRATIONS_DDL)

            result = await connection.execute(
                sql_text("SELECT version FROM schema_migrations ORDER BY version")
            )
            applied = {row[0] for row in result.all()}
            if not migration_table_exists and existing_tables:
                if existing_tables != _INITIAL_TABLES:
                    raise RuntimeError(
                        "Cannot initialize schema migrations: existing tables do not match 0001"
                    )
                await connection.execute(
                    sql_text("INSERT INTO schema_migrations (version) VALUES (1)")
                )
                applied.add(1)

            known_versions = {version for version, _, _ in migrations}
            if unknown := applied - known_versions:
                raise RuntimeError(f"Database has unknown schema migrations: {sorted(unknown)}")
            if applied:
                expected = {
                    version for version, _, _ in migrations if version <= max(applied)
                }
                if applied != expected:
                    raise RuntimeError("Database schema migration history has gaps")

            for version, name, script in migrations:
                if version in applied:
                    continue
                try:
                    statements = _migration_statements(script)
                except ValueError as error:
                    raise ValueError(f"Invalid schema migration {name}: {error}") from error
                if not statements:
                    raise ValueError(f"Schema migration {name} contains no SQL")
                for statement in statements:
                    await connection.exec_driver_sql(statement)
                await connection.execute(
                    sql_text("INSERT INTO schema_migrations (version) VALUES (:version)"),
                    {"version": version},
                )
                applied.add(version)

            await connection.execute(
                insert(ModelSettingsRow)
                .values(
                    id=1, base_url=defaults.base_url, model=defaults.model, api_key="",
                    executor_base_url="", executor_model="", executor_api_key="",
                )
                .on_conflict_do_nothing(index_elements=[ModelSettingsRow.id])
            )
            await connection.execute(
                insert(GitHubSettingsRow)
                .values(id=1, public_key="", private_key_ciphertext="", api_token_ciphertext="")
                .on_conflict_do_nothing(index_elements=[GitHubSettingsRow.id])
            )

    async def close(self) -> None:
        await self.engine.dispose()

    def session(self) -> AsyncSession:
        return self.sessions()
