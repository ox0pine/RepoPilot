from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from factories import approved_task, make_request, make_source
from sqlalchemy import event, func, select

from repopilot.domain.tasks import TaskError
from repopilot.persistence.database import TaskGoalRow, TaskMessageRow, TaskRow
from repopilot.persistence.deliveries import RunDeliveryRow
from repopilot.persistence.runs import RunEventRow, RunRepository, RunRow
from repopilot.persistence.tasks import TaskRepository


async def _add_delivery(database, run_id, status: str) -> None:
    now = datetime.now(UTC)
    async with database.session() as session, session.begin():
        session.add(RunDeliveryRow(
            run_id=run_id, status=status, branch=f'repopilot/run-{run_id}',
            attempt_token=uuid4(), lease_expires_at=now + timedelta(minutes=30),
            commit_message=f'RepoPilot Run {run_id}', created_at=now, updated_at=now,
        ))


async def _finish_claimed_run(runs: RunRepository, run_id) -> None:
    claimed = await runs.claim()
    assert claimed is not None and claimed.id == run_id
    assert await runs.finish(run_id, claimed.worker_token, status='completed') is not None


async def test_summary_uses_latest_run_and_two_read_queries(database):
    repo, runs = TaskRepository(database), RunRepository(database)
    delivered = await approved_task(database, 1)
    delivered_run = await runs.create(delivered.id, make_request(delivered))
    await _finish_claimed_run(runs, delivered_run.id)
    await _add_delivery(database, delivered_run.id, 'completed')

    superseded = await approved_task(database, 2)
    old_run = await runs.create(superseded.id, make_request(superseded))
    await _finish_claimed_run(runs, old_run.id)
    await _add_delivery(database, old_run.id, 'failed')
    superseded = await repo.detail(superseded.id)
    latest_run = await runs.create(superseded.id, make_request(superseded))
    without_run = await repo.create(make_source(3))

    statements = []
    def capture(_connection, _cursor, statement, _parameters, _context, _many):
        if statement.lstrip().upper().split(None, 1)[0] not in {'BEGIN', 'COMMIT'}:
            statements.append(statement)

    event.listen(database.engine.sync_engine, 'before_cursor_execute', capture)
    try:
        page = await repo.list(50)
    finally:
        event.remove(database.engine.sync_engine, 'before_cursor_execute', capture)

    assert len(statements) == 2
    assert all(statement.lstrip().upper().startswith('SELECT') for statement in statements)
    items = {item.id: item for item in page.items}
    assert items[delivered.id].latest_run is not None
    assert items[delivered.id].latest_run.run_id == delivered_run.id
    assert items[delivered.id].latest_run.status == 'completed'
    assert items[delivered.id].latest_run.finished_at is not None
    assert items[delivered.id].latest_run.delivery_status == 'completed'
    assert items[superseded.id].latest_run is not None
    assert items[superseded.id].latest_run.run_id == latest_run.id
    assert items[superseded.id].latest_run.status == 'queued'
    assert items[superseded.id].latest_run.delivery_status is None
    assert items[without_run.id].latest_run is None
    assert (await repo.detail(superseded.id)).latest_run.run_id == latest_run.id


async def test_repository_literal_search_archive_and_filtered_pagination(database):
    repo = TaskRepository(database)
    special = await repo.create(make_source(1, issue_title='Fix 100% _under_ score'))
    second = await repo.create(make_source(
        2, repository_url='https://github.com/other/project',
        issue_url='https://github.com/other/project/issues/2', issue_title='Second issue',
    ))
    third = await repo.create(make_source(3, issue_title='Third issue'))
    archived = await repo.set_archived(second.id, second.revision, True)

    assert archived.archived_at is not None
    assert {item.id for item in (await repo.list(10)).items} == {special.id, third.id}
    assert [item.id for item in (await repo.list(10, archived=True)).items] == [second.id]
    assert (await repo.stats()).total == 2
    assert (await repo.stats(archived=True)).total == 1
    assert await repo.repositories() == ['https://github.com/example/repo']
    assert await repo.repositories(archived=True) == ['https://github.com/other/project']

    normalized = await repo.list(10, repository='https://github.com/EXAMPLE/REPO.git/')
    assert {item.id for item in normalized.items} == {special.id, third.id}
    assert [item.id for item in (await repo.list(10, query='100%')).items] == [special.id]
    assert [item.id for item in (await repo.list(10, query='_UNDER_')).items] == [special.id]
    assert [item.id for item in (await repo.list(10, query='%')).items] == [special.id]
    assert [
        item.id for item in (await repo.list(10, query='other/PROJECT', archived=True)).items
    ] == [second.id]
    assert [
        item.id for item in (await repo.list(10, query='ISSUES/2', archived=True)).items
    ] == [second.id]
    with pytest.raises(TaskError) as too_long:
        await repo.list(10, query='x' * 201)
    assert too_long.value.status_code == 422
    with pytest.raises(TaskError) as invalid_repository:
        await repo.list(10, repository='not-a-url')
    assert invalid_repository.value.status_code == 422

    first = await repo.list(1, repository='https://github.com/example/repo', query='issue')
    assert first.next_cursor is not None
    second_page = await repo.list(
        1, first.next_cursor, repository='https://github.com/example/repo', query='issue',
    )
    assert {first.items[0].id, second_page.items[0].id} == {special.id, third.id}
    assert second_page.next_cursor is None


