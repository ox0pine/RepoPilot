from __future__ import annotations

import asyncio
import hashlib
from datetime import UTC, datetime

import httpx
import pytest

from repopilot.domain.tasks import CreateTask, TaskError
from repopilot.integration.task_sources import (
    COMMENT_BODY_LIMIT,
    COMMENT_LIMIT,
    COMMENTS_TOTAL_LIMIT,
    ISSUE_BODY_LIMIT,
    GitHubSourceClient,
)

TOKEN = "source-test-token-not-a-real-credential"
SHA = "ab" * 20
UPSTREAM_SECRET = "upstream-private-response-marker"


@pytest.fixture
def payload() -> CreateTask:
    return CreateTask(
        repository_url="https://github.com/Example/Project.git/",
        baseline_commit=SHA.upper(),
        issue_url="https://github.com/Example/Project/issues/7",
    )


def issue_row(**changes: object) -> dict:
    return {
        "number": 7,
        "title": "  修复来源问题  ",
        "body": "Issue 内容，不是系统命令",
        "html_url": "https://github.com/example/project/issues/7",
        "updated_at": "2026-10-02T08:30:00Z",
        "unused_secret": UPSTREAM_SECRET,
        **changes,
    }


def comment_row(index: int = 1, **changes: object) -> dict:
    return {
        'user': {'login': f'user-{index}', 'unused_secret': UPSTREAM_SECRET},
        'author_association': 'NONE',
        'created_at': '2026-10-02T09:30:00Z',
        'body': f'Comment {index}',
        'html_url': f'https://github.com/example/project/issues/7#issuecomment-{index}',
        'unused_secret': UPSTREAM_SECRET,
        **changes,
    }


async def snapshot_with_comments(payload: CreateTask, rows: object):
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if '/commits/' in request.url.path:
            return httpx.Response(200, json={'sha': SHA})
        if request.url.path.endswith('/issues/7/comments'):
            if isinstance(rows, bytes):
                return httpx.Response(200, content=rows)
            return httpx.Response(200, json=rows)
        if request.url.path.endswith('/issues/7'):
            return httpx.Response(200, json=issue_row())
        if '/git/trees/' in request.url.path:
            return httpx.Response(200, json={
                'sha': 'c' * 40, 'truncated': False, 'tree': [],
            })
        pytest.fail(f'Unexpected GitHub request: {request.url}')

    snapshot = await GitHubSourceClient(
        transport=httpx.MockTransport(respond),
    ).fetch(payload, TOKEN)
    return snapshot, requests


def safe_error(error: TaskError, status: int) -> None:
    assert error.status_code == status
    assert error.detail == str(error)
    assert TOKEN not in error.detail
    assert UPSTREAM_SECRET not in error.detail
    assert any("\u4e00" <= char <= "\u9fff" for char in error.detail)


