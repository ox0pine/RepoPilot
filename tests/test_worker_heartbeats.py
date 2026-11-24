from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError

import repopilot.worker as worker_module
from repopilot.domain.tasks import TaskError
from repopilot.persistence.settings import GitHubSettingsRepository, SettingsRepository
from repopilot.persistence.workers import (
    WorkerHeartbeatRepository,
    WorkerHeartbeatRow,
)
from repopilot.worker import Worker


def make_worker(database) -> Worker:
    return Worker(
        database,
        SettingsRepository(database),
        GitHubSettingsRepository(database, None),
    )


async def test_heartbeat_insert_update_and_cleanup(database):
    repository = WorkerHeartbeatRepository(database)
    worker_id = uuid4()
    await repository.start(worker_id)

    async with database.session() as session:
        inserted = await session.get(WorkerHeartbeatRow, worker_id)
    assert inserted is not None
    assert inserted.started_at is not None
    current = await repository.status()
    assert current.status == 'online'
    assert current.last_heartbeat == inserted.last_heartbeat

    await asyncio.sleep(0.01)
    await repository.heartbeat(worker_id)
    async with database.session() as session:
        updated = await session.get(WorkerHeartbeatRow, worker_id)
    assert updated is not None
    assert updated.last_heartbeat > inserted.last_heartbeat
    assert updated.started_at == inserted.started_at

    await repository.remove(worker_id)

    async with database.session() as session:
        assert await session.get(WorkerHeartbeatRow, worker_id) is None
    assert (await repository.status()).status == 'offline'
    assert (await repository.status()).last_heartbeat is None


async def test_clean_worker_stop_removes_own_heartbeat(database):
    repository = WorkerHeartbeatRepository(database)
    stop = asyncio.Event()
    worker = make_worker(database)
    job = asyncio.create_task(worker.run(stop))
    try:
        async with asyncio.timeout(3):
            while (await repository.status()).status != 'online':
                assert not job.done()
                await asyncio.sleep(0.02)
    finally:
        stop.set()
        await asyncio.wait_for(job, 3)

    stopped = await repository.status()
    assert stopped.status == 'offline'
    assert stopped.last_heartbeat is None


async def test_multiple_workers_heartbeat_independently(database):
    stops = [asyncio.Event(), asyncio.Event()]
    jobs = [asyncio.create_task(make_worker(database).run(stop)) for stop in stops]

    async def heartbeat_count():
        async with database.session() as session:
            return await session.scalar(select(func.count()).select_from(WorkerHeartbeatRow))

    try:
        async with asyncio.timeout(3):
            while await heartbeat_count() != 2:
                assert all(not job.done() for job in jobs)
                await asyncio.sleep(0.02)
        stops[0].set()
        await asyncio.wait_for(jobs[0], 3)
        async with asyncio.timeout(3):
            while await heartbeat_count() != 1:
                assert not jobs[1].done()
                await asyncio.sleep(0.02)
    finally:
        for stop in stops:
            stop.set()
        await asyncio.gather(*jobs)
    assert await heartbeat_count() == 0


async def test_health_reports_online_and_expired_offline(app_client, database):
    repository = WorkerHeartbeatRepository(database)
    worker_id = uuid4()
    async with app_client() as client:
        response = await client.get('/api/health')
        assert response.status_code == 200
        assert response.json() == {
            'status': 'ok',
            'worker': {'status': 'offline', 'last_heartbeat': None},
        }

        await repository.start(worker_id)
        response = await client.get('/api/health')
        assert response.status_code == 200
        assert response.json()['status'] == 'ok'
        assert response.json()['worker']['status'] == 'online'
        assert datetime.fromisoformat(response.json()['worker']['last_heartbeat'])

        async with database.session() as session, session.begin():
            await session.execute(
                WorkerHeartbeatRow.__table__.update()
                .where(WorkerHeartbeatRow.id == worker_id)
                .values(last_heartbeat=func.clock_timestamp() - timedelta(seconds=7))
            )
        async with database.session() as session:
            expired = await session.scalar(
                select(WorkerHeartbeatRow.last_heartbeat)
                .where(WorkerHeartbeatRow.id == worker_id)
            )
        response = await client.get('/api/health')
        assert response.status_code == 200
        body = response.json()
        assert body['status'] == 'ok'
        assert body['worker']['status'] == 'offline'
        assert datetime.fromisoformat(body['worker']['last_heartbeat']) == expired

        await repository.remove(worker_id)


async def test_health_query_failure_returns_explicit_503(app_client, monkeypatch):
    async def unavailable(self):
        raise TaskError(503, '执行引擎状态暂时不可用，请稍后重试')

    monkeypatch.setattr(WorkerHeartbeatRepository, 'status', unavailable)
    async with app_client() as client:
        response = await client.get('/api/health')
    assert response.status_code == 503
    assert response.json() == {'detail': '执行引擎状态暂时不可用，请稍后重试'}


async def test_heartbeat_write_failure_sets_lost(database, monkeypatch):
    worker = make_worker(database)

    async def fail_write(worker_id):
        raise SQLAlchemyError('injected heartbeat write failure')

    monkeypatch.setattr(worker.worker_heartbeats, 'heartbeat', fail_write)
    monkeypatch.setattr(worker_module, 'HEARTBEAT_SECONDS', 0.01)
    lost = asyncio.Event()
    stopping = asyncio.Event()
    await asyncio.wait_for(worker._heartbeat(uuid4(), lost, stopping), 1)
    assert lost.is_set() and stopping.is_set()