async def test_archive_unarchive_revision_and_idempotency(database):
    repo = TaskRepository(database)
    task = await repo.create(make_source())
    with pytest.raises(TaskError) as stale:
        await repo.set_archived(task.id, task.revision + 1, True)
    assert stale.value.status_code == 409

    archived = await repo.set_archived(task.id, task.revision, True)
    duplicate = await repo.set_archived(task.id, task.revision, True)
    assert archived.archived_at is not None
    assert duplicate.revision == archived.revision
    with pytest.raises(TaskError) as stale_restore:
        await repo.set_archived(task.id, task.revision, False)
    assert stale_restore.value.status_code == 409
    restored = await repo.set_archived(task.id, archived.revision, False)
    assert restored.archived_at is None and restored.revision == archived.revision + 1
    assert (await repo.stats()).total == 1


async def test_generation_and_active_runs_reject_archive_and_delete(database):
    repo, runs = TaskRepository(database), RunRepository(database)
    generating = await repo.create(make_source(1))
    attempt = await repo.start_generation(generating.id, generating.revision, 'generate')
    generating = await repo.detail(generating.id)
    for operation in (
        repo.set_archived(generating.id, generating.revision, True),
        repo.delete(generating.id, generating.revision),
    ):
        with pytest.raises(TaskError) as conflict:
            await operation
        assert conflict.value.status_code == 409
    await repo.fail_generation(generating.id, attempt.generation_id, 'stop')

    queued = await approved_task(database, 2)
    queued_run = await runs.create(queued.id, make_request(queued))
    queued = await repo.detail(queued.id)
    with pytest.raises(TaskError) as queued_conflict:
        await repo.set_archived(queued.id, queued.revision, True)
    assert queued_conflict.value.status_code == 409
    await runs.cancel(queued.id, queued_run.id)

    running = await approved_task(database, 3)
    active = await runs.create(running.id, make_request(running))
    claimed = await runs.claim()
    assert claimed is not None and claimed.id == active.id
    running = await repo.detail(running.id)
    with pytest.raises(TaskError) as running_conflict:
        await repo.delete(running.id, running.revision)
    assert running_conflict.value.status_code == 409


@pytest.mark.parametrize('operation', ['archive', 'delete'])
async def test_active_delivery_rejects_archive_and_delete(database, operation):
    repo, runs = TaskRepository(database), RunRepository(database)
    task = await approved_task(database)
    run = await runs.create(task.id, make_request(task))
    await _finish_claimed_run(runs, run.id)
    await _add_delivery(database, run.id, 'delivering')
    task = await repo.detail(task.id)

    with pytest.raises(TaskError) as conflict:
        if operation == 'archive':
            await repo.set_archived(task.id, task.revision, True)
        else:
            await repo.delete(task.id, task.revision)
    assert conflict.value.status_code == 409


async def test_delete_removes_only_task_dependency_graph(database):
    repo, runs = TaskRepository(database), RunRepository(database)
    task = await approved_task(database)
    run = await runs.create(task.id, make_request(task))
    await _finish_claimed_run(runs, run.id)
    await _add_delivery(database, run.id, 'failed')
    unrelated = await repo.create(make_source(2))
    current = await repo.detail(task.id)
    with pytest.raises(TaskError) as stale:
        await repo.delete(task.id, current.revision - 1)
    assert stale.value.status_code == 409

    await repo.delete(task.id, current.revision)
    with pytest.raises(TaskError) as missing:
        await repo.detail(task.id)
    assert missing.value.status_code == 404
    async with database.session() as session:
        for model in (RunDeliveryRow, RunEventRow, RunRow, TaskMessageRow, TaskGoalRow):
            if model in (TaskMessageRow, TaskGoalRow, RunRow):
                count = await session.scalar(
                    select(func.count()).select_from(model).where(model.task_id == task.id),
                )
            else:
                count = await session.scalar(
                    select(func.count()).select_from(model).where(model.run_id == run.id),
                )
            assert count == 0
        assert await session.get(TaskRow, task.id) is None
        assert await session.get(TaskRow, unrelated.id) is not None


async def test_task_workbench_api_archive_filters_and_delete(api_client):
    client, _, _ = api_client
    payload = {
        'repository_url': 'https://github.com/example/repo', 'baseline_commit': 'a' * 40,
        'issue_url': 'https://github.com/example/repo/issues/1',
    }
    task = (await client.post('/api/tasks', json=payload)).json()
    path = '/api/tasks/' + task['id']
    assert (await client.get('/api/tasks/repositories')).json() == [task['repository_url']]
    assert (await client.get('/api/tasks', params={'repository': 'not-a-url'})).status_code == 422

    response = await client.post(path + '/archive', json={'expected_revision': task['revision']})
    assert response.status_code == 200 and response.json()['archived_at'] is not None
    assert (await client.get('/api/tasks')).json()['items'] == []
    archived = await client.get('/api/tasks', params={'archived': True, 'query': 'example issue'})
    assert [item['id'] for item in archived.json()['items']] == [task['id']]
    task = response.json()
    response = await client.request('DELETE', path, json={'expected_revision': task['revision']})
    assert response.status_code == 204 and response.content == b''
    assert (await client.get(path)).status_code == 404
