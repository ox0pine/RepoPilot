from __future__ import annotations

import asyncio

import pytest
from cryptography.fernet import Fernet
from factories import completed_run

from repopilot.integration.delivery import DeliveryService
from repopilot.persistence.database import GitHubSettingsRow
from repopilot.persistence.deliveries import DeliveryClaim, DeliveryRepository
from repopilot.persistence.runs import RunRepository


async def save_token(database, key: bytes) -> None:
    async with database.session() as session, session.begin():
        row = await session.get(GitHubSettingsRow, 1)
        assert row is not None
        row.api_token_ciphertext = Fernet(key).encrypt(b'github-token').decode()


async def wait_for_delivery(client, run_path: str, status: str) -> dict:
    for _ in range(300):
        response = await client.get(run_path + '/progress?after_event_id=0')
        assert response.status_code == 200
        body = response.json()
        assert 'patch' not in body
        if body['delivery'] is not None and body['delivery']['status'] == status:
            return body['delivery']
        await asyncio.sleep(0.01)
    pytest.fail(f'delivery did not reach {status}')


def result_for(claim: DeliveryClaim) -> dict:
    return {
        'commit_sha': 'b' * 40,
        'branch_url': f'https://github.com/example/repo/tree/{claim.branch}',
        'compare_url': f'https://github.com/example/repo/compare/main...{claim.branch}',
    }


async def test_delivery_api_returns_before_blocked_git_and_stays_single_flight(
    app_client, database, monkeypatch,
):
    task, run = await completed_run(database)
    key = Fernet.generate_key()
    await save_token(database, key)
    started, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def blocked_deliver(self, claim, credentials):
        calls.append(claim)
        started.set()
        await release.wait()
        return result_for(claim)

    monkeypatch.setattr(DeliveryService, '_deliver', blocked_deliver)
    run_path = f'/api/tasks/{task.id}/runs/{run.id}'
    payload = {
        'branch_template': 'fixes/issue-{issue_number}/{run_id}',
        'commit_message_template': 'fix: {goal_summary} (#{issue_number})',
    }
    async with app_client(master_key=key) as client:
        response = await asyncio.wait_for(
            client.post(run_path + '/delivery', json=payload), timeout=2,
        )
        assert response.status_code == 202
        accepted = response.json()
        assert accepted['status'] == 'delivering'
        assert accepted['branch'] == f'fixes/issue-1/{run.id}'
        assert accepted['commit_message'] == 'fix: 解决问题 (#1)'
        assert accepted['commit_sha'] is None and accepted['error'] is None
        await asyncio.wait_for(started.wait(), timeout=2)

        duplicate = await client.post(run_path + '/delivery', json={})
        assert duplicate.status_code == 202
        assert duplicate.json() == accepted
        assert len(calls) == 1
        progress = await client.get(run_path + '/progress?after_event_id=0')
        assert progress.json()['delivery'] == accepted
        detail = await client.get(run_path)
        assert detail.json()['delivery'] == accepted
        changed = await client.post(
            run_path + '/delivery', json={'branch_template': 'other/{run_id}'},
        )
        assert changed.status_code == 409
        assert len(calls) == 1

        release.set()
        completed = await wait_for_delivery(client, run_path, 'completed')
        assert completed['branch'] == accepted['branch']
        assert completed['commit_message'] == accepted['commit_message']
        assert completed['commit_sha'] == 'b' * 40
        repeated = await client.post(run_path + '/delivery', json={})
        assert repeated.status_code == 202 and repeated.json() == completed
        assert len(calls) == 1


async def test_failed_delivery_is_sanitized_and_only_manually_retried(
    app_client, database, monkeypatch,
):
    task, run = await completed_run(database)
    key = Fernet.generate_key()
    await save_token(database, key)
    calls = []

    async def fail_then_succeed(self, claim, credentials):
        calls.append(claim)
        if len(calls) == 1:
            raise RuntimeError('raw-upstream-secret')
        return result_for(claim)

    monkeypatch.setattr(DeliveryService, '_deliver', fail_then_succeed)
    run_path = f'/api/tasks/{task.id}/runs/{run.id}'
    async with app_client(master_key=key) as client:
        response = await client.post(run_path + '/delivery', json={})
        assert response.status_code == 202
        accepted = response.json()
        failed = await wait_for_delivery(client, run_path, 'failed')
        assert failed['branch'] == accepted['branch']
        assert failed['commit_message'] == accepted['commit_message']
        assert failed['error'] == '修复分支提交失败，请稍后重试'
        assert 'raw-upstream-secret' not in str(failed)
        for _ in range(3):
            await client.get(run_path + '/progress?after_event_id=0')
        assert len(calls) == 1

        retry = await client.post(run_path + '/delivery', json={})
        assert retry.status_code == 202 and retry.json()['status'] == 'delivering'
        assert retry.json()['branch'] == accepted['branch']
        completed = await wait_for_delivery(client, run_path, 'completed')
        assert completed['error'] is None
        assert len(calls) == 2


async def test_app_shutdown_cancels_drains_and_persists_retryable_failure(
    app_client, database, monkeypatch,
):
    task, run = await completed_run(database)
    key = Fernet.generate_key()
    await save_token(database, key)
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def blocked_deliver(self, claim, credentials):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()
        raise AssertionError('unreachable')

    monkeypatch.setattr(DeliveryService, '_deliver', blocked_deliver)
    run_path = f'/api/tasks/{task.id}/runs/{run.id}'
    async with app_client(master_key=key) as client:
        response = await client.post(run_path + '/delivery', json={})
        assert response.status_code == 202
        accepted = response.json()
        await asyncio.wait_for(started.wait(), timeout=2)

    assert cancelled.is_set()
    detail = await RunRepository(database).detail(task.id, run.id)
    assert detail.delivery is not None and detail.delivery.status == 'failed'
    assert detail.delivery.branch == accepted['branch']
    assert '服务关闭' in (detail.delivery.error or '')
    retry = await DeliveryRepository(database).claim(task.id, run.id)
    assert isinstance(retry, DeliveryClaim)
    assert retry.branch == accepted['branch']
    assert retry.commit_message == accepted['commit_message']
