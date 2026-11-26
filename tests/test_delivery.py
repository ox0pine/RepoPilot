from __future__ import annotations

import asyncio
import os
import subprocess
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from factories import PATCH, completed_run, make_goal, make_source
from pydantic import ValidationError
from sqlalchemy import event

from repopilot.domain.runs import (
    CreateDeliveryRequest,
    CreateRunRequest,
    RunDelivery,
    render_delivery_templates,
)
from repopilot.domain.tasks import TaskError
from repopilot.execution.git import GitHubGitCredentials
from repopilot.integration import delivery as delivery_module
from repopilot.integration.delivery import DeliveryService
from repopilot.persistence.deliveries import DeliveryClaim, DeliveryRepository, RunDeliveryRow
from repopilot.persistence.runs import RunRepository
from repopilot.persistence.settings import GitHubEncryptionUnavailableError
from repopilot.persistence.tasks import TaskRepository


def test_delivery_request_accepts_only_bounded_supported_templates():
    assert CreateDeliveryRequest().model_dump() == {
        'branch_template': None, 'commit_message_template': None,
    }
    payload = CreateDeliveryRequest(
        branch_template='fix/issue-{issue_number}-{run_id}',
        commit_message_template='fix: {goal_summary} (#{issue_number})',
    )
    assert payload.branch_template == 'fix/issue-{issue_number}-{run_id}'
    assert payload.commit_message_template == 'fix: {goal_summary} (#{issue_number})'
    for changes in (
        {'branch': 'main'}, {'branch_template': 'fix/{unknown}'},
        {'commit_message_template': '{run_id:upper}'},
        {'branch_template': '{{issue_number}}'}, {'branch_template': 1},
    ):
        with pytest.raises(ValidationError):
            CreateDeliveryRequest(**changes)


async def test_delivery_rejects_noncompleted_empty_and_missing_artifacts(database):
    tasks, runs, deliveries = TaskRepository(database), RunRepository(database), DeliveryRepository(database)
    task = await tasks.create(make_source())
    attempt = await tasks.start_generation(task.id, task.revision, 'generate')
    goal = make_goal(summary='Repair', scope=['value'], acceptance_criteria=['fixed'], plan=['edit'])
    task = await tasks.complete_generation(task.id, attempt.generation_id, goal, 'test')
    task = await tasks.approve(task.id, task.revision, 1)
    queued = await runs.create(task.id, CreateRunRequest(expected_revision=task.revision, goal_version=1))
    with pytest.raises(TaskError) as active:
        await deliveries.claim(task.id, queued.id)
    assert active.value.status_code == 409
    claimed = await runs.claim()
    assert claimed is not None
    await runs.finish(queued.id, claimed.worker_token, status='completed', patch='')
    with pytest.raises(TaskError) as empty:
        await deliveries.claim(task.id, queued.id)
    assert empty.value.status_code == 409
    with pytest.raises(TaskError) as missing:
        await deliveries.claim(task.id, uuid4())
    assert missing.value.status_code == 404


async def test_delivery_is_single_flight_and_completed_result_is_idempotent(database):
    task, run = await completed_run(database)
    repository = DeliveryRepository(database)
    claim = await repository.claim(task.id, run.id)
    assert isinstance(claim, DeliveryClaim)
    assert claim.source.baseline_commit == 'a' * 40
    assert claim.branch == f'repopilot/issue-1/run-{run.id}'
    assert claim.commit_message == 'fix: 解决问题 (#1)'
    assert claim.goal_summary == '解决问题'
    concurrent = await repository.claim(task.id, run.id)
    assert isinstance(concurrent, RunDelivery)
    assert concurrent.status == 'delivering' and concurrent.branch == claim.branch
    assert concurrent.commit_sha is None and concurrent.error is None
    delivered = await repository.complete(
        claim, commit_sha='b' * 40,
        branch_url=f'https://github.com/example/repo/tree/{claim.branch}',
        compare_url=f'https://github.com/example/repo/compare/main...{claim.branch}',
    )
    duplicate = await repository.claim(task.id, run.id)
    assert isinstance(duplicate, RunDelivery) and duplicate == delivered
    assert (await RunRepository(database).detail(task.id, run.id)).delivery == delivered


