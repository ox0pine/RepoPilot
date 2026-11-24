from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response

from repopilot.api.errors import domain_call
from repopilot.api.security import require_auth
from repopilot.application.tasks import TaskService
from repopilot.domain.context import ResolvedCommit
from repopilot.domain.tasks import (
    ApproveGoalRequest,
    CreateTask,
    GenerateGoalRequest,
    ResolveCommitRequest,
    TaskDetail,
    TaskList,
    TaskRevisionRequest,
    TaskStats,
    TaskStatus,
)


def build_router(service: TaskService) -> APIRouter:
    router = APIRouter(prefix='/tasks', tags=['tasks'], dependencies=[Depends(require_auth)])

    @router.post('', response_model=TaskDetail, status_code=201)
    async def create_task(payload: CreateTask) -> TaskDetail:
        return await domain_call(service.create(payload))

    @router.post('/resolve-commit', response_model=ResolvedCommit)
    async def resolve_commit(payload: ResolveCommitRequest) -> ResolvedCommit:
        return await domain_call(service.resolve_commit(payload))

    @router.get('', response_model=TaskList)
    async def list_tasks(
        limit: int = Query(10, ge=1, le=50), cursor: str | None = None,
        status: TaskStatus | None = None, repository: str | None = None,
        query: str | None = None, archived: bool = False,
    ) -> TaskList:
        return await domain_call(service.list(limit, cursor, status, repository, query, archived))

    @router.get('/stats', response_model=TaskStats)
    async def task_stats(archived: bool = False) -> TaskStats:
        return await domain_call(service.stats(archived))

    @router.get('/repositories', response_model=list[str])
    async def task_repositories(archived: bool = False) -> list[str]:
        return await domain_call(service.repositories(archived))

    @router.get('/{task_id}', response_model=TaskDetail)
    async def task_detail(task_id: UUID) -> TaskDetail:
        return await domain_call(service.detail(task_id))

    @router.post('/{task_id}/goal', response_model=TaskDetail)
    async def generate_goal(task_id: UUID, payload: GenerateGoalRequest) -> TaskDetail:
        return await domain_call(service.generate(task_id, payload))

    @router.post('/{task_id}/approve', response_model=TaskDetail)
    async def approve_goal(task_id: UUID, payload: ApproveGoalRequest) -> TaskDetail:
        return await domain_call(service.approve(task_id, payload))

    @router.post('/{task_id}/archive', response_model=TaskDetail)
    async def archive_task(task_id: UUID, payload: TaskRevisionRequest) -> TaskDetail:
        return await domain_call(service.archive(task_id, payload))

    @router.post('/{task_id}/unarchive', response_model=TaskDetail)
    async def unarchive_task(task_id: UUID, payload: TaskRevisionRequest) -> TaskDetail:
        return await domain_call(service.unarchive(task_id, payload))

    @router.delete('/{task_id}', status_code=204, response_class=Response)
    async def delete_task(task_id: UUID, payload: TaskRevisionRequest) -> Response:
        await domain_call(service.delete(task_id, payload))
        return Response(status_code=204)

    return router
