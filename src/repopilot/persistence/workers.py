from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID

from sqlalchemy import DateTime, func, insert, select, text, update
from sqlalchemy.dialects.postgresql import UUID as PostgreSQLUUID
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Mapped, mapped_column

from repopilot.domain.tasks import TaskError
from repopilot.persistence.database import Base, Database

ONLINE_THRESHOLD = timedelta(seconds=6)


class WorkerHeartbeatRow(Base):
    __tablename__ = 'worker_heartbeats'

    id: Mapped[UUID] = mapped_column(PostgreSQLUUID(as_uuid=True), primary_key=True)
    last_heartbeat: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text('clock_timestamp()'),
    )
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text('clock_timestamp()'),
    )


@dataclass(frozen=True)
class WorkerStatus:
    status: Literal['online', 'offline']
    last_heartbeat: datetime | None


class WorkerHeartbeatRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    async def start(self, worker_id: UUID) -> None:
        async with self.database.engine.begin() as connection:
            await connection.execute(insert(WorkerHeartbeatRow).values(id=worker_id))

    async def heartbeat(self, worker_id: UUID) -> None:
        async with self.database.engine.begin() as connection:
            result = await connection.execute(
                update(WorkerHeartbeatRow)
                .where(WorkerHeartbeatRow.id == worker_id)
                .values(last_heartbeat=func.clock_timestamp())
            )
            if result.rowcount != 1:
                raise RuntimeError('Worker heartbeat row is missing')

    async def remove(self, worker_id: UUID) -> None:
        async with self.database.engine.begin() as connection:
            await connection.execute(
                WorkerHeartbeatRow.__table__.delete().where(WorkerHeartbeatRow.id == worker_id)
            )

    async def status(self) -> WorkerStatus:
        try:
            async with self.database.session() as session:
                online = WorkerHeartbeatRow.last_heartbeat > (
                    func.clock_timestamp() - ONLINE_THRESHOLD
                )
                row = (await session.execute(
                    select(WorkerHeartbeatRow.last_heartbeat, online.label('online'))
                    .order_by(WorkerHeartbeatRow.last_heartbeat.desc(), WorkerHeartbeatRow.id.desc())
                    .limit(1)
                )).first()
        except (SQLAlchemyError, OSError):
            raise TaskError(503, '执行引擎状态暂时不可用，请稍后重试') from None
        if row is None:
            return WorkerStatus(status='offline', last_heartbeat=None)
        return WorkerStatus(
            status='online' if row.online else 'offline',
            last_heartbeat=row.last_heartbeat,
        )
