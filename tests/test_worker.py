from __future__ import annotations

import asyncio
import os
import signal
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
import pytest_asyncio
from conftest import real_docker, schema_database
from cryptography.fernet import Fernet
from factories import approved_task, make_request
from pydantic import SecretStr, ValidationError
from sqlalchemy import select, text, update
from test_workspace import TOKEN, command

from repopilot import worker as worker_module
from repopilot.config import AppSettings
from repopilot.domain.settings import ensure_ssh_pair
from repopilot.domain.tasks import TaskError
from repopilot.execution import workspace as workspace_module
from repopilot.execution.engine import ExecutionEngine, ExecutionResult
from repopilot.execution.workspace import Workspace, WorkspaceError
from repopilot.persistence.database import GitHubSettingsRow, ModelSettingsRow, TaskRow
from repopilot.persistence.runs import RunRepository, RunRow
from repopilot.persistence.settings import GitHubSettingsRepository, SettingsRepository
from repopilot.worker import Worker


@pytest_asyncio.fixture
async def repositories(database):
    key = Fernet.generate_key()
    async with database.session() as session, session.begin():
        model = await session.get(ModelSettingsRow, 1)
        model.base_url = 'https://provider.invalid/v1'
        model.model = 'worker-fixture'
        model.api_key = 'worker-model-secret'
        github = await session.get(GitHubSettingsRow, 1)
        public_key, private_key = ensure_ssh_pair('', '')
        github.public_key = public_key
        github.private_key_ciphertext = Fernet(key).encrypt(private_key.encode()).decode()
        github.api_token_ciphertext = Fernet(key).encrypt(TOKEN.encode()).decode()
    models = SettingsRepository(database, SecretStr(key.decode()))
    await models.initialize()
    return models, GitHubSettingsRepository(database, SecretStr(key.decode()))


async def eventually(operation, predicate, *, timeout=12):
    async with asyncio.timeout(timeout):
        while True:
            value = await operation()
            if predicate(value):
                return value
            await asyncio.sleep(0.025)


class ControlledEngine:
    """Only non-Docker orchestration tests use this cancellable external wait."""

    def __init__(self, *, cleanup_error=False, cleanup_wait=False, emit_event=False):
        self.started = asyncio.Queue()
        self.entered = asyncio.Event()
        self.release = asyncio.Queue()
        self.cancelled = asyncio.Event()
        self.cleanup_started = asyncio.Event()
        self.cleanup_release = asyncio.Event()
        if not cleanup_wait:
            self.cleanup_release.set()
        self.cleanup_error = cleanup_error
        self.emit_event = emit_event
        self.calls = []
        self.cleanups = []
        self.effects = []
        self.git_auth_strategies = []
        self.models = []
        self.waiting = asyncio.Queue()

    async def run(self, *, run_id, source, goal, model, github_credentials, git_auth_strategy, image, sink):
        self.git_auth_strategies.append(git_auth_strategy)
        self.models.append(model)
        self.calls.append(run_id)
        self.started.put_nowait(run_id)
        self.entered.set()
        try:
            await sink.metadata(setup_command='automatic dependency setup',
                                check_command='python -m pytest')
            await sink.event('check', {
                'phase': 'baseline', 'command': 'python -m pytest',
                'exit_code': 0, 'output': 'Baseline passed',
            })
            if self.emit_event:
                await sink.event('tool_start', {'call_id': 'effect-1', 'name': 'shell'})
                self.effects.append(run_id)
            self.waiting.put_nowait(run_id)
            await self.release.get()
            return ExecutionResult('completed', 'External check passed', '', [])
        except asyncio.CancelledError:
            self.cancelled.set()
            raise

    async def cleanup(self, run_id):
        self.cleanups.append(run_id)
        self.cleanup_started.set()
        await self.cleanup_release.wait()
        if self.cleanup_error:
            raise WorkspaceError('Injected cleanup failure')


class LateCreateEngine(ControlledEngine):
    def __init__(self, *, cleanup_error=False):
        super().__init__(cleanup_error=cleanup_error)
        self.container_present = False

    async def cleanup(self, run_id):
        self.cleanups.append(run_id)
        if len(self.cleanups) == 1:
            # The old daemon create becomes visible just after the first scan.
            self.container_present = True
        else:
            assert self.container_present
            if self.cleanup_error:
                raise WorkspaceError('Injected second cleanup failure')
            self.container_present = False