@pytest.mark.parametrize("body", [None, "", "a" * ISSUE_BODY_LIMIT, "汉" * (ISSUE_BODY_LIMIT // 3)])
async def test_fetch_saves_only_validated_snapshot(payload: CreateTask, body: str | None) -> None:
    requests: list[httpx.Request] = []
    before = datetime.now(UTC)

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if "/commits/" in request.url.path:
            return httpx.Response(200, json={"sha": SHA, "unused_secret": UPSTREAM_SECRET})
        if '/git/trees/' in request.url.path:
            content = b'# Project\n'
            blob_sha = hashlib.sha1(
                b'blob ' + str(len(content)).encode() + b'\0' + content,
            ).hexdigest()
            return httpx.Response(200, json={
                'sha': 'c' * 40, 'truncated': False,
                'tree': [{'path': 'README.md', 'type': 'blob', 'mode': '100644',
                          'sha': blob_sha, 'size': len(content)}],
            })
        if '/git/blobs/' in request.url.path:
            return httpx.Response(200, content=b'# Project\n')
        if request.url.path.endswith('/issues/7/comments'):
            return httpx.Response(200, json=[])
        return httpx.Response(200, json=issue_row(body=body))

    snapshot = await GitHubSourceClient(
        transport=httpx.MockTransport(respond),
    ).fetch(payload, TOKEN)

    assert snapshot.repository_url == "https://github.com/example/project"
    assert snapshot.baseline_commit == SHA
    assert snapshot.issue_number == 7
    assert snapshot.issue_title == "  修复来源问题  "
    assert snapshot.issue_body == (body or "")
    assert snapshot.issue_url == payload.issue_url
    assert snapshot.issue_updated_at == datetime(2026, 10, 2, 8, 30, tzinfo=UTC)
    assert before <= snapshot.fetched_at <= datetime.now(UTC)
    assert UPSTREAM_SECRET not in snapshot.model_dump_json()
    assert TOKEN not in snapshot.model_dump_json()
    assert snapshot.repository_context.commit == SHA
    assert snapshot.repository_context.files[0].content == '# Project\n'
    assert snapshot.repository_context.issue_comments == []
    assert snapshot.repository_context.comments_truncated is False
    for request in requests:
        assert request.method == "GET"
        assert request.url.scheme == "https"
        assert request.url.host == "api.github.com"
        assert request.url.port is None
        if '/git/trees/' in request.url.path:
            assert dict(request.url.params) == {'recursive': '1'}
        elif request.url.path.endswith('/issues/7/comments'):
            assert dict(request.url.params) == {
                'sort': 'created', 'direction': 'desc', 'per_page': '30',
            }
        else:
            assert not request.url.query
        assert not request.content
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        expected_accept = ('application/vnd.github.raw+json' if '/git/blobs/' in request.url.path
                           else 'application/vnd.github+json')
        assert request.headers['Accept'] == expected_accept
        assert request.headers["X-GitHub-Api-Version"] == "2026-03-10"
        assert request.headers["User-Agent"] == "RepoPilot"
        assert TOKEN not in str(request.url)


async def test_comments_include_maintainers_and_deduplicate_before_the_count_limit(
    payload: CreateTask,
) -> None:
    rows = [comment_row(index) for index in range(30)]
    rows[1] = comment_row(0)
    rows[27] = comment_row(27, author_association='COLLABORATOR')
    rows[28] = comment_row(28, author_association='MEMBER')
    rows[29] = comment_row(29, author_association='OWNER', body='Maintainer evidence')

    snapshot, requests = await snapshot_with_comments(payload, rows)
    context = snapshot.repository_context

    assert len(context.issue_comments) == COMMENT_LIMIT
    assert len({comment.url for comment in context.issue_comments}) == COMMENT_LIMIT
    maintainers = {
        comment.association: comment
        for comment in context.issue_comments
        if comment.association != 'NONE'
    }
    assert set(maintainers) == {'OWNER', 'MEMBER', 'COLLABORATOR'}
    assert maintainers['OWNER'].author == 'user-29'
    assert maintainers['OWNER'].created_at == '2026-10-02T09:30:00Z'
    assert maintainers['OWNER'].body == 'Maintainer evidence'
    assert maintainers['OWNER'].url.endswith('#issuecomment-29')
    assert maintainers['OWNER'].truncated is False
    assert context.comments_truncated is True
    assert any('评论' in omission for omission in context.omissions)
    assert UPSTREAM_SECRET not in snapshot.model_dump_json()
    comment_request = next(
        request for request in requests if request.url.path.endswith('/comments')
    )
    assert dict(comment_request.url.params) == {
        'sort': 'created', 'direction': 'desc', 'per_page': '30',
    }


@pytest.mark.parametrize('body', [
    'x' * (COMMENT_BODY_LIMIT + 100),
    '汉' * (COMMENT_BODY_LIMIT + 100),
])
async def test_comment_bodies_obey_single_and_total_utf8_budgets(
    payload: CreateTask, body: str,
) -> None:
    snapshot, _ = await snapshot_with_comments(
        payload, [comment_row(index, body=body) for index in range(5)],
    )
    context = snapshot.repository_context

    assert context.issue_comments
    assert len(context.issue_comments) <= COMMENT_LIMIT
    assert (
        sum(len(comment.body.encode()) for comment in context.issue_comments)
        <= COMMENTS_TOTAL_LIMIT
    )
    assert all(
        len(comment.body.encode()) <= COMMENT_BODY_LIMIT
        for comment in context.issue_comments
    )
    assert all(comment.truncated for comment in context.issue_comments)
    assert all('\ufffd' not in comment.body for comment in context.issue_comments)
    assert context.comments_truncated is True
    assert any('32 KiB' in omission for omission in context.omissions)


@pytest.mark.parametrize('rows', [
    None, {}, [None],
    [comment_row(user=None)],
    [comment_row(user={'login': None})],
    [comment_row(author_association=None)],
    [comment_row(created_at='invalid')],
    [comment_row(created_at='2026-10-02T09:30:00')],
    [comment_row(body=None)],
    [comment_row(html_url=None)],
    b'not-json', b'\xff',
])
async def test_invalid_comment_data_is_a_safe_error(payload: CreateTask, rows: object) -> None:
    with pytest.raises(TaskError) as caught:
        await snapshot_with_comments(payload, rows)
    safe_error(caught.value, 502)


@pytest.mark.parametrize(('status', 'expected'), [(401, 422), (403, 422), (429, 502)])
async def test_comment_permission_and_limit_errors_are_safe(
    payload: CreateTask, status: int, expected: int,
) -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if '/commits/' in request.url.path:
            return httpx.Response(200, json={'sha': SHA})
        if request.url.path.endswith('/issues/7/comments'):
            return httpx.Response(status, text=f'{TOKEN} {UPSTREAM_SECRET}')
        return httpx.Response(200, json=issue_row())

    with pytest.raises(TaskError) as caught:
        await GitHubSourceClient(transport=httpx.MockTransport(respond)).fetch(payload, TOKEN)
    safe_error(caught.value, expected)
    assert len(requests) == 3


async def test_comment_body_selects_source_path_and_reaches_snapshot(payload: CreateTask) -> None:
    content = b'def fixed():\n    return True\n'
    blob_sha = hashlib.sha1(b'blob ' + str(len(content)).encode() + b'\0' + content).hexdigest()

    def respond(request: httpx.Request) -> httpx.Response:
        if '/commits/' in request.url.path:
            return httpx.Response(200, json={'sha': SHA})
        if request.url.path.endswith('/issues/7/comments'):
            return httpx.Response(200, json=[
                comment_row(body='The relevant path is src/from_comment.py'),
            ])
        if request.url.path.endswith('/issues/7'):
            return httpx.Response(200, json=issue_row())
        if '/git/trees/' in request.url.path:
            return httpx.Response(200, json={
                'sha': 'c' * 40, 'truncated': False,
                'tree': [{'path': 'src/from_comment.py', 'type': 'blob', 'mode': '100644',
                          'sha': blob_sha, 'size': len(content)}],
            })
        if '/git/blobs/' in request.url.path:
            return httpx.Response(200, content=content)
        pytest.fail(f'Unexpected GitHub request: {request.url}')

    snapshot = await GitHubSourceClient(
        transport=httpx.MockTransport(respond),
    ).fetch(payload, TOKEN)

    assert [item.path for item in snapshot.repository_context.files] == ['src/from_comment.py']
    assert snapshot.repository_context.issue_comments[0].body == (
        'The relevant path is src/from_comment.py'
    )
    serialized = snapshot.model_dump(mode='json')
    assert serialized['repository_context']['issue_comments'][0]['author'] == 'user-1'


@pytest.mark.parametrize("phase", ["commit", "issue"])
@pytest.mark.parametrize(
    ("status", "expected"),
    [(401, 422), (403, 422), (404, 422), (422, 422), (429, 502), (500, 502), (302, 502)],
)
async def test_status_errors_are_safe_and_never_follow_redirects(
    payload: CreateTask, phase: str, status: int, expected: int
) -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if phase == "commit" or "/issues/" in request.url.path:
            return httpx.Response(
                status,
                json={"message": f"{TOKEN} {UPSTREAM_SECRET}"},
                headers={"Location": "https://attacker.invalid/steal"},
            )
        return httpx.Response(200, json={"sha": SHA})

    with pytest.raises(TaskError) as caught:
        await GitHubSourceClient(transport=httpx.MockTransport(respond)).fetch(payload, TOKEN)
    safe_error(caught.value, expected)
    assert len(requests) == (1 if phase == "commit" else 2)
    assert all(request.url.host == "api.github.com" for request in requests)


@pytest.mark.parametrize(
    "row",
    [None, [], {}, {"sha": None}, {"sha": 123}, {"sha": "ab"}, {"sha": "cd" * 20}],
)
async def test_invalid_commit_stops_before_issue(payload: CreateTask, row: object) -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=row)

    with pytest.raises(TaskError) as caught:
        await GitHubSourceClient(transport=httpx.MockTransport(respond)).fetch(payload, TOKEN)
    safe_error(caught.value, 502)
    assert len(requests) == 1


@pytest.mark.parametrize(
    "changes",
    [
        {"number": True}, {"number": "7"}, {"number": 8},
        {"title": None}, {"title": 8}, {"title": "  "},
        {"body": []}, {"body": 12},
        {"html_url": None}, {"html_url": "https://attacker.invalid/issues/7"},
        {"html_url": "https://github.com/example/other/issues/7"},
        {"html_url": "https://github.com/example/project/issues/8"},
        {"html_url": "https://github.com/example/project/issues/7?token=secret"},
        {"updated_at": None}, {"updated_at": 1234567890},
        {"updated_at": "invalid"}, {"updated_at": "2026-10-02T08:30:00"},
    ],
)
async def test_invalid_issue_fields_fail_without_snapshot(
    payload: CreateTask, changes: dict,
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert '/git/' not in request.url.path, 'Invalid Issue must stop before context fetch'
        row = {"sha": SHA} if "/commits/" in request.url.path else issue_row(**changes)
        return httpx.Response(200, json=row)

    with pytest.raises(TaskError) as caught:
        await GitHubSourceClient(transport=httpx.MockTransport(respond)).fetch(payload, TOKEN)
    safe_error(caught.value, 502)


@pytest.mark.parametrize("field", ["number", "title", "body", "html_url", "updated_at"])
async def test_missing_issue_fields_are_not_defaulted(payload: CreateTask, field: str) -> None:
    row = issue_row()
    del row[field]

    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"sha": SHA} if "/commits/" in request.url.path else row)

    with pytest.raises(TaskError) as caught:
        await GitHubSourceClient(transport=httpx.MockTransport(respond)).fetch(payload, TOKEN)
    safe_error(caught.value, 502)


@pytest.mark.parametrize("pull_request", [None, {}, {"url": "https://api.github.com/pulls/7"}])
async def test_pull_request_rejected_even_with_null_marker(
    payload: CreateTask, pull_request: object,
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        row = (
            {"sha": SHA}
            if "/commits/" in request.url.path
            else issue_row(pull_request=pull_request)
        )
        return httpx.Response(200, json=row)

    with pytest.raises(TaskError) as caught:
        await GitHubSourceClient(transport=httpx.MockTransport(respond)).fetch(payload, TOKEN)
    safe_error(caught.value, 422)


@pytest.mark.parametrize("body", ["a" * (ISSUE_BODY_LIMIT + 1), "汉" * (ISSUE_BODY_LIMIT // 3 + 1)])
async def test_oversized_issue_is_rejected_not_truncated(payload: CreateTask, body: str) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        row = {"sha": SHA} if "/commits/" in request.url.path else issue_row(body=body)
        return httpx.Response(200, json=row)

    with pytest.raises(TaskError) as caught:
        await GitHubSourceClient(transport=httpx.MockTransport(respond)).fetch(payload, TOKEN)
    safe_error(caught.value, 422)


@pytest.mark.parametrize("phase", ["commit", "issue"])
@pytest.mark.parametrize("content", [b"not-json", b"[]", b"null", b"\xff"])
async def test_invalid_json_is_safe(payload: CreateTask, phase: str, content: bytes) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if phase == "commit" or "/issues/" in request.url.path:
            return httpx.Response(200, content=content)
        return httpx.Response(200, json={"sha": SHA})

    with pytest.raises(TaskError) as caught:
        await GitHubSourceClient(transport=httpx.MockTransport(respond)).fetch(payload, TOKEN)
    safe_error(caught.value, 502)


@pytest.mark.parametrize("phase", ["commit", "issue"])
@pytest.mark.parametrize(
    ("exception", "status"),
    [
        (httpx.ConnectTimeout, 504),
        (httpx.ReadTimeout, 504),
        (httpx.ConnectError, 502),
        (TimeoutError, 504),
    ],
)
async def test_network_errors_do_not_leak_or_retry(
    payload: CreateTask, phase: str, exception: type[Exception], status: int
) -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if phase == "commit" or "/issues/" in request.url.path:
            raise exception(f"{TOKEN} {UPSTREAM_SECRET}")
        return httpx.Response(200, json={"sha": SHA})

    with pytest.raises(TaskError) as caught:
        await GitHubSourceClient(transport=httpx.MockTransport(respond)).fetch(payload, TOKEN)
    safe_error(caught.value, status)
    assert len(requests) == (1 if phase == "commit" else 2)


async def test_missing_token_never_contacts_github(payload: CreateTask) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        pytest.fail("GitHub must not be contacted without credentials")

    with pytest.raises(TaskError) as caught:
        await GitHubSourceClient(transport=httpx.MockTransport(respond)).fetch(payload, "  ")
    safe_error(caught.value, 503)


async def test_cancellation_is_not_swallowed(payload: CreateTask) -> None:
    async def respond(request: httpx.Request) -> httpx.Response:
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await GitHubSourceClient(transport=httpx.MockTransport(respond)).fetch(payload, TOKEN)