async def test_delivery_claim_locks_task_before_run(database):
    task, run = await completed_run(database)
    locks = []

    def capture_lock(_connection, _cursor, statement, _parameters, _context, _many):
        if 'FOR UPDATE' not in statement:
            return
        if 'FROM tasks' in statement:
            locks.append('task')
        elif 'FROM runs' in statement:
            locks.append('run')

    event.listen(database.engine.sync_engine, 'before_cursor_execute', capture_lock)
    try:
        claim = await DeliveryRepository(database).claim(task.id, run.id)
    finally:
        event.remove(database.engine.sync_engine, 'before_cursor_execute', capture_lock)

    assert isinstance(claim, DeliveryClaim)
    assert locks == ['task', 'run']


async def test_expired_delivery_recovery_is_idempotent_and_fences_the_interrupted_attempt(database):
    repository = DeliveryRepository(database)
    expired_task, expired_run = await completed_run(database)
    expired_claim = await repository.claim(expired_task.id, expired_run.id)
    assert isinstance(expired_claim, DeliveryClaim)
    active_task, active_run = await completed_run(database)
    active_claim = await repository.claim(active_task.id, active_run.id)
    assert isinstance(active_claim, DeliveryClaim)
    completed_task, completed_run_row = await completed_run(database)
    completed_claim = await repository.claim(completed_task.id, completed_run_row.id)
    assert isinstance(completed_claim, DeliveryClaim)
    completed = await repository.complete(
        completed_claim, commit_sha='b' * 40,
        branch_url=f'https://github.com/example/repo/tree/{completed_claim.branch}',
        compare_url=f'https://github.com/example/repo/compare/main...{completed_claim.branch}',
    )
    active_before = (await RunRepository(database).detail(active_task.id, active_run.id)).delivery
    async with database.session() as session, session.begin():
        row = await session.get(RunDeliveryRow, expired_run.id)
        assert row is not None
        row.lease_expires_at = datetime.now(UTC) - timedelta(minutes=1)

    await asyncio.gather(
        repository.recover_expired(), DeliveryRepository(database).recover_expired(),
    )
    await repository.recover_expired()

    runs = RunRepository(database)
    recovered = (await runs.detail(expired_task.id, expired_run.id)).delivery
    assert recovered is not None and recovered.status == 'failed'
    assert recovered.error == '交付因服务中断，结果可能未知；请人工重试以核对同一分支'
    assert (await runs.detail(active_task.id, active_run.id)).delivery == active_before
    assert (await runs.detail(completed_task.id, completed_run_row.id)).delivery == completed

    with pytest.raises(TaskError) as stale:
        await repository.complete(
            expired_claim, commit_sha='c' * 40,
            branch_url=f'https://github.com/example/repo/tree/{expired_claim.branch}',
            compare_url=f'https://github.com/example/repo/compare/main...{expired_claim.branch}',
        )
    assert stale.value.status_code == 409
    await repository.fail(expired_claim, 'stale worker failure')
    assert (await runs.detail(expired_task.id, expired_run.id)).delivery == recovered

    retry = await repository.claim(expired_task.id, expired_run.id)
    assert isinstance(retry, DeliveryClaim)
    assert retry.token != expired_claim.token and retry.branch == expired_claim.branch


async def test_failed_delivery_can_be_explicitly_retried_on_same_branch(database):
    task, run = await completed_run(database)
    repository = DeliveryRepository(database)
    first = await repository.claim(task.id, run.id)
    assert isinstance(first, DeliveryClaim)
    await repository.fail(first, 'unknown remote result')
    second = await repository.claim(task.id, run.id)
    assert isinstance(second, DeliveryClaim)
    assert second.token != first.token and second.branch == first.branch


async def test_custom_templates_are_fixed_across_polling_and_retries(database):
    task, run = await completed_run(database)
    repository = DeliveryRepository(database)
    payload = CreateDeliveryRequest(
        branch_template='fixes/issue-{issue_number}/{run_id}',
        commit_message_template='fix: {goal_summary} [issue #{issue_number}]',
    )
    first = await repository.claim(task.id, run.id, payload)
    assert isinstance(first, DeliveryClaim)
    assert first.branch == f'fixes/issue-1/{run.id}'
    assert first.commit_message == 'fix: 解决问题 [issue #1]'

    polling = await repository.claim(task.id, run.id)
    assert isinstance(polling, RunDelivery) and polling.status == 'delivering'
    assert polling.branch == first.branch and polling.commit_message == first.commit_message
    same = await repository.claim(task.id, run.id, payload)
    assert same == polling
    for changes in (
        {'branch_template': 'different/{run_id}'},
        {'commit_message_template': 'different {goal_summary}'},
    ):
        with pytest.raises(TaskError) as changed:
            await repository.claim(task.id, run.id, payload.model_copy(update=changes))
        assert changed.value.status_code == 409

    await repository.fail(first, 'safe failure')
    failed = await RunRepository(database).detail(task.id, run.id)
    assert failed.delivery is not None and failed.delivery.status == 'failed'
    assert failed.delivery.error == 'safe failure'
    retry = await repository.claim(task.id, run.id)
    assert isinstance(retry, DeliveryClaim)
    assert retry.branch == first.branch and retry.commit_message == first.commit_message