@asynccontextmanager
async def running_worker(database, repositories, engine, *, concurrency=1):
    stop = asyncio.Event()
    worker = Worker(database, *repositories, engine=engine, concurrency=concurrency)
    job = asyncio.create_task(worker.run(stop))
    try:
        yield stop, job
    finally:
        stop.set()
        engine.cleanup_release.set()
        await asyncio.wait_for(job, 12)


async def enqueue(database, number=1):
    task = await approved_task(database, number)
    run = await RunRepository(database).create(task.id, make_request(task))
    return task, run


async def expire_lease(database, run_id):
    async with database.session() as session, session.begin():
        await session.execute(update(RunRow).where(RunRow.id == run_id).values(
            lease_expires_at=text("clock_timestamp() - interval '1 second'"),
        ))


def test_worker_concurrency_setting_defaults_and_is_bounded():
    assert AppSettings(api_token=SecretStr('token')).worker_concurrency == 2
    assert AppSettings(api_token=SecretStr('token'), worker_concurrency=8).worker_concurrency == 8
    for value in (0, 9):
        with pytest.raises(ValidationError):
            AppSettings(api_token=SecretStr('token'), worker_concurrency=value)


async def test_second_worker_executes_without_global_lock(database, repositories):
    first, second = await enqueue(database, 1), await enqueue(database, 2)
    engines = [ControlledEngine(), ControlledEngine()]
    stops = [asyncio.Event(), asyncio.Event()]
    jobs = [
        asyncio.create_task(Worker(
            database, *repositories, engine=engine, concurrency=1,
        ).run(stop))
        for engine, stop in zip(engines, stops, strict=True)
    ]
    try:
        started = await asyncio.wait_for(asyncio.gather(
            *(engine.started.get() for engine in engines)
        ), 5)
        assert set(started) == {first[1].id, second[1].id}
        for engine in engines:
            engine.release.put_nowait(None)
        runs = RunRepository(database)
        for task, run in (first, second):
            await eventually(
                lambda task=task, run=run: runs.detail(task.id, run.id),
                lambda detail: detail.status == 'completed',
            )
    finally:
        for stop, engine in zip(stops, engines, strict=True):
            stop.set()
            engine.release.put_nowait(None)
        await asyncio.wait_for(asyncio.gather(*jobs), 5)
    assert all(engine.cleanups for engine in engines)


async def test_single_slot_fifo_without_external_wait_row_locks(database, repositories):
    first, second = await enqueue(database, 1), await enqueue(database, 2)
    engine = ControlledEngine()
    runs = RunRepository(database)
    async with running_worker(database, repositories, engine) as (stop, job):
        assert await asyncio.wait_for(engine.started.get(), 5) == first[1].id
        assert (await runs.detail(second[0].id, second[1].id)).status == 'queued'
        assert await asyncio.wait_for(engine.waiting.get(), 5) == first[1].id
        # NOWAIT proves both ownership rows are released during the external wait.
        async with database.session() as session, session.begin():
            await session.execute(select(TaskRow).where(TaskRow.id == first[0].id).with_for_update(nowait=True))
            await session.execute(select(RunRow).where(RunRow.id == first[1].id).with_for_update(nowait=True))
        engine.release.put_nowait(None)
        assert await asyncio.wait_for(engine.started.get(), 5) == second[1].id
        assert (await runs.detail(first[0].id, first[1].id)).status == 'completed'
        assert first[1].id in engine.cleanups
        stop.set()
        await asyncio.wait_for(job, 5)
    assert engine.calls == [first[1].id, second[1].id]
    assert (await runs.detail(second[0].id, second[1].id)).status == 'cancelled'


@pytest.mark.parametrize('cleanup_error', [False, True])
async def test_cancel_waits_for_confirmed_cleanup_and_failure_stops_claims(database, repositories, cleanup_error):
    first, second = await enqueue(database, 1), await enqueue(database, 2)
    runs = RunRepository(database)
    engine = ControlledEngine(cleanup_wait=True, cleanup_error=cleanup_error)
    async with running_worker(database, repositories, engine) as (stop, job):
        assert await asyncio.wait_for(engine.started.get(), 5) == first[1].id
        await runs.cancel(first[0].id, first[1].id)
        await asyncio.wait_for(engine.cleanup_started.wait(), 5)
        during = await runs.detail(first[0].id, first[1].id)
        assert during.status == 'running' and during.finished_at is None
        assert engine.cancelled.is_set()
        stop.set()
        engine.cleanup_release.set()
        await asyncio.wait_for(job, 5)
    final = await runs.detail(first[0].id, first[1].id)
    assert final.status == ('running' if cleanup_error else 'cancelled')
    if cleanup_error:
        assert final.error and final.finished_at is None
    else:
        assert final.finished_at is not None
    assert (await runs.detail(second[0].id, second[1].id)).status == 'queued'
    assert engine.calls == [first[1].id]


