from __future__ import annotations

import asyncio
import logging
import signal
from contextlib import suppress
from uuid import UUID, uuid4

from sqlalchemy.exc import SQLAlchemyError

from repopilot.config import get_settings
from repopilot.domain.runs import ClaimedRun
from repopilot.domain.tasks import TaskError
from repopilot.execution.engine import EmissionError, ExecutionEngine, ExecutionResult
from repopilot.execution.git import GitHubGitCredentials
from repopilot.execution.workspace import WorkspaceError
from repopilot.persistence.database import Database
from repopilot.persistence.runs import RunRepository
from repopilot.persistence.settings import (
    GitHubEncryptionUnavailableError,
    GitHubSettingsRepository,
    SettingsRepository,
    SettingsStorageError,
)
from repopilot.persistence.workers import WorkerHeartbeatRepository

HEARTBEAT_SECONDS = 2
POLL_SECONDS = 1
CANCEL_POLL_SECONDS = 1
LEASE_RENEW_SECONDS = 2
RECOVERY_SCAN_SECONDS = 5
# Workspace Docker CLI calls default to 60 seconds. Let every old create/start
# process finish before the final absence check after a worker ownership change.
RECOVERY_QUIESCE_SECONDS = 65
_OPERATIONAL_ERRORS = (OSError, RuntimeError, SQLAlchemyError, TaskError, WorkspaceError)
logger = logging.getLogger(__name__)


class _PersistenceFailure(Exception):
    """Leave the run recoverable rather than writing an unconfirmed outcome."""


class _RunSink:
    """The only writer of durable run state during execution."""

    def __init__(self, repository: RunRepository, run: ClaimedRun,
                 secrets: tuple[str, ...], lease_lost: asyncio.Event) -> None:
        self.repository = repository
        self.run = run
        self.secrets = secrets
        self.lease_lost = lease_lost

    async def event(self, kind: str, payload: dict) -> None:
        if self.lease_lost.is_set():
            raise _PersistenceFailure
        try:
            if not await self.repository.append_event(
                self.run.id, self.run.worker_token, kind, payload, secrets=self.secrets,
            ):
                raise _PersistenceFailure
        except _OPERATIONAL_ERRORS:
            raise _PersistenceFailure from None

    async def metadata(self, *, image_id: str | None = None,
                       setup_command: str | None = None,
                       check_command: str | None = None) -> None:
        if self.lease_lost.is_set():
            raise _PersistenceFailure
        if image_id is not None and not await self.repository.set_image_id(
            self.run.id, self.run.worker_token, image_id,
        ):
            raise _PersistenceFailure
        if setup_command is not None and not await self.repository.set_execution_commands(
            self.run.id, self.run.worker_token, setup_command=setup_command,
            check_command=check_command or '',
        ):
            raise _PersistenceFailure