@pytest.mark.parametrize('branch', [
    '', '@', 'HEAD', '-bad', '/bad', 'bad/', 'bad//name', 'bad..name',
    '.bad/name', 'bad/.name', 'bad.lock', 'bad name', 'bad:name', 'bad\\name',
    'bad\x00name', 'x' * 201,
])
def test_delivery_rejects_unsafe_rendered_branch_names(branch):
    with pytest.raises(TaskError) as invalid:
        render_delivery_templates(uuid4(), 1, 'Goal', branch, 'safe commit')
    assert invalid.value.status_code == 422


@pytest.mark.parametrize('message', ['', '   ', 'bad\x00message', 'bad\nmessage', 'x' * 1001])
def test_delivery_bounds_rendered_commit_messages(message):
    with pytest.raises(TaskError) as invalid:
        render_delivery_templates(uuid4(), 1, 'Goal', 'safe/{run_id}', message)
    assert invalid.value.status_code == 422


async def test_delivery_persists_missing_encryption_key_without_cancellation():
    claimed = SimpleNamespace()
    repository = SimpleNamespace(fail=AsyncMock())
    settings = SimpleNamespace(load=AsyncMock(side_effect=GitHubEncryptionUnavailableError()))
    service = DeliveryService(repository, settings)

    await service._execute(claimed)

    detail = repository.fail.await_args.args[1]
    assert '主密钥' in detail
    repository.fail.assert_awaited_once_with(claimed, detail)


@pytest.mark.parametrize('permissions', [None, {}, {'push': False}, {'push': 'true'}])
async def test_delivery_requires_explicit_repository_push_permission(database, permissions):
    task, run = await completed_run(database)
    repository = DeliveryRepository(database)
    claim = await repository.claim(task.id, run.id)
    assert isinstance(claim, DeliveryClaim)
    paths = []

    async def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        assert request.url.path == '/repos/example/repo'
        body = {'default_branch': 'main'}
        if permissions is not None:
            body['permissions'] = permissions
        return httpx.Response(200, json=body)

    service = DeliveryService(repository, object(), transport=httpx.MockTransport(handler))
    with pytest.raises(TaskError) as denied:
        await service._deliver(claim, GitHubGitCredentials(api_token='token', private_key=''))
    assert denied.value.status_code == 422
    assert paths == ['/repos/example/repo']

def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ['git', *args], cwd=cwd, check=True, capture_output=True, text=True,
        env={**os.environ, 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': os.devnull},
    ).stdout.strip()


def local_repository(tmp_path: Path) -> tuple[Path, Path, str]:
    source = tmp_path / 'source'
    remote = tmp_path / 'remote.git'
    source.mkdir()
    git(source, 'init', '--initial-branch=main')
    git(source, 'config', 'user.name', 'Fixture')
    git(source, 'config', 'user.email', 'fixture@example.invalid')
    (source / 'value.txt').write_text('old\n')
    git(source, 'add', 'value.txt')
    git(source, 'commit', '-m', 'baseline')
    baseline = git(source, 'rev-parse', 'HEAD')
    git(tmp_path, 'init', '--bare', str(remote))
    git(source, 'remote', 'add', 'origin', str(remote))
    git(source, 'push', 'origin', 'main')
    return source, remote, baseline


def local_boundaries(monkeypatch, remote: Path) -> None:
    async def clone(repository_url, commit, destination, credentials, **kwargs):
        def clone_sync() -> None:
            subprocess.run(
                ['git', 'clone', '--no-checkout', str(remote), str(destination)],
                check=True, capture_output=True,
            )
            git(destination, 'checkout', '--detach', commit)
            git(destination, 'config', 'user.name', 'RepoPilot')
            git(destination, 'config', 'user.email', 'repopilot@users.noreply.github.com')

        await asyncio.to_thread(clone_sync)

    @asynccontextmanager
    async def auth(repository_url, credentials, **kwargs):
        yield SimpleNamespace(repository_url=str(remote), environment={
            'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'HOME': str(remote.parent),
            'LC_ALL': 'C', 'GIT_CONFIG_NOSYSTEM': '1',
            'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_TERMINAL_PROMPT': '0',
            'GIT_CONFIG_COUNT': '1', 'GIT_CONFIG_KEY_0': 'core.hooksPath',
            'GIT_CONFIG_VALUE_0': os.devnull,
        })

    monkeypatch.setattr(delivery_module, 'clone_fixed_commit', clone)
    monkeypatch.setattr(delivery_module, 'github_git_auth', auth)