async def test_preexisting_stop_never_claims_or_executes(database, repositories):
    task, run = await enqueue(database)
    stop = asyncio.Event()
    stop.set()
    engine = ControlledEngine()
    await asyncio.wait_for(Worker(database, *repositories, engine=engine).run(stop), 3)
    assert (await RunRepository(database).detail(task.id, run.id)).status == 'queued'
    assert engine.calls == []


@pytest.mark.parametrize('cleanup_error', [False, True])
async def test_startup_recovery_fences_old_owner_without_tool_replay(database, repositories, cleanup_error, monkeypatch):
    monkeypatch.setattr(worker_module, 'RECOVERY_QUIESCE_SECONDS', 0)
    task, run = await enqueue(database)
    runs = RunRepository(database)
    stale = await runs.claim()
    await runs.append_event(run.id, stale.worker_token, 'tool_start', {'call_id': 'unknown-action', 'name': 'shell'})
    await expire_lease(database, run.id)
    engine = ControlledEngine(cleanup_wait=True, cleanup_error=cleanup_error)
    async with running_worker(database, repositories, engine) as (stop, job):
        await asyncio.wait_for(engine.cleanup_started.wait(), 5)
        assert not await runs.append_event(run.id, stale.worker_token, 'tool_result', {'call_id': 'unknown-action'})
        assert await runs.finish(run.id, stale.worker_token, status='completed', cleanup_confirmed=True) is None
        assert not await runs.set_image_id(run.id, stale.worker_token, 'sha256:stale')
        assert await runs.cancellation_requested(run.id, stale.worker_token)
        # Recovery cleanup must also happen outside a row transaction.
        async with database.session() as session, session.begin():
            await session.execute(select(RunRow).where(RunRow.id == run.id).with_for_update(nowait=True))
        stop.set()
        engine.cleanup_release.set()
        await asyncio.wait_for(job, 5)
    detail = await runs.detail(task.id, run.id)
    assert detail.status == ('running' if cleanup_error else 'interrupted')
    assert detail.finished_at is None if cleanup_error else detail.finished_at is not None
    assert [event.kind for event in detail.events].count('tool_start') == 1
    assert all(event.kind != 'tool_result' for event in detail.events)
    assert engine.calls == []
    assert engine.cleanups == [run.id] if cleanup_error else [run.id, run.id]


async def test_startup_recovery_rechecks_delayed_container_create(database, repositories, monkeypatch):
    monkeypatch.setattr(worker_module, 'RECOVERY_QUIESCE_SECONDS', 0, raising=False)
    task, run = await enqueue(database)
    runs = RunRepository(database)
    await runs.claim()
    await expire_lease(database, run.id)
    engine = LateCreateEngine()

    async with running_worker(database, repositories, engine) as (stop, job):
        detail = await eventually(
            lambda: runs.detail(task.id, run.id), lambda value: value.status == 'interrupted',
        )
        assert engine.cleanups == [run.id, run.id]
        assert not engine.container_present
        assert detail.finished_at is not None
        stop.set()
        await asyncio.wait_for(job, 5)
    assert engine.calls == []


async def test_startup_recovery_second_cleanup_failure_stays_running(database, repositories, monkeypatch):
    monkeypatch.setattr(worker_module, 'RECOVERY_QUIESCE_SECONDS', 0)
    task, run = await enqueue(database)
    runs = RunRepository(database)
    await runs.claim()
    await expire_lease(database, run.id)
    engine = LateCreateEngine(cleanup_error=True)

    async with running_worker(database, repositories, engine) as (_stop, job):
        await asyncio.wait_for(job, 5)

    detail = await runs.detail(task.id, run.id)
    assert detail.status == 'running' and detail.finished_at is None
    assert detail.error
    assert engine.cleanups == [run.id, run.id]
    assert engine.container_present and engine.calls == []


