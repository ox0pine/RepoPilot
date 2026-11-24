from __future__ import annotations

import httpx
import pytest

from repopilot.domain.tasks import TaskError
from repopilot.integration.task_sources import GitHubSourceClient

TOKEN = 'resolution-test-token'
SHA = 'ab' * 20
REPOSITORY = 'https://github.com/Example/Project.git/'


def safe_error(error: TaskError, status: int) -> None:
    assert error.status_code == status
    assert error.detail == str(error)
    assert TOKEN not in error.detail
    assert any('\u4e00' <= char <= '\u9fff' for char in error.detail)


async def test_blank_ref_resolves_normalized_repository_default_branch() -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == '/repos/example/project':
            return httpx.Response(200, json={'default_branch': 'main'})
        if request.url.path == '/repos/example/project/commits/main':
            return httpx.Response(200, json={'sha': SHA.upper()})
        pytest.fail(f'Unexpected GitHub request: {request.url}')

    resolved = await GitHubSourceClient(transport=httpx.MockTransport(respond)).resolve_commit(
        REPOSITORY, '  ', TOKEN,
    )

    assert resolved.repository_url == 'https://github.com/example/project'
    assert resolved.ref == 'main'
    assert resolved.commit_sha == SHA
    assert [request.url.path for request in requests] == [
        '/repos/example/project', '/repos/example/project/commits/main',
    ]
    assert all(request.url.host == 'api.github.com' for request in requests)
    assert all(request.headers['Authorization'] == f'Bearer {TOKEN}' for request in requests)


@pytest.mark.parametrize(('ref', 'quoted'), [
    ('main', 'main'),
    ('feature/one', 'feature%2Fone'),
    (SHA.upper(), SHA.upper()),
])
async def test_explicit_ref_skips_metadata_and_quotes_path(ref: str, quoted: str) -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={'sha': SHA})

    resolved = await GitHubSourceClient(transport=httpx.MockTransport(respond)).resolve_commit(
        REPOSITORY, ref, TOKEN,
    )

    assert resolved.ref == ref
    assert resolved.commit_sha == SHA
    assert len(requests) == 1
    assert requests[0].url.raw_path.decode().endswith(f'/commits/{quoted}')
    assert not requests[0].url.query


@pytest.mark.parametrize('metadata', [
    None, [], {}, {'default_branch': None}, {'default_branch': '  '},
])
async def test_invalid_default_branch_is_safe(metadata: object) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=metadata)

    with pytest.raises(TaskError) as caught:
        await GitHubSourceClient(transport=httpx.MockTransport(respond)).resolve_commit(
            REPOSITORY, '', TOKEN,
        )
    safe_error(caught.value, 502)


@pytest.mark.parametrize('commit', [
    None, [], {}, {'sha': None}, {'sha': 123}, {'sha': 'ab'}, {'sha': 'g' * 40},
])
async def test_invalid_resolved_sha_is_safe(commit: object) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=commit)

    with pytest.raises(TaskError) as caught:
        await GitHubSourceClient(transport=httpx.MockTransport(respond)).resolve_commit(
            REPOSITORY, 'main', TOKEN,
        )
    safe_error(caught.value, 502)


async def test_resolution_without_token_never_contacts_github() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        pytest.fail('GitHub must not be contacted without credentials')

    with pytest.raises(TaskError) as caught:
        await GitHubSourceClient(transport=httpx.MockTransport(respond)).resolve_commit(
            REPOSITORY, '', '  ',
        )
    safe_error(caught.value, 503)


@pytest.mark.parametrize('phase', ['repository', 'commit'])
@pytest.mark.parametrize(('exception', 'status'), [
    (httpx.ConnectError, 502), (httpx.ReadTimeout, 504), (TimeoutError, 504),
])
async def test_resolution_network_errors_are_safe_and_not_retried(
    phase: str, exception: type[Exception], status: int,
) -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if phase == 'repository' or '/commits/' in request.url.path:
            raise exception(TOKEN)
        return httpx.Response(200, json={'default_branch': 'main'})

    with pytest.raises(TaskError) as caught:
        await GitHubSourceClient(transport=httpx.MockTransport(respond)).resolve_commit(
            REPOSITORY, '', TOKEN,
        )
    safe_error(caught.value, status)
    assert len(requests) == (1 if phase == 'repository' else 2)


async def test_resolution_api_returns_normalized_confirmed_sha(api_client) -> None:
    client, _, _ = api_client
    response = await client.post('/api/tasks/resolve-commit', json={
        'repository_url': 'https://github.com/Example/Repo/',
        'ref': '',
    })
    assert response.status_code == 200
    assert response.json() == {
        'repository_url': 'https://github.com/example/repo',
        'ref': 'main',
        'commit_sha': 'a' * 40,
    }
