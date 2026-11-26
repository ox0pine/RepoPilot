from __future__ import annotations

import asyncio
from contextlib import suppress
from uuid import UUID

from repopilot.domain.context import ResolvedCommit
from repopilot.domain.tasks import (
    ApproveGoalRequest,
    CreateTask,
    GenerateGoalRequest,
    ResolveCommitRequest,
    TaskDetail,
    TaskError,
    TaskList,
    TaskRevisionRequest,
    TaskStats,
    TaskStatus,
)
from repopilot.integration.goals import GoalClient
from repopilot.integration.task_sources import GitHubSourceClient
from repopilot.persistence.settings import (
    GitHubEncryptionUnavailableError,
    GitHubSettingsRepository,
    SettingsRepository,
    SettingsStorageError,
)
from repopilot.persistence.tasks import INTERRUPTED_ERROR, GenerationAttempt, TaskRepository

GENERATION_RENEW_SECONDS = 30


class TaskService:
    def __init__(
        self, repository: TaskRepository, settings_repository: SettingsRepository,
        github_settings_repository: GitHubSettingsRepository,
        source_client: GitHubSourceClient, goal_client: GoalClient,
    ) -> None:
        self.repository = repository
        self.settings_repository = settings_repository
        self.github_settings_repository = github_settings_repository
        self.source_client = source_client
        self.goal_client = goal_client

    async def _github_token(self) -> str:
        try:
            settings = await self.github_settings_repository.load()
        except GitHubEncryptionUnavailableError:
            raise TaskError(503, "GitHub 凭据无法解密，请先在设置中配置 GitHub") from None
        except SettingsStorageError:
            raise TaskError(503, "GitHub 配置暂时不可用，请检查设置后重试") from None
        api_token = settings.api_token.get_secret_value()
        if not api_token:
            raise TaskError(503, "请先在设置中配置 GitHub API Token")
        return api_token

    async def create(self, payload: CreateTask) -> TaskDetail:
        source = await self.source_client.fetch(payload, await self._github_token())
        return await self.repository.create(source)

    async def resolve_commit(self, payload: ResolveCommitRequest) -> ResolvedCommit:
        return await self.source_client.resolve_commit(
            payload.repository_url, payload.ref, await self._github_token(),
        )

    async def detail(self, task_id: UUID) -> TaskDetail:
        return await self.repository.detail(task_id)

    async def list(
        self, limit: int = 10, cursor: str | None = None, status: TaskStatus | None = None,
        repository: str | None = None, query: str | None = None, archived: bool = False,
    ) -> TaskList:
        return await self.repository.list(limit, cursor, status, repository, query, archived)

    async def stats(self, archived: bool = False) -> TaskStats:
        return await self.repository.stats(archived)

    async def repositories(self, archived: bool = False) -> list[str]:
        return await self.repository.repositories(archived)

    async def _cancel_attempt(self, attempt: GenerationAttempt) -> None:
        # Shield the short cleanup transaction from the cancelled HTTP request.
        # If persistence is unavailable, the database lease remains the fallback.
        cleanup = asyncio.create_task(self.repository.fail_generation(
            attempt.task_id, attempt.generation_id, INTERRUPTED_ERROR,
        ))
        with suppress(asyncio.CancelledError):
            outcomes = await asyncio.shield(asyncio.gather(cleanup, return_exceptions=True))
            outcome = outcomes[0]
            if isinstance(outcome, BaseException) and not isinstance(
                outcome, (Exception, asyncio.CancelledError),
            ):
                raise outcome

    async def _renew_attempt(self, attempt: GenerationAttempt) -> None:
        while True:
            await asyncio.sleep(GENERATION_RENEW_SECONDS)
            # A stuck renewal must not leave the model call running after its lease.
            async with asyncio.timeout(GENERATION_RENEW_SECONDS):
                renewed = await self.repository.renew_generation(
                    attempt.task_id, attempt.generation_id,
                )
            if not renewed:
                raise TaskError(409, "目标已更新，请重新确认")

    async def generate(self, task_id: UUID, payload: GenerateGoalRequest) -> TaskDetail:
        # Resolve the short commit even when cancellation arrives during startup,
        # so a committed generating row can still be retired immediately.
        start = asyncio.create_task(self.repository.start_generation(
            task_id, payload.expected_revision, payload.action, payload.feedback,
        ))
        try:
            attempt = await asyncio.shield(start)
        except asyncio.CancelledError:
            with suppress(asyncio.CancelledError):
                outcomes = await asyncio.shield(asyncio.gather(start, return_exceptions=True))
                outcome = outcomes[0]
                if isinstance(outcome, GenerationAttempt):
                    await self._cancel_attempt(outcome)
                elif isinstance(outcome, BaseException) and not isinstance(
                    outcome, (Exception, asyncio.CancelledError),
                ):
                    raise outcome
            raise

        async def complete() -> TaskDetail | None:
            try:
                settings = (await self.settings_repository.load()).model_copy(deep=True)
            except SettingsStorageError:
                raise TaskError(503, "模型配置暂时不可用，请检查设置后重试") from None
            if not settings.model.strip():
                raise TaskError(503, "请先在设置中配置并选择模型")
            generation = asyncio.create_task(self.goal_client.generate(
                settings, attempt.source_snapshot, attempt.previous_goal, attempt.feedback,
            ))
            renewal = asyncio.create_task(self._renew_attempt(attempt))
            try:
                done, _ = await asyncio.wait(
                    (generation, renewal), return_when=asyncio.FIRST_COMPLETED,
                )
                if renewal in done:
                    # Lease loss or a failed renewal wins over an unbounded model call.
                    await renewal
                content = await generation
            finally:
                generation.cancel()
                renewal.cancel()
                await asyncio.gather(generation, renewal, return_exceptions=True)
            return await self.repository.complete_generation(
                task_id, attempt.generation_id, content, settings.model,
            )

        try:
            outcomes = await asyncio.gather(complete(), return_exceptions=True)
            outcome = outcomes[0]
            if isinstance(outcome, TaskError):
                result = await self.repository.fail_generation(
                    task_id, attempt.generation_id, outcome.detail,
                )
                if result is None:
                    raise TaskError(409, "目标已更新，请重新确认") from None
                raise outcome
            if isinstance(outcome, asyncio.CancelledError):
                raise outcome
            if isinstance(outcome, BaseException):
                if not isinstance(outcome, Exception):
                    raise outcome
                # Never persist a raw provider/driver exception or return its text.
                error = TaskError(502, "目标生成失败，请稍后重试")
                result = await self.repository.fail_generation(
                    task_id, attempt.generation_id, error.detail,
                )
                if result is None:
                    raise TaskError(409, "目标已更新，请重新确认") from None
                raise error from None
            result = outcome
            if result is None:
                raise TaskError(409, "目标已更新，请重新确认")
            return result
        except asyncio.CancelledError:
            await self._cancel_attempt(attempt)
            raise

    async def approve(self, task_id: UUID, payload: ApproveGoalRequest) -> TaskDetail:
        return await self.repository.approve(
            task_id, payload.expected_revision, payload.goal_version,
        )

    async def archive(self, task_id: UUID, payload: TaskRevisionRequest) -> TaskDetail:
        return await self.repository.set_archived(task_id, payload.expected_revision, True)

    async def unarchive(self, task_id: UUID, payload: TaskRevisionRequest) -> TaskDetail:
        return await self.repository.set_archived(task_id, payload.expected_revision, False)

    async def delete(self, task_id: UUID, payload: TaskRevisionRequest) -> None:
        await self.repository.delete(task_id, payload.expected_revision)