@pytest.mark.parametrize('failure', ['commands', 'event', 'cancel_read', 'finish'])
async def test_database_failure_stops_effects_and_preserves_recoverable_run(database, repositories, monkeypatch, failure):
    first, second = await enqueue(database, 1), await enqueue(database, 2)
    engine = ControlledEngine(emit_event=failure == 'event')
    method = {'commands': 'set_execution_commands', 'event': 'append_event',
              'cancel_read': 'cancellation_requested', 'finish': 'finish'}[failure]
    async def unavailable(*args, **kwargs):
        if failure == 'cancel_read':
            await engine.entered.wait()
        raise TaskError(500, '执行数据暂时不可用')
    monkeypatch.setattr(RunRepository, method, unavailable)
    async with running_worker(database, repositories, engine) as (_stop, job):
        assert await asyncio.wait_for(engine.started.get(), 5) == first[1].id
        if failure == 'finish':
            engine.release.put_nowait(None)
        await asyncio.wait_for(job, 6)
    runs = RunRepository(database)
    assert (await runs.detail(first[0].id, first[1].id)).status == 'running'
    assert (await runs.detail(second[0].id, second[1].id)).status == 'queued'
    assert engine.calls == [first[1].id] and first[1].id in engine.cleanups
    assert engine.effects == []


async def test_automatic_commands_are_saved_before_baseline(database, repositories, monkeypatch):
    task, run = await enqueue(database)
    engine = ControlledEngine()
    append = RunRepository.append_event
    baseline_saved = asyncio.Event()

    async def inspect(self, run_id, worker_token, kind, payload, **kwargs):
        if kind == 'check' and payload.get('phase') == 'baseline':
            detail = await self.detail(task.id, run_id)
            assert detail.setup_command == 'automatic dependency setup'
            assert detail.check_command == payload['command'] == 'python -m pytest'
            baseline_saved.set()
        return await append(self, run_id, worker_token, kind, payload, **kwargs)

    monkeypatch.setattr(RunRepository, 'append_event', inspect)
    async with running_worker(database, repositories, engine) as (stop, job):
        await asyncio.wait_for(baseline_saved.wait(), 5)
        engine.release.put_nowait(None)
        detail = await eventually(lambda: RunRepository(database).detail(task.id, run.id),
                                  lambda value: value.status == 'completed')
        assert detail.setup_command == 'automatic dependency setup'
        assert detail.check_command == 'python -m pytest'
        assert detail.checks[0].phase == 'baseline'
        # finish() is the only terminal-state writer: no engine lifecycle event
        # duplicates the persisted image or the environment_ready command state.
        assert [event.payload for event in detail.events if event.kind == 'state'] == [{'status': 'completed'}]
        stop.set()
        await asyncio.wait_for(job, 5)


async def test_lost_heartbeat_cancels_and_cleans_without_new_claim(database, repositories, monkeypatch):
    first, second = await enqueue(database, 1), await enqueue(database, 2)
    engine = ControlledEngine()
    monkeypatch.setattr(worker_module, 'HEARTBEAT_SECONDS', 0.05)
    worker = Worker(database, *repositories, engine=engine, concurrency=1)

    async def fail_heartbeat(worker_id):
        await engine.started.get()
        raise TaskError(500, '执行数据暂时不可用')

    monkeypatch.setattr(worker.worker_heartbeats, 'heartbeat', fail_heartbeat)
    stop = asyncio.Event()
    job = asyncio.create_task(worker.run(stop))
    try:
        await asyncio.wait_for(engine.cleanup_started.wait(), 4)
        await asyncio.wait_for(job, 5)
    finally:
        stop.set()
        engine.release.put_nowait(None)
        await asyncio.wait_for(job, 5)
    assert engine.cancelled.is_set() and engine.cleanups == [first[1].id]
    assert engine.calls == [first[1].id]
    runs = RunRepository(database)
    assert (await runs.detail(first[0].id, first[1].id)).status == 'running'
    assert (await runs.detail(second[0].id, second[1].id)).status == 'queued'


async def test_two_different_runs_execute_truly_concurrently(database, repositories):
    first, second = await enqueue(database, 1), await enqueue(database, 2)
    engine = ControlledEngine()
    runs = RunRepository(database)
    async with running_worker(database, repositories, engine, concurrency=2) as (stop, job):
        started = [await asyncio.wait_for(engine.started.get(), 5) for _ in range(2)]
        waiting = [await asyncio.wait_for(engine.waiting.get(), 5) for _ in range(2)]
        assert set(started) == set(waiting) == {first[1].id, second[1].id}
        assert (await runs.detail(first[0].id, first[1].id)).status == 'running'
        assert (await runs.detail(second[0].id, second[1].id)).status == 'running'
        engine.release.put_nowait(None)
        engine.release.put_nowait(None)
        for task, run in (first, second):
            await eventually(
                lambda task=task, run=run: runs.detail(task.id, run.id),
                lambda detail: detail.status == 'completed',
            )
        stop.set()
        await asyncio.wait_for(job, 5)
    assert set(engine.calls) == {first[1].id, second[1].id}
    assert set(engine.cleanups) == {first[1].id, second[1].id}