class Worker:
    def __init__(self, database: Database, model_repository: SettingsRepository,
                 github_repository: GitHubSettingsRepository, *,
                 engine: ExecutionEngine | None = None, concurrency: int = 2) -> None:
        if not 1 <= concurrency <= 8:
            raise ValueError('Worker concurrency must be between 1 and 8')
        self.database = database
        self.model_repository = model_repository
        self.github_repository = github_repository
        self.engine = engine if engine is not None else ExecutionEngine()
        self.concurrency = concurrency
        self.repository = RunRepository(database)
        self.worker_heartbeats = WorkerHeartbeatRepository(database)

    async def _heartbeat(self, worker_id: UUID, lost: asyncio.Event,
                         stopping: asyncio.Event) -> None:
        try:
            while True:
                await asyncio.sleep(HEARTBEAT_SECONDS)
                async with asyncio.timeout(HEARTBEAT_SECONDS):
                    await self.worker_heartbeats.heartbeat(worker_id)
        except asyncio.CancelledError:
            raise
        except _OPERATIONAL_ERRORS:
            lost.set()
            stopping.set()
            logger.error('Worker heartbeat failed; stopping execution')

    async def _renew_lease(self, run: ClaimedRun, lease_lost: asyncio.Event) -> None:
        try:
            while True:
                await asyncio.sleep(LEASE_RENEW_SECONDS)
                async with asyncio.timeout(LEASE_RENEW_SECONDS):
                    renewed = await self.repository.renew_lease(run.id, run.worker_token)
                if not renewed:
                    lease_lost.set()
                    return
        except asyncio.CancelledError:
            raise
        except _OPERATIONAL_ERRORS:
            lease_lost.set()
            logger.error('Run lease renewal failed; stopping this execution')

    async def _cleanup(self, run: ClaimedRun) -> bool:
        try:
            await self.engine.cleanup(run.id)
            return True
        except _OPERATIONAL_ERRORS:
            # Never log exception text: provider/transport exceptions can contain
            # credentials, SQL parameters or untrusted repository output.
            logger.error('Run container cleanup failed; retaining running state')
            with suppress(Exception):
                await self.repository.record_cleanup_error(run.id, run.worker_token)
            return False

    async def _recover(self, stop: asyncio.Event, lost: asyncio.Event) -> bool:
        recovered: list[tuple[ClaimedRun, asyncio.Event, asyncio.Task[None]]] = []

        def ownership_lost() -> bool:
            return lost.is_set() or any(lease_lost.is_set() for _, lease_lost, _ in recovered)

        try:
            for summary in await self.repository.running(expired_only=True):
                if ownership_lost():
                    return False
                run = await self.repository.recover(summary.id)
                if run is None:
                    continue
                lease_lost = asyncio.Event()
                renewal = asyncio.create_task(self._renew_lease(run, lease_lost))
                recovered.append((run, lease_lost, renewal))
                if not await self._cleanup(run):
                    return False
            if ownership_lost():
                return False
            if recovered:
                # A dead worker may already have a daemon create/start in flight even
                # though the first scan saw no container. Wait out its bounded CLI
                # processes, then remove late arrivals before writing a terminal run.
                try:
                    async with asyncio.timeout(RECOVERY_QUIESCE_SECONDS):
                        while not ownership_lost():
                            await asyncio.sleep(1)
                except TimeoutError:
                    pass
            for run, lease_lost, renewal in recovered:
                if ownership_lost() or not await self._cleanup(run):
                    return False
                renewal.cancel()
                await asyncio.gather(renewal, return_exceptions=True)
                if ownership_lost():
                    return False
                finished = await self.repository.finish(
                    run.id, run.worker_token, status='interrupted',
                    error='执行进程已中断，请从基准版本重新执行', cleanup_confirmed=True,
                )
                if finished is None:
                    return False
            return not stop.is_set() and not lost.is_set()
        finally:
            for _, _, renewal in recovered:
                renewal.cancel()
            await asyncio.gather(*(renewal for _, _, renewal in recovered), return_exceptions=True)

    async def _cancel_watch(self, run: ClaimedRun) -> None:
        while True:
            if await self.repository.cancellation_requested(run.id, run.worker_token):
                return
            await asyncio.sleep(CANCEL_POLL_SECONDS)

    async def _execute(self, run: ClaimedRun, stop: asyncio.Event, lost: asyncio.Event) -> bool:
        secrets: tuple[str, ...] = ()
        persistence_failed = False
        lease_lost = asyncio.Event()

        async def execute() -> ExecutionResult:
            nonlocal secrets, persistence_failed
            if lost.is_set() or stop.is_set() or lease_lost.is_set():
                return ExecutionResult('cancelled', '', '', [])
            try:
                saved = await self.model_repository.load()
                model = saved.executor_settings()
                github = await self.github_repository.load()
            except SettingsStorageError:
                persistence_failed = True
                raise _PersistenceFailure from None
            token = github.api_token.get_secret_value()
            private_key = github.private_key.get_secret_value()
            secrets = (saved.api_key, saved.executor_api_key, model.api_key, token, private_key)
            if lease_lost.is_set():
                raise _PersistenceFailure
            if not await self.repository.set_model(
                run.id, run.worker_token, endpoint=model.base_url, model=model.model,
            ):
                persistence_failed = True
                raise _PersistenceFailure
            if not model.model.strip() or not (private_key or token):
                return ExecutionResult('blocked', '执行需要已选择的模型和 GitHub 克隆凭据', '', [])
            git_auth_strategy = 'ssh_key' if private_key else 'https_token'

            if lost.is_set() or stop.is_set():
                return ExecutionResult('cancelled', '', '', [])
            return await self.engine.run(
                run_id=run.id, source=run.source_snapshot, goal=run.goal_content,
                model=model,
                github_credentials=GitHubGitCredentials(api_token=token, private_key=private_key),
                git_auth_strategy=git_auth_strategy, image=run.image,
                sink=_RunSink(self.repository, run, secrets, lease_lost),
            )

        task = asyncio.create_task(execute())
        cancellation = asyncio.create_task(self._cancel_watch(run))
        stopping = asyncio.create_task(stop.wait())
        lock_loss = asyncio.create_task(lost.wait())
        renewal = asyncio.create_task(self._renew_lease(run, lease_lost))
        lease_loss = asyncio.create_task(lease_lost.wait())
        result: ExecutionResult | None = None
        status = 'failed'
        error: str | None = None
        retain_running = False
        try:
            done, _ = await asyncio.wait(
                (task, cancellation, stopping, lock_loss, lease_loss),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if lost.is_set() or lease_lost.is_set():
                retain_running = True
            elif cancellation in done:
                # A failed cancellation read is a persistence failure, not a
                # request to cancel. Do not invent a terminal state.
                cancellation.result()
                status = 'cancelled'
            elif stop.is_set():
                status = 'cancelled'
            else:
                result = task.result()
                status = result.status
                if status in {'failed', 'blocked', 'exhausted'}:
                    error = result.report
        except (SettingsStorageError, _PersistenceFailure, EmissionError, TaskError):
            retain_running = True
        except GitHubEncryptionUnavailableError:
            status, error = 'blocked', '执行需要有效的 GitHub 凭据加密主密钥'
        except asyncio.CancelledError:
            # Also support cancellation by an embedding process: finish cleanup
            # but leave ownership for startup recovery, then propagate.
            retain_running = True
            raise
        except _OPERATIONAL_ERRORS:
            if cancellation.done() and not cancellation.cancelled() and cancellation.exception() is not None:
                retain_running = True
            else:
                status, error = 'failed', '执行失败；成果未能完整捕获，请查看已保存的执行记录'
        finally:
            if not task.done():
                task.cancel()
            # Await the engine's own cancellation/finally path before the
            # idempotent second cleanup, preventing a late container creation.
            await asyncio.gather(task, return_exceptions=True)
            for watcher in (cancellation, stopping, lock_loss, lease_loss):
                watcher.cancel()
            await asyncio.gather(
                cancellation, stopping, lock_loss, lease_loss, return_exceptions=True,
            )
            try:
                cleaned = await self._cleanup(run)
            finally:
                renewal.cancel()
                await asyncio.gather(renewal, return_exceptions=True)
        if not cleaned or retain_running or persistence_failed or lost.is_set() or lease_lost.is_set():
            return False
        finished = await self.repository.finish(
            run.id, run.worker_token, status=status,
            report=result.report if result else '', patch=result.patch if result else '',
            checks=result.checks if result else (), error=error,
            cleanup_confirmed=True, secrets=secrets,
        )
        return (
            finished is not None and not stop.is_set()
            and not lost.is_set() and not lease_lost.is_set()
        )

    async def run(self, stop: asyncio.Event | None = None) -> None:
        stop = stop if stop is not None else asyncio.Event()
        lost = asyncio.Event()
        stopping = asyncio.Event()
        active: set[asyncio.Task[bool]] = set()
        worker_id = uuid4()
        heartbeat: asyncio.Task[None] | None = None
        heartbeat_started = False

        async def watch_stop() -> None:
            await stop.wait()
            stopping.set()

        async def execute_slot(run: ClaimedRun) -> bool:
            try:
                succeeded = await self._execute(run, stopping, lost)
            except Exception:
                stopping.set()
                raise
            if not succeeded:
                stopping.set()
            return succeeded

        stop_watcher = asyncio.create_task(watch_stop())
        try:
            if stop.is_set():
                return
            heartbeat_started = True
            await self.worker_heartbeats.start(worker_id)
            heartbeat = asyncio.create_task(self._heartbeat(worker_id, lost, stopping))
            if not await self._recover(stopping, lost):
                return
            loop = asyncio.get_running_loop()
            next_recovery = loop.time() + RECOVERY_SCAN_SECONDS
            while not stopping.is_set():
                done = {task for task in active if task.done()}
                for task in done:
                    active.remove(task)
                    try:
                        if not await task:
                            stopping.set()
                    except _OPERATIONAL_ERRORS:
                        stopping.set()
                        logger.error('Run slot failed; stopping claims and cancelling other slots')
                if stopping.is_set():
                    break
                if loop.time() >= next_recovery:
                    # The expired-only repository query uses runs_recovery; do not
                    # turn the one-second claim poll into a full running-row scan.
                    if not await self._recover(stopping, lost):
                        stopping.set()
                        break
                    next_recovery = loop.time() + RECOVERY_SCAN_SECONDS
                while len(active) < self.concurrency and not stopping.is_set():
                    try:
                        run = await self.repository.claim()
                    except _OPERATIONAL_ERRORS:
                        stopping.set()
                        logger.error('Run claim failed; stopping claims and cancelling other slots')
                        break
                    if run is None:
                        break
                    active.add(asyncio.create_task(execute_slot(run)))
                if stopping.is_set():
                    break
                if active:
                    await asyncio.wait(
                        active, timeout=POLL_SECONDS, return_when=asyncio.FIRST_COMPLETED,
                    )
                else:
                    await asyncio.sleep(POLL_SECONDS)
        except asyncio.CancelledError:
            raise
        except _OPERATIONAL_ERRORS:
            logger.error('Worker stopped safely; unfinished runs will require recovery')
        finally:
            stopping.set()
            stop_watcher.cancel()
            await asyncio.gather(stop_watcher, return_exceptions=True)
            if active:
                await asyncio.gather(*active, return_exceptions=True)
            if heartbeat is not None:
                heartbeat.cancel()
                await asyncio.gather(heartbeat, return_exceptions=True)
            if heartbeat_started:
                try:
                    await self.worker_heartbeats.remove(worker_id)
                except _OPERATIONAL_ERRORS:
                    logger.error('Worker heartbeat cleanup failed')


async def _main() -> None:
    settings = get_settings()
    database = Database(settings.database_url)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signum, stop.set)
    try:
        await database.initialize()
        model_repository = SettingsRepository(database, settings.github_credentials_key)
        await model_repository.initialize()
        await Worker(
            database, model_repository,
            GitHubSettingsRepository(database, settings.github_credentials_key),
            engine=ExecutionEngine(
                baseline_check_timeout=settings.execution_baseline_timeout,
                final_check_timeout=settings.execution_final_timeout,
            ),
            concurrency=settings.worker_concurrency,
        ).run(stop)
    finally:
        await database.close()
        for signum in (signal.SIGTERM, signal.SIGINT):
            loop.remove_signal_handler(signum)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(name)s: %(message)s')
    asyncio.run(_main())


if __name__ == '__main__':
    main()