async def local_claim(database, baseline: str, patch: str = PATCH):
    task, run = await completed_run(database, patch, baseline=baseline)
    claim = await DeliveryRepository(database).claim(task.id, run.id)
    assert isinstance(claim, DeliveryClaim)
    return claim


async def test_real_local_git_delivery_to_writable_organization_is_fixed_and_idempotent(database, tmp_path, monkeypatch):
    _, remote, baseline = local_repository(tmp_path)
    local_boundaries(monkeypatch, remote)
    claim = await local_claim(database, baseline)
    claim = replace(
        claim,
        source=claim.source.model_copy(update={
            'repository_url': 'https://github.com/example-organization/repo',
        }),
    )

    async def metadata(request: httpx.Request) -> httpx.Response:
        assert request.url.path == '/repos/example-organization/repo'
        return httpx.Response(200, json={'default_branch': 'main', 'permissions': {'push': True}})

    service = DeliveryService(DeliveryRepository(database), object(), transport=httpx.MockTransport(metadata))
    credentials = GitHubGitCredentials(api_token='token', private_key='')
    # First delivery pushes but is deliberately not persisted; retry must reconcile it.
    first = await service._deliver(claim, credentials)
    second = await service._deliver(claim, credentials)
    assert first == second
    assert git(tmp_path, '--git-dir', str(remote), 'rev-parse', 'refs/heads/main') == baseline
    branch_sha = git(tmp_path, '--git-dir', str(remote), 'rev-parse', f'refs/heads/{claim.branch}')
    assert branch_sha == first['commit_sha']
    assert git(tmp_path, '--git-dir', str(remote), 'rev-parse', f'{branch_sha}^') == baseline
    assert git(tmp_path, '--git-dir', str(remote), 'show', '-s', '--format=%B', branch_sha) == 'fix: 解决问题 (#1)'
    assert git(tmp_path, '--git-dir', str(remote), 'show', f'{branch_sha}:value.txt') == 'new'


async def test_real_local_git_delivery_rejects_existing_different_branch(database, tmp_path, monkeypatch):
    _, remote, baseline = local_repository(tmp_path)
    local_boundaries(monkeypatch, remote)
    claim = await local_claim(database, baseline)
    git(tmp_path, '--git-dir', str(remote), 'branch', claim.branch, baseline)

    async def metadata(request: httpx.Request) -> httpx.Response:
        assert request.url.path == '/repos/example/repo'
        return httpx.Response(200, json={'default_branch': 'main', 'permissions': {'push': True}})

    service = DeliveryService(DeliveryRepository(database), object(), transport=httpx.MockTransport(metadata))
    with pytest.raises(TaskError) as collision:
        await service._deliver(claim, GitHubGitCredentials(api_token='token', private_key=''))
    assert collision.value.status_code == 409
    assert git(tmp_path, '--git-dir', str(remote), 'rev-parse', f'refs/heads/{claim.branch}') == baseline


async def test_real_local_git_delivery_rejects_git_metadata_patch_without_hook_execution(database, tmp_path, monkeypatch):
    _, remote, baseline = local_repository(tmp_path)
    local_boundaries(monkeypatch, remote)
    marker = tmp_path / 'executed'
    malicious = (
        'diff --git a/.git/hooks/post-commit b/.git/hooks/post-commit\n'
        'new file mode 100755\n--- /dev/null\n+++ b/.git/hooks/post-commit\n'
        '@@ -0,0 +1,2 @@\n+#!/bin/sh\n+touch ' + str(marker) + '\n'
    )
    claim = await local_claim(database, baseline, malicious)

    async def metadata(request: httpx.Request) -> httpx.Response:
        assert request.url.path == '/repos/example/repo'
        return httpx.Response(200, json={'default_branch': 'main', 'permissions': {'push': True}})

    service = DeliveryService(DeliveryRepository(database), object(), transport=httpx.MockTransport(metadata))
    with pytest.raises(TaskError):
        await service._deliver(claim, GitHubGitCredentials(api_token='token', private_key=''))
    assert not marker.exists()
    assert git(tmp_path, '--git-dir', str(remote), 'rev-parse', 'refs/heads/main') == baseline