async def test_worker_never_exceeds_configured_slot_limit(database, repositories):
    queued = [await enqueue(database, number) for number in (1, 2, 3)]
    engine = ControlledEngine()
    runs = RunRepository(database)
    async with running_worker(database, repositories, engine, concurrency=2) as (stop, job):
        started = {await asyncio.wait_for(engine.started.get(), 5) for _ in range(2)}
        assert started == {queued[0][1].id, queued[1][1].id}
        assert (await runs.detail(queued[2][0].id, queued[2][1].id)).status == 'queued'
        assert len(engine.calls) == 2

        engine.release.put_nowait(None)
        assert await asyncio.wait_for(engine.started.get(), 5) == queued[2][1].id
        assert len(engine.calls) == 3
        engine.release.put_nowait(None)
        engine.release.put_nowait(None)
        for task, run in queued:
            await eventually(
                lambda task=task, run=run: runs.detail(task.id, run.id),
                lambda detail: detail.status == 'completed',
            )
        stop.set()
        await asyncio.wait_for(job, 5)


async def test_skip_locked_claims_next_available_run_in_fifo_order(database):
    first, second = await enqueue(database, 1), await enqueue(database, 2)
    runs = RunRepository(database)
    async with database.session() as blocker, blocker.begin():
        locked = await blocker.scalar(
            select(RunRow).where(RunRow.id == first[1].id).with_for_update()
        )
        assert locked is not None
        claimed = await asyncio.wait_for(runs.claim(), 5)
        assert claimed is not None and claimed.id == second[1].id
        assert (await runs.detail(first[0].id, first[1].id)).status == 'queued'
        assert (await runs.detail(second[0].id, second[1].id)).status == 'running'
    claimed = await runs.claim()
    assert claimed is not None and claimed.id == first[1].id


async def test_parallel_claims_preserve_same_task_active_constraint(database):
    task, other = await approved_task(database, 1), await approved_task(database, 2)
    runs = RunRepository(database)
    first, second = await asyncio.gather(
        runs.create(task.id, make_request(task)),
        runs.create(other.id, make_request(other)),
    )
    with pytest.raises(TaskError) as active:
        await runs.create(task.id, make_request(task, expected_revision=task.revision + 1))
    assert active.value.status_code == 409

    claimed = await asyncio.gather(runs.claim(), runs.claim())
    assert {claim.id for claim in claimed if claim is not None} == {first.id, second.id}
    assert len({claim.task_id for claim in claimed if claim is not None}) == 2
    assert await runs.claim() is None


async def test_startup_recovery_ignores_unexpired_run_and_takes_expired_run(
    database, repositories, monkeypatch,
):
    monkeypatch.setattr(worker_module, 'RECOVERY_QUIESCE_SECONDS', 0)
    expired, live = await enqueue(database, 1), await enqueue(database, 2)
    runs = RunRepository(database)
    old = await runs.claim()
    live_claim = await runs.claim()
    assert old is not None and live_claim is not None
    assert old.id == expired[1].id and live_claim.id == live[1].id
    await expire_lease(database, expired[1].id)
    engine = ControlledEngine()

    async with running_worker(database, repositories, engine) as (stop, job):
        recovered = await eventually(
            lambda: runs.detail(expired[0].id, expired[1].id),
            lambda detail: detail.status == 'interrupted',
        )
        assert recovered.finished_at is not None
        untouched = await runs.detail(live[0].id, live[1].id)
        assert untouched.status == 'running' and untouched.finished_at is None
        assert await runs.append_event(
            live[1].id, live_claim.worker_token, 'assistant', {'text': 'Still owned'},
        )
        assert not await runs.append_event(
            expired[1].id, old.worker_token, 'assistant', {'text': 'Expired owner'},
        )
        assert engine.cleanups == [expired[1].id, expired[1].id]
        assert engine.calls == []
        stop.set()
        await asyncio.wait_for(job, 5)


async def test_surviving_worker_recovers_run_expiring_after_its_startup_scan(
    database, repositories, monkeypatch,
):
    monkeypatch.setattr(worker_module, 'RECOVERY_QUIESCE_SECONDS', 0)
    monkeypatch.setattr(worker_module, 'RECOVERY_SCAN_SECONDS', 0.05)
    task, run = await enqueue(database)
    runs = RunRepository(database)
    stale = await runs.claim()
    assert stale is not None
    engine = ControlledEngine(cleanup_wait=True)
    startup_scanned = asyncio.Event()
    running = RunRepository.running

    async def observe_recovery_scan(self, *, expired_only=False):
        summaries = await running(self, expired_only=expired_only)
        if expired_only:
            startup_scanned.set()
        return summaries

    monkeypatch.setattr(RunRepository, 'running', observe_recovery_scan)
    async with running_worker(database, repositories, engine) as (stop, job):
        # Do not expire the lease until the surviving worker's initial scan has
        # provably ignored it; recovery below cannot be another startup path.
        await asyncio.wait_for(startup_scanned.wait(), 5)
        before = await runs.detail(task.id, run.id)
        assert before.status == 'running' and before.finished_at is None
        assert engine.cleanups == [] and not job.done()

        await expire_lease(database, run.id)
        await asyncio.wait_for(engine.cleanup_started.wait(), 5)
        during = await runs.detail(task.id, run.id)
        assert during.status == 'running' and during.finished_at is None
        assert not await runs.append_event(
            run.id, stale.worker_token, 'assistant', {'text': 'Expired owner'},
        )

        engine.cleanup_release.set()
        recovered = await eventually(
            lambda: runs.detail(task.id, run.id),
            lambda detail: detail.status == 'interrupted',
        )
        assert recovered.finished_at is not None
        assert engine.cleanups == [run.id, run.id]
        assert engine.calls == []
        stop.set()
        await asyncio.wait_for(job, 5)


async def test_lost_lease_stops_execution_without_terminal_write(database, repositories, monkeypatch):
    task, run = await enqueue(database)
    engine = ControlledEngine()
    monkeypatch.setattr(worker_module, 'LEASE_RENEW_SECONDS', 0.05)

    async def refuse_renewal(*args):
        return False

    monkeypatch.setattr(RunRepository, 'renew_lease', refuse_renewal)
    async with running_worker(database, repositories, engine) as (_stop, job):
        assert await asyncio.wait_for(engine.started.get(), 5) == run.id
        await asyncio.wait_for(engine.cleanup_started.wait(), 4)
        await asyncio.wait_for(job, 5)
    detail = await RunRepository(database).detail(task.id, run.id)
    assert detail.status == 'running' and detail.finished_at is None
    assert engine.cancelled.is_set() and engine.cleanups == [run.id]


async def test_slot_persistence_failure_cancels_and_cleans_other_slot(
    database, repositories, monkeypatch,
):
    failed, other = await enqueue(database, 1), await enqueue(database, 2)
    engine = ControlledEngine()
    runs = RunRepository(database)
    cancellation_read = RunRepository.cancellation_requested
    arm_failure = asyncio.Event()

    async def fail_one_cancellation_read(self, run_id, worker_token):
        if run_id == failed[1].id and arm_failure.is_set():
            raise TaskError(500, '执行数据暂时不可用')
        return await cancellation_read(self, run_id, worker_token)

    monkeypatch.setattr(RunRepository, 'cancellation_requested', fail_one_cancellation_read)
    async with running_worker(database, repositories, engine, concurrency=2) as (_stop, job):
        waiting = [await asyncio.wait_for(engine.waiting.get(), 5) for _ in range(2)]
        assert set(waiting) == {failed[1].id, other[1].id}
        arm_failure.set()
        await asyncio.wait_for(job, 6)

    failed_detail = await runs.detail(failed[0].id, failed[1].id)
    other_detail = await runs.detail(other[0].id, other[1].id)
    assert failed_detail.status == 'running' and failed_detail.finished_at is None
    assert other_detail.status == 'cancelled' and other_detail.finished_at is not None
    assert set(engine.cleanups) == {failed[1].id, other[1].id}


class DockerSleepEngine:
    """Actual Workspace/Docker; no model is needed to exercise cancellation."""

    async def run(self, *, run_id, source, goal, model, github_credentials, git_auth_strategy,
                  image, sink):
        workspace = Workspace(run_id)
        original_clone = workspace_module.clone_fixed_commit
        async def clone_fixture(repository_url, commit, destination, credentials, *, strategy, timeout=90):
            destination.mkdir()
            (destination / '.git').mkdir()
            (destination / '.git/config').write_text('[core]\nrepositoryformatversion = 0\n')
            (destination / 'fixture.txt').write_text('worker fixture\n')
        workspace_module.clone_fixed_commit = clone_fixture
        try:
            image_id = await workspace.prepare(
                source=source, github_credentials=github_credentials,
                git_auth_strategy=git_auth_strategy, image=image,
            )
            await sink.metadata(image_id=image_id)
            await sink.metadata(setup_command='', check_command='true')
            await sink.event('tool_start', {'call_id': 'sleep-real', 'name': 'shell'})
            await workspace.shell('sleep 50 & wait')
            return ExecutionResult('completed', 'Sleep finished', '', [])
        finally:
            workspace_module.clone_fixed_commit = original_clone
            await workspace.cleanup()

    async def cleanup(self, run_id):
        await ExecutionEngine().cleanup(run_id)


async def docker_run(database):
    task = await approved_task(database)
    return task, await RunRepository(database).create(task.id, make_request(task))


async def sleeping(run_id):
    code, output = await command('docker', 'top', f'repopilot-run-{run_id}', '-eo', 'pid,args')
    return code == 0 and any(line.split(maxsplit=1)[1:] == ['sleep 50'] for line in output.splitlines())


async def absent(run_id):
    code, _ = await command('docker', 'inspect', f'repopilot-run-{run_id}')
    return code != 0


@real_docker
async def test_real_docker_sleep_cancel_removes_container_before_terminal(database, repositories):
    task, run = await docker_run(database)
    stop = asyncio.Event()
    job = asyncio.create_task(Worker(
        database, *repositories, engine=DockerSleepEngine(), concurrency=1,
    ).run(stop))
    try:
        await eventually(lambda: sleeping(run.id), bool, timeout=30)
        await RunRepository(database).cancel(task.id, run.id)
        detail = await eventually(lambda: RunRepository(database).detail(task.id, run.id), lambda value: value.status == 'cancelled', timeout=30)
        assert detail.finished_at is not None
        assert await absent(run.id)
    finally:
        stop.set()
        await asyncio.wait_for(job, 30)
        await ExecutionEngine().cleanup(run.id)


async def subprocess_worker(url, schema, key):
    # This child uses only the per-test schema and disposable encrypted fixture settings.
    worker_module.RECOVERY_QUIESCE_SECONDS = 0
    db = schema_database(url, schema)
    stop = asyncio.Event()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop.set)
    try:
        models = SettingsRepository(db, SecretStr(key))
        await Worker(
            db, models, GitHubSettingsRepository(db, SecretStr(key)),
            engine=DockerSleepEngine(), concurrency=1,
        ).run(stop)
    finally:
        await db.close()


async def launch_child(database, repositories):
    async with database.engine.connect() as connection:
        schema = await connection.scalar(text('SELECT current_schema()'))
    environment = dict(os.environ)
    environment['PYTHONPATH'] = os.pathsep.join([str(Path(__file__).parent), str(Path(__file__).parents[1] / 'src'), environment.get('PYTHONPATH', '')])
    script = 'import asyncio, sys; from test_worker import subprocess_worker; asyncio.run(subprocess_worker(*sys.argv[1:]))'
    return await asyncio.create_subprocess_exec(sys.executable, '-c', script, os.environ['TEST_DATABASE_URL'], schema,
        repositories[1].encryption_key.get_secret_value(), env=environment,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)


@real_docker
@pytest.mark.parametrize('termination', ['kill', 'sigterm'])
async def test_real_worker_subprocess_exit_and_restart(database, repositories, termination):
    task, run = await docker_run(database)
    other, queued = await enqueue(database, 2)
    child = await launch_child(database, repositories)
    restart = None
    try:
        await eventually(lambda: sleeping(run.id), bool, timeout=30)
        child.kill() if termination == 'kill' else child.terminate()
        await asyncio.wait_for(child.wait(), 30)
        runs = RunRepository(database)
        before = await runs.detail(task.id, run.id)
        assert (await runs.detail(other.id, queued.id)).status == 'queued'
        if termination == 'sigterm':
            assert before.status == 'cancelled' and await absent(run.id)
        else:
            assert before.status == 'running'
            assert not await absent(run.id)
            # Cancel queued work so recovery can be observed without any tool replay.
            await runs.cancel(other.id, queued.id)
            await expire_lease(database, run.id)
            restart = await launch_child(database, repositories)
            after = await eventually(lambda: runs.detail(task.id, run.id), lambda value: value.status == 'interrupted', timeout=30)
            assert await absent(run.id)
            assert [event.payload.get('call_id') for event in after.events if event.kind == 'tool_start'] == ['sleep-real']
    finally:
        for process in (child, restart):
            if process is not None and process.returncode is None:
                process.terminate()
                await asyncio.wait_for(process.wait(), 30)
        await ExecutionEngine().cleanup(run.id)


@real_docker
async def test_real_container_cleanup_failure_remains_running_until_recovery(database, repositories, monkeypatch):
    task, run = await docker_run(database)
    other, queued = await enqueue(database, 2)
    stop = asyncio.Event()
    engine = DockerSleepEngine()
    job = asyncio.create_task(Worker(
        database, *repositories, engine=engine, concurrency=1,
    ).run(stop))
    try:
        await eventually(lambda: sleeping(run.id), bool, timeout=30)
        # Fault injection begins only AFTER Docker proves the real child is running.
        # No simulated Docker results are used as evidence of cleanup success.
        async def refused_cleanup(self):
            raise WorkspaceError('Injected Docker cleanup refusal')
        with monkeypatch.context() as fault:
            fault.setattr(Workspace, 'cleanup', refused_cleanup)
            await RunRepository(database).cancel(task.id, run.id)
            await asyncio.wait_for(job, 15)
        detail = await RunRepository(database).detail(task.id, run.id)
        assert detail.status == 'running' and detail.finished_at is None and detail.error
        assert not await absent(run.id)
        assert (await RunRepository(database).detail(other.id, queued.id)).status == 'queued'
        await RunRepository(database).cancel(other.id, queued.id)
        await expire_lease(database, run.id)
        monkeypatch.setattr(worker_module, 'RECOVERY_QUIESCE_SECONDS', 0)
        recovery_stop = asyncio.Event()
        recovery = asyncio.create_task(Worker(database, *repositories, engine=ExecutionEngine()).run(recovery_stop))
        try:
            await eventually(lambda: RunRepository(database).detail(task.id, run.id), lambda value: value.status == 'cancelled', timeout=30)
            assert await absent(run.id)
        finally:
            recovery_stop.set()
            await asyncio.wait_for(recovery, 15)
    finally:
        stop.set()
        await asyncio.wait_for(job, 30)
        await ExecutionEngine().cleanup(run.id)



async def test_worker_uses_custom_executor_instead_of_planner(database, repositories):
    model_repository = repositories[0]
    planner = await model_repository.load()
    await model_repository.save(
        planner.model_copy(update={
            'executor_base_url': 'https://executor.invalid/v1',
            'executor_model': 'custom-executor',
        }),
        api_key=None,
        executor_api_key='executor-secret',
    )
    task, run = await enqueue(database)
    engine = ControlledEngine()
    async with running_worker(database, repositories, engine) as (stop, job):
        assert await asyncio.wait_for(engine.started.get(), 5) == run.id
        actual = engine.models[0]
        assert actual.base_url == 'https://executor.invalid/v1'
        assert actual.model == 'custom-executor'
        assert actual.api_key == 'executor-secret'
        assert actual.model != planner.model and actual.api_key != planner.api_key
        async with database.session() as session:
            persisted = await session.get(RunRow, run.id)
            assert persisted.model_endpoint == 'https://executor.invalid/v1'
            assert persisted.model_name == 'custom-executor'
        engine.release.put_nowait(None)
        await eventually(
            lambda: RunRepository(database).detail(task.id, run.id),
            lambda value: value.status == 'completed',
        )
        stop.set()
        await asyncio.wait_for(job, 5)


async def test_configured_keyless_model_executes_and_completes(database, repositories):
    async with database.session() as session, session.begin():
        model = await session.get(ModelSettingsRow, 1)
        model.api_key = ''
    task, run = await enqueue(database)
    engine = ControlledEngine()
    async with running_worker(database, repositories, engine) as (stop, job):
        assert await asyncio.wait_for(engine.started.get(), 5) == run.id
        engine.release.put_nowait(None)
        completed = await eventually(lambda: RunRepository(database).detail(task.id, run.id), lambda value: value.status == 'completed')
        assert completed.report == 'External check passed'
        assert engine.git_auth_strategies == ['ssh_key']
        assert engine.cleanups == [run.id]
        stop.set()
        await asyncio.wait_for(job, 5)
