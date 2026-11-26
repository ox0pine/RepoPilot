from __future__ import annotations

import asyncio
import errno
import hashlib
import io
import json
import os
import shutil
from collections import deque
from pathlib import Path
from typing import ClassVar
from uuid import uuid4

import httpx
import pytest
from conftest import real_docker
from factories import make_source
from test_workspace import PRIVATE_KEY as KEY_MATERIAL
from test_workspace import TOKEN as GITHUB_TOKEN
from test_workspace import command

from repopilot.domain.secrets import patch_contains_secrets
from repopilot.domain.tasks import GoalContent
from repopilot.execution import container_helper
from repopilot.execution import engine as engine_module
from repopilot.execution import workspace as workspace_module
from repopilot.execution.engine import ExecutionEngine
from repopilot.execution.git import GitHubGitCredentials
from repopilot.execution.model import ModelClient, ModelError
from repopilot.execution.tools import ToolDispatcher, validate_batch
from repopilot.execution.workspace import CommandResult, ToolError, Workspace, WorkspaceError
from repopilot.persistence.settings import StoredModelSettings

MODEL_TOKEN = 'execution-provider-secret-not-for-model-input'
MULTILINE_PRIVATE_KEY = (
    'test-private-key-header\n' + KEY_MATERIAL + '\n' + 'test-private-key-footer\n'
)
CHECK = "python -c 'from calc import add; assert add(2, 3) == 5'"
GOAL = GoalContent(
    summary='Repair addition in calc.py', scope=['calc.py'], non_goals=['Dependency changes'],
    acceptance_criteria=['add(2, 3) equals 5'], plan=['Read source', 'Fix subtraction', 'Run check'],
    open_questions=[],
)


def settings():
    return StoredModelSettings(
        base_url='https://provider.invalid/v1', model='execution-fixture', api_key=MODEL_TOKEN,
    )


def call(call_id='call-1', name='shell', arguments=None):
    return {'id': call_id, 'type': 'function', 'function': {
        'name': name, 'arguments': json.dumps(arguments if arguments is not None else {'command': 'touch forbidden'}),
    }}


def reply(*calls, content=None, finish=None, **message_fields):
    delta = {'role': 'assistant', 'content': content, **message_fields}
    if calls:
        delta['tool_calls'] = [{'index': index, **call} for index, call in enumerate(calls)]
    frames = [
        {'choices': [{'index': 0, 'delta': delta,
                      'finish_reason': finish or ('tool_calls' if calls else 'stop')}]},
    ]
    body = b''.join(
        b'data: ' + json.dumps(frame, ensure_ascii=False).encode() + b'\n\n' for frame in frames
    ) + b'data: [DONE]\n\n'
    return httpx.Response(200, headers={'Content-Type': 'text/event-stream'}, content=body)


class Provider:
    """HTTP fixture preserving real adapter parsing, not a replacement model adapter."""
    def __init__(self, responses):
        self.responses = deque(responses)
        self.inputs = []

    def respond(self, request):
        self.inputs.append(json.loads(request.content))
        assert MODEL_TOKEN not in request.content.decode()
        assert GITHUB_TOKEN not in request.content.decode()
        if not self.responses:
            raise AssertionError('Unexpected model retry or extra turn')
        value = self.responses.popleft()
        return value(self.inputs[-1]) if callable(value) else value

    @property
    def transport(self):
        return httpx.MockTransport(self.respond)


class FakeHelperStdin:
    def __init__(self):
        self.requests = []
        self.closed = False

    def write(self, data):
        self.requests.append(data)

    async def drain(self):
        return None

    def close(self):
        self.closed = True


class FakeHelperProcess:
    def __init__(self, responses=(), *, returncode=None):
        self.stdin = FakeHelperStdin()
        self.stdout = asyncio.StreamReader(limit=workspace_module.MAX_HELPER_RESPONSE + 1)
        for response in responses:
            self.stdout.feed_data(response)
        self.stdout.feed_eof()
        self.returncode = returncode
        self.pid = 999999

    async def wait(self):
        self.returncode = 0
        return 0


class WorkspaceFixture:
    """Controllable check outcomes; mutation attempts remain observable on failure paths."""
    instances: ClassVar[list] = []
    check_codes = (1, 0)
    capture_error = None
    setup_code = 0
    patch = 'diff --git a/calc.py b/calc.py\n--- a/calc.py\n+++ b/calc.py\n@@ -1 +1 @@\n-def add(a, b): return a - b\n+def add(a, b): return a + b\n'

    def __init__(self, run_id):
        self.run_id = run_id
        self.prepared = False
        self.image_id = None
        self.cleaned = False
        self.actions = []
        self.checks = deque(self.check_codes)
        self.capture_count = 0
        self.instances.append(self)

    async def prepare(self, source, github_credentials, git_auth_strategy, image):
        self.prepared = True
        self.image_id = 'sha256:fixture-image'
        return self.image_id

    async def setup(self):
        return CommandResult(self.setup_code, 'setup evidence', False)

    async def environment_info(self):
        return {'projects': [], 'setup_command': 'automatic fixture preparation', 'check_command': CHECK}

    async def shell(self, command, timeout=60, *, cwd='.', project=None):
        if command == CHECK:
            code = self.checks.popleft() if self.checks else 1
            return CommandResult(code, 'assertion failed' if code else 'check passed', False)
        self.actions.append(('shell', command))
        return CommandResult(0, 'command executed', False)

    async def tool(self, name, arguments):
        self.actions.append((name, arguments))
        return {'content': 'file evidence', 'sha256': 'a' * 64}

    async def capture(self):
        self.capture_count += 1
        if self.capture_error:
            raise WorkspaceError(self.capture_error)
        return self.patch

    async def cleanup(self):
        self.cleaned = True


@pytest.fixture
def workspace_fixture(monkeypatch):
    class IsolatedWorkspace(WorkspaceFixture):
        instances: ClassVar[list] = []
    monkeypatch.setattr(engine_module, 'Workspace', IsolatedWorkspace)
    return IsolatedWorkspace


class RecordingSink:
    def __init__(self, fail_on=None):
        self.events = []
        self.metadata_calls = []
        self.fail_on = fail_on

    async def event(self, kind, payload):
        if kind == self.fail_on:
            raise OSError('database unavailable')
        self.events.append((kind, payload))

    async def metadata(self, **fields):
        self.metadata_calls.append(fields)


DISCARD_SINK = RecordingSink()


async def run_engine(provider, sink=None, **overrides):
    sink = sink or RecordingSink()
    parameters = {
        'run_id': uuid4(), 'source': make_source(), 'goal': GOAL, 'model': settings(),
        'github_credentials': GitHubGitCredentials(api_token=GITHUB_TOKEN, private_key=''),
        'git_auth_strategy': 'https_token', 'image': 'repopilot-dev:local', 'sink': sink,
    }
    parameters.update(overrides)
    result = await ExecutionEngine(model_transport=provider.transport).run(**parameters)
    return result, sink.events


@pytest.mark.parametrize('response', [
    reply(call(), finish='length'),
    reply(call(), {'id': 'bad', 'type': 'function', 'function': {'name': 'shell', 'arguments': '{broken'}}),
    reply(call(), call()),
    reply(call(), call('second', arguments={'command': 'mutate', 'extra': True})),
    reply(call(), {'id': '', 'type': 'function', 'function': {'name': 'shell', 'arguments': '{"command":"mutate"}'}}),
    httpx.Response(200, content=b'data: {"choices":[{"delta":{"tool_calls":['),
    reply(call(), {'id': 'duplicate-json', 'type': 'function', 'function': {
        'name': 'shell', 'arguments': '{"command":"safe","command":"unsafe"}',
    }}),
], ids=['truncated-batch', 'invalid-arguments-json', 'duplicate-batch-id', 'extra-argument', 'empty-id', 'invalid-response-json', 'duplicate-json-key'])
async def test_incomplete_or_invalid_batch_executes_zero_tools(workspace_fixture, response):
    result, _ = await run_engine(Provider([response]))
    workspace = workspace_fixture.instances[-1]
    assert result.status == 'failed'
    assert workspace.actions == []
    assert workspace.cleaned


async def test_reused_call_id_rejects_entire_later_batch(workspace_fixture):
    provider = Provider([reply(call('used')), reply(call('new'), call('used'))])
    result, _ = await run_engine(provider)
    assert result.status == 'failed'
    assert workspace_fixture.instances[-1].actions == [('shell', 'touch forbidden')]


@pytest.mark.parametrize('name,arguments', [
    ('read_file', {'path': 'calc.py', 'start_line': True}),
    ('read_file', {'path': 'calc.py', 'start_line': 0}),
    ('read_file', {'path': 'calc.py', 'end_line': 201}),
    ('read_file', {'path': 'calc.py', 'start_line': 5, 'end_line': 4}),
    ('read_file', {'path': 'calc.py', 'unexpected': 1}),
    ('search', {'query': 123}),
    ('search', {'query': 'needle', 'regex': True}),
    ('list_files', {'path': '.', 'glob': '../outside'}),
    ('list_files', {'path': '.', 'glob': '/absolute'}),
    ('delete_file', {'path': '.', 'expected_sha256': 'a' * 64}),
    ('delete_file', {'path': 'calc.py', 'expected_sha256': 'invalid'}),
    ('edit_file', {'path': 'calc.py', 'expected_sha256': 'a' * 64, 'old_text': '', 'new_text': 'new'}),
    ('edit_file', {'path': 'calc.py', 'expected_sha256': 'invalid', 'old_text': 'old', 'new_text': 'new'}),
    ('write_file', {'path': 'calc.py', 'content': 42}),
    ('write_file', {'path': 'calc.py', 'content': 'x' * (1024 * 1024 + 1)}),
    ('shell', {'command': 'true', 'timeout': 60}),
    ('shell', {'command': 'echo\x00bad'}),
    ('unregistered', {}),
    ('read_file', {'path': '../outside'}),
    ('write_file', {'path': '/absolute', 'content': 'new'}),
])
async def test_strict_tool_arguments_prevent_side_effects(workspace_fixture, name, arguments):
    result, _ = await run_engine(Provider([reply(call('invalid', name, arguments))]))
    assert result.status == 'failed'
    assert workspace_fixture.instances[-1].actions == []


async def test_provider_401_is_safe_gateway_error_without_retry():
    provider = Provider([httpx.Response(401, text=MODEL_TOKEN + ' invalid credential')])
    with pytest.raises(ModelError) as error:
        await ModelClient(transport=provider.transport).complete(settings(), [{'role': 'user', 'content': 'Fix addition'}], set())
    assert error.value.status_code == 502
    assert MODEL_TOKEN not in str(error.value)
    assert len(provider.inputs) == 1


@pytest.mark.parametrize('response', [
    httpx.Response(302, headers={'Location': 'https://other.invalid/completion'}),
    httpx.Response(200, content=b'x' * (256 * 1024 + 1)),
])
async def test_model_transport_rejects_redirect_and_oversized_response(workspace_fixture, response):
    provider = Provider([response])
    result, _ = await run_engine(provider)
    assert result.status == 'failed'
    assert workspace_fixture.instances[-1].actions == []
    assert len(provider.inputs) == 1


async def test_failed_final_check_returns_evidence_and_continues_original_loop(workspace_fixture):
    workspace_fixture.check_codes = (1, 1, 0)
    def finish_after_failure(payload):
        evidence = json.dumps(payload['messages'])
        assert 'assertion failed' in evidence
        assert GOAL.summary in evidence
        return reply(content='Fixed after reviewing failing evidence')
    provider = Provider([reply(content='Finished'), finish_after_failure])
    result, _ = await run_engine(provider)
    assert result.status == 'completed'
    assert [(check.phase, check.exit_code) for check in result.checks] == [
        ('setup', 0), ('baseline', 1), ('final', 1), ('final', 0),
    ]
    assert workspace_fixture.instances[-1].cleaned


async def test_failed_final_check_cannot_reset_round_budget(workspace_fixture, monkeypatch):
    workspace_fixture.check_codes = (1, 1)
    monkeypatch.setattr(engine_module, 'MAX_ROUNDS', 2)
    provider = Provider([reply(content='Finished'), reply(content='Finished again')])
    result, _ = await run_engine(provider)
    assert result.status == 'exhausted'
    assert [check.exit_code for check in result.checks if check.phase == 'final'] == [1, 1]
    assert len(provider.inputs) == 2


async def test_event_failure_prevents_tool_side_effect_and_cleans_up(workspace_fixture):
    provider = Provider([reply(call())])
    with pytest.raises(Exception, match='database unavailable|事件|日志'):
        await run_engine(provider, sink=RecordingSink(fail_on='tool_start'))
    workspace = workspace_fixture.instances[-1]
    assert workspace.actions == []
    assert workspace.cleaned


async def test_input_budget_exhaustion_never_sends_partial_goal(workspace_fixture, monkeypatch):
    monkeypatch.setattr(engine_module, 'MAX_INPUT_BYTES', 1)
    provider = Provider([])
    result, _ = await run_engine(provider)
    assert result.status == 'exhausted'
    assert provider.inputs == []
    assert workspace_fixture.instances[-1].actions == []


async def test_event_budget_preserves_stop_without_unlogged_mutation(workspace_fixture, monkeypatch):
    monkeypatch.setattr(engine_module, 'MAX_EVENTS', 2)
    provider = Provider([reply(call())])
    result, events = await run_engine(provider)
    assert result.status == 'exhausted'
    assert workspace_fixture.instances[-1].actions == []
    assert len(events) <= 2


async def test_wall_clock_budget_stops_waiting_model_and_cleans_up(workspace_fixture, monkeypatch):
    import asyncio
    async def waiting_response(request):
        await asyncio.sleep(1)
        return reply(call())
    monkeypatch.setattr(engine_module, 'MAX_RUN_SECONDS', 0.01)
    result = await ExecutionEngine(model_transport=httpx.MockTransport(waiting_response)).run(
        run_id=uuid4(), source=make_source(), goal=GOAL, model=settings(),
        github_credentials=GitHubGitCredentials(api_token=GITHUB_TOKEN, private_key=''),
        git_auth_strategy='https_token', image='repopilot-dev:local', sink=DISCARD_SINK,
    )
    assert result.status == 'exhausted'
    assert workspace_fixture.instances[-1].actions == []
    assert workspace_fixture.instances[-1].cleaned


async def test_failed_run_preserves_existing_patch_and_visible_failure(workspace_fixture):
    provider = Provider([reply(call()), httpx.Response(500, text='provider failed')])
    result, _ = await run_engine(provider)
    assert result.status == 'failed'
    assert result.patch == workspace_fixture.patch
    assert result.report
    assert workspace_fixture.instances[-1].capture_count == 1


async def test_capture_failure_cannot_be_reported_as_no_changes(workspace_fixture):
    workspace_fixture.capture_error = 'Cannot obtain final archive'
    result, _ = await run_engine(Provider([reply(content='Finished')]))
    assert result.status == 'failed'
    assert 'Cannot obtain final archive' in result.report
    assert '未产生代码差异' not in result.report
    assert workspace_fixture.instances[-1].cleaned


async def test_oversized_patch_is_failed_not_truncated_or_claimed_unchanged(workspace_fixture, monkeypatch):
    monkeypatch.setattr(engine_module, 'MAX_PATCH_BYTES', 32)
    result, _ = await run_engine(Provider([reply(content='Finished')]))
    assert result.status == 'failed'
    assert result.patch == ''
    assert '成果超过保存上限' in result.report
    assert '未产生代码差异' not in result.report


async def test_report_and_event_envelopes_respect_utf8_storage_limits(workspace_fixture, monkeypatch):
    monkeypatch.setattr(engine_module, 'MAX_REPORT_BYTES', 128)
    content = '结果\\"\n' * 12000
    result, events = await run_engine(Provider([reply(content=content)]))
    assert result.status == 'completed'
    assert len(result.report.encode()) <= 128
    assert '截断' in result.report
    assistant = next(payload for kind, payload in events if kind == 'assistant')
    assert assistant['truncated'] is True
    assert len(json.dumps(assistant, ensure_ascii=False, separators=(',', ':')).encode()) <= 32 * 1024


async def test_recoverable_tool_failure_is_visible_evidence_not_success(workspace_fixture):
    async def missing_file(self, name, arguments):
        raise ToolError('Requested file does not exist')
    workspace_fixture.tool = missing_file
    def after_failure(payload):
        tools = [item for item in payload['messages'] if item['role'] == 'tool']
        evidence = json.loads(tools[-1]['content'])
        assert evidence['ok'] is False
        assert 'does not exist' in evidence['error']
        return reply(content='Could not read requested file; review coverage limitation')
    result, events = await run_engine(Provider([
        reply(call('missing', 'read_file', {'path': 'missing.py'})), after_failure,
    ]))
    assert result.status == 'completed'
    assert 'coverage limitation' in result.report
    failures = [payload for kind, payload in events if kind == 'tool_result']
    assert failures[0]['result']['ok'] is False


async def test_unknown_network_result_is_not_retried(workspace_fixture):
    requests = []
    def disconnected(request):
        requests.append(request)
        raise httpx.ReadError('Connection lost after submission', request=request)
    result = await ExecutionEngine(model_transport=httpx.MockTransport(disconnected)).run(
        run_id=uuid4(), source=make_source(), goal=GOAL, model=settings(),
        github_credentials=GitHubGitCredentials(api_token=GITHUB_TOKEN, private_key=''),
        git_auth_strategy='https_token', image='repopilot-dev:local', sink=DISCARD_SINK,
    )
    assert result.status == 'failed'
    assert '未自动重试' in result.report
    assert len(requests) == 1
    assert workspace_fixture.instances[-1].actions == []


async def test_cleanup_failure_cannot_return_completed(workspace_fixture):
    async def failed_cleanup(self):
        raise WorkspaceError('Container removal not confirmed')
    workspace_fixture.cleanup = failed_cleanup
    with pytest.raises(WorkspaceError, match='removal not confirmed'):
        await run_engine(Provider([reply(content='Finished')]))


async def test_setup_failure_blocks_before_model_and_preserves_check_evidence(workspace_fixture):
    workspace_fixture.setup_code = 7
    provider = Provider([])
    result, _ = await run_engine(provider)
    assert result.status == 'blocked'
    assert provider.inputs == []
    assert [(check.phase, check.exit_code) for check in result.checks] == [('setup', 7)]
    assert workspace_fixture.instances[-1].cleaned


async def test_visible_text_only_and_known_secrets_redacted(workspace_fixture):
    provider = Provider([reply(
        content=f'Visible summary {MODEL_TOKEN} {GITHUB_TOKEN}',
        reasoning_content='PRIVATE CHAIN OF THOUGHT', reasoning='PRIVATE REASONING',
    )])
    result, events = await run_engine(provider)
    saved = json.dumps({'report': result.report, 'events': events}, ensure_ascii=False)
    assert 'Visible summary' in saved
    assert MODEL_TOKEN not in saved and GITHUB_TOKEN not in saved
    assert 'PRIVATE CHAIN OF THOUGHT' not in saved and 'PRIVATE REASONING' not in saved
    for _, payload in events:
        assert len(json.dumps(payload, ensure_ascii=False).encode()) <= 32 * 1024


def test_patch_detection_reconstructs_only_complete_credentials_per_hunk_version():
    for marker in ('+', '-', ' '):
        patch = ('diff --git a/key b/key\n@@ -1,3 +1,3 @@\n'
                 + ''.join(marker + line for line in MULTILINE_PRIVATE_KEY.splitlines(keepends=True)))
        assert patch_contains_secrets(patch, (MULTILINE_PRIVATE_KEY,))

    header, body, footer = MULTILINE_PRIVATE_KEY.splitlines(keepends=True)
    mixed_versions = (
        'diff --git a/source b/source\n@@ -1,2 +1,1 @@\n'
        + '-' + header + '-' + body + '+' + footer
    )
    assert not patch_contains_secrets(mixed_versions, (MULTILINE_PRIVATE_KEY,))
    separate_hunks = (
        'diff --git a/source b/source\n@@ -0,0 +1,2 @@\n'
        + '+' + header + '+' + body
        + '@@ -10,0 +11,1 @@\n+' + footer
    )
    assert not patch_contains_secrets(separate_hunks, (MULTILINE_PRIVATE_KEY,))
    key_fragment = 'diff --git a/key b/key\n@@ -0,0 +1 @@\n+' + header
    assert not patch_contains_secrets(key_fragment, (MULTILINE_PRIVATE_KEY,))


@pytest.mark.parametrize('secret,hunk', [
    (MODEL_TOKEN, f'@@ -1 +1 @@\n-old\n+credential = "{MODEL_TOKEN}"\n'),
    (GITHUB_TOKEN, f'@@ -1,2 +1,2 @@\n {GITHUB_TOKEN}\n-old\n+new\n'),
], ids=['added-code', 'context-line'])
async def test_single_line_patch_credentials_fail_without_redacted_rewrite(workspace_fixture, secret, hunk):
    workspace_fixture.patch = 'diff --git a/calc.py b/calc.py\n--- a/calc.py\n+++ b/calc.py\n' + hunk
    result, events = await run_engine(Provider([reply(content='Finished')]))
    assert result.status == 'failed'
    assert result.patch == ''
    assert '控制面凭据' in result.report
    assert secret not in result.report + json.dumps(events, ensure_ascii=False)


async def test_multiline_private_key_added_to_patch_is_rejected_not_returned(workspace_fixture):
    workspace_fixture.patch = (
        'diff --git a/key.txt b/key.txt\n--- /dev/null\n+++ b/key.txt\n@@ -0,0 +1,3 @@\n'
        + ''.join('+' + line for line in MULTILINE_PRIVATE_KEY.splitlines(keepends=True))
    )
    result, events = await run_engine(
        Provider([reply(content='Finished')]),
        github_credentials=GitHubGitCredentials(api_token=GITHUB_TOKEN, private_key=MULTILINE_PRIVATE_KEY),
    )
    saved = result.report + result.patch + json.dumps(events, ensure_ascii=False)
    assert result.status == 'failed' and result.patch == ''
    assert '控制面凭据' in result.report
    assert KEY_MATERIAL not in saved
    artifact = next(payload for kind, payload in events if kind == 'artifact')
    assert artifact['patch_bytes'] == 0 and artifact['captured'] is False
    assert artifact['has_changes'] is False


async def test_no_diff_completion_explicitly_reports_no_changes(workspace_fixture):
    workspace_fixture.patch = ''
    result, _ = await run_engine(Provider([reply(content='Already correct')]))
    assert result.status == 'completed'
    assert result.patch == ''
    assert '未产生代码差异' in result.report


@real_docker
async def test_dot_prefixed_read_allows_same_file_edit(docker_workspace):
    async with docker_workspace() as (workspace, _):
        dispatcher = ToolDispatcher(workspace)
        def validated(call_id, name, arguments):
            return validate_batch([call(call_id, name, arguments)], set())[0]
        read_call = validated('read', 'read_file', {'path': './calc.py'})
        # One file has one identity: the dot prefix is folded at validation.
        assert read_call.arguments['path'] == 'calc.py'
        read = await dispatcher.execute(read_call)
        assert read.get('ok') is not False and not read.get('error'), read
        edit = await dispatcher.execute(validated('edit', 'edit_file', {
            'path': 'calc.py', 'expected_sha256': read['sha256'],
            'old_text': 'return a - b', 'new_text': 'return a + b',
        }))
        assert edit.get('ok') is not False and not edit.get('error'), edit
        content = await dispatcher.execute(validated('reread', 'read_file', {'path': 'calc.py'}))
        assert 'return a + b' in content['content']


@real_docker
async def test_actual_docker_rejects_stale_sha_after_shell_and_keeps_new_content(docker_workspace):
    async with docker_workspace() as (workspace, _):
        dispatcher = ToolDispatcher(workspace)
        def validated(call_id, name, arguments):
            return validate_batch([call(call_id, name, arguments)], set())[0]
        read = await dispatcher.execute(validated('read', 'read_file', {'path': 'calc.py'}))
        old_sha = read['sha256']
        shell = await dispatcher.execute(validated('shell', 'shell', {
            'command': "printf 'def add(a, b): return a * b\\n' > calc.py",
        }))
        assert shell['exit_code'] == 0
        failure = await dispatcher.execute(validated('stale', 'edit_file', {
            'path': 'calc.py', 'expected_sha256': old_sha,
            'old_text': 'return a - b', 'new_text': 'return a + b',
        }))
        assert failure.get('error') or failure.get('ok') is False
        reread = await dispatcher.execute(validated('reread', 'read_file', {'path': 'calc.py'}))
        assert 'return a * b' in reread['content']
        assert reread['sha256'] != old_sha


@real_docker
async def test_actual_engine_reads_edits_checks_captures_applicable_patch_and_removes_container(tmp_path, monkeypatch):
    assert shutil.which('docker'), 'Docker coverage enabled but Docker CLI is unavailable'
    code, output = await command('docker', 'info', '--format', '{{.ServerVersion}}')
    assert code == 0, f'Docker coverage enabled but Docker daemon is unavailable: {output}'
    original = b'def add(a, b): return a - b\n'
    sha = hashlib.sha256(original).hexdigest()
    provider = Provider([
        reply(call('read', 'read_file', {'path': 'calc.py'})),
        reply(call('edit', 'edit_file', {
            'path': 'calc.py', 'expected_sha256': sha,
            'old_text': 'return a - b', 'new_text': 'return a + b',
        })),
        reply(content='Repaired addition; review the patch'),
    ])
    upstream = tmp_path / 'upstream'
    upstream.mkdir()
    (upstream / 'calc.py').write_bytes(original)
    (upstream / 'pyproject.toml').write_bytes(b'[project]\nname="calc-fixture"\nversion="0.1.0"\nrequires-python=">=3.12,<3.13"\ndependencies=[]\n[tool.uv]\npackage=false\n')
    (upstream / 'test_calc.py').write_bytes(b'import unittest\nfrom calc import add\nclass TestAdd(unittest.TestCase):\n def test_add(self): self.assertEqual(add(2, 3), 5)\n')
    assert (await command('git', 'init', '--quiet', cwd=upstream))[0] == 0
    assert (await command('git', 'add', '.', cwd=upstream))[0] == 0
    assert (await command('git', '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                          'commit', '--quiet', '-m', 'fixture', cwd=upstream))[0] == 0
    async def local_clone(repository_url, commit, destination, credentials, *, strategy, timeout=90):
        shutil.copytree(upstream, destination)
    monkeypatch.setattr(workspace_module, 'clone_fixed_commit', local_clone)
    sink = RecordingSink()
    run_id = uuid4()
    engine = ExecutionEngine(model_transport=provider.transport)
    try:
        result = await engine.run(
            run_id=run_id, source=make_source(), goal=GOAL, model=settings(),
            github_credentials=GitHubGitCredentials(api_token=GITHUB_TOKEN, private_key=''),
            git_auth_strategy='https_token',
            image=os.environ.get('REPOPILOT_TEST_IMAGE', 'repopilot-dev:local'), sink=sink,
        )
        assert result.status == 'completed', result.report
        assert [(check.phase, check.exit_code) for check in result.checks] == [('setup', 0), ('baseline', 1), ('final', 0)]
        assert result.checks[1].command == result.checks[2].command
        assert 'unittest' in result.checks[1].command
        patch_file = tmp_path / 'result.patch'
        patch_file.write_text(result.patch)
        fresh = tmp_path / 'fresh'
        fresh.mkdir()
        (fresh / 'calc.py').write_bytes(original)
        code, output = await command('git', 'apply', '--binary', str(patch_file), cwd=fresh)
        assert code == 0, output
        code, output = await command('python3', '-c', 'from calc import add; assert add(2, 3) == 5', cwd=fresh)
        assert code == 0, output
        code, _ = await command('docker', 'inspect', f'repopilot-run-{run_id}')
        assert code != 0, 'Container must be gone before completion is returned'
        starts = [payload['call_id'] for kind, payload in sink.events if kind == 'tool_start']
        results = [payload['call_id'] for kind, payload in sink.events if kind == 'tool_result']
        assert starts == results == ['read', 'edit']
        saved = json.dumps(sink.events, ensure_ascii=False) + result.report + result.patch
        assert MODEL_TOKEN not in saved and GITHUB_TOKEN not in saved
    finally:
        await engine.cleanup(run_id)


async def test_file_reads_bound_utf8_content_but_hash_the_whole_file(tmp_path, monkeypatch):
    monkeypatch.setattr(container_helper, 'ROOT', tmp_path)
    data = ('第一行\n' + '内容' * 10000 + '\nlast line\n').encode()
    (tmp_path / 'large.txt').write_bytes(data)
    result = container_helper.execute('read_file', {'path': 'large.txt'})
    assert len(result['content'].encode()) <= 16 * 1024
    assert result['truncated'] is True
    assert result['sha256'] == hashlib.sha256(data).hexdigest()
    assert 'last line' not in result['content']


async def test_search_is_literal_and_bounded_not_regex(tmp_path, monkeypatch):
    monkeypatch.setattr(container_helper, 'ROOT', tmp_path)
    (tmp_path / 'source.txt').write_text('a.b\naxb\n' + 'a.b\n' * 120)
    result = container_helper.execute('search', {'query': 'a.b', 'path': '.'})
    assert len(result['matches']) == 100
    assert result['truncated'] is True
    assert all(match['content'] == 'a.b' for match in result['matches'])
    assert all(match['line'] != 2 for match in result['matches'])


async def test_search_explicitly_skips_ignored_directories_without_using_gitignore(tmp_path, monkeypatch):
    monkeypatch.setattr(container_helper, 'ROOT', tmp_path)
    (tmp_path / 'src').mkdir()
    (tmp_path / 'src/visible.py').write_text('needle\n')
    (tmp_path / 'ignored.txt').write_text('needle\n')
    (tmp_path / '.gitignore').write_text('ignored.txt\n')
    for name in ('node_modules/dependency.js', 'src/vendor/ignored.py', '.git/config'):
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text('needle\n')
    result = container_helper.execute('search', {'query': 'needle', 'path': '.'})
    assert {match['path'] for match in result['matches']} == {'ignored.txt', 'src/visible.py'}
    assert container_helper.execute('search', {'query': 'needle', 'path': 'node_modules'}) == {
        'matches': [], 'truncated': False,
    }
    assert container_helper.execute('search', {'query': 'absent', 'path': '.'}) == {
        'matches': [], 'truncated': False,
    }


async def test_search_skips_non_utf8_and_bounds_long_lines(tmp_path, monkeypatch):
    monkeypatch.setattr(container_helper, 'ROOT', tmp_path)
    (tmp_path / 'binary.dat').write_bytes(b'needle\x00hidden\n')
    (tmp_path / 'invalid.txt').write_bytes(b'needle\xffhidden\n')
    (tmp_path / 'long.txt').write_text('needle' + 'x' * 20000 + '\n')
    result = container_helper.execute('search', {'query': 'needle', 'path': '.'})
    assert [match['path'] for match in result['matches']] == ['long.txt']
    assert len(json.dumps(result, ensure_ascii=False).encode()) <= 16 * 1024


async def test_search_reports_ripgrep_execution_errors(tmp_path, monkeypatch):
    monkeypatch.setattr(container_helper, 'ROOT', tmp_path)
    executable = tmp_path / 'bin/rg'
    executable.parent.mkdir()
    executable.write_text('#!/bin/sh\necho "rg exploded" >&2\nexit 2\n')
    executable.chmod(0o755)
    monkeypatch.setenv('PATH', str(executable.parent))
    with pytest.raises(ValueError, match='Search failed: rg exploded'):
        container_helper.execute('search', {'query': 'needle', 'path': '.'})


async def test_list_files_supports_bounded_safe_globs_and_skips_ignored(tmp_path, monkeypatch):
    root = tmp_path / 'workspace'
    root.mkdir()
    monkeypatch.setattr(container_helper, 'ROOT', root)
    for name in ('root.py', 'src/a.py', 'src/nested/b.py', 'src/skip.txt',
                 'node_modules/dependency.py', 'src/vendor/ignored.py'):
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text('source\n')
    outside = tmp_path / 'outside.py'
    outside.write_text('secret\n')
    (root / 'link.py').symlink_to(outside)
    result = container_helper.execute('list_files', {'path': '.', 'glob': '**/*.py'})
    assert set(result['files']) == {'root.py', 'src/a.py', 'src/nested/b.py'}
    assert result['truncated'] is False
    assert container_helper.execute('list_files', {'path': 'src', 'glob': '*.py'}) == {
        'files': ['src/a.py'], 'truncated': False,
    }
    many = root / 'many'
    many.mkdir()
    for index in range(205):
        (many / f'{index:03}.txt').write_text('x')
    bounded = container_helper.execute('list_files', {'path': 'many', 'glob': '**/*'})
    assert len(bounded['files']) == 200
    assert bounded['truncated'] is True


async def test_delete_file_requires_current_hash_and_rejects_directories_and_links(tmp_path, monkeypatch):
    root = tmp_path / 'workspace'
    root.mkdir()
    monkeypatch.setattr(container_helper, 'ROOT', root)
    target = root / 'source.txt'
    target.write_text('source\n')
    with pytest.raises(ValueError, match='before deleting'):
        container_helper.execute('delete_file', {'path': 'source.txt', 'expected_sha256': '0' * 64})
    assert target.read_text() == 'source\n'
    with pytest.raises(ValueError, match='regular file'):
        container_helper.execute('delete_file', {'path': '.', 'expected_sha256': '0' * 64})
    outside = tmp_path / 'outside.txt'
    outside.write_text('outside\n')
    (root / 'link').symlink_to(outside)
    with pytest.raises(ValueError):
        container_helper.execute('delete_file', {'path': 'link', 'expected_sha256': '0' * 64})
    assert outside.read_text() == 'outside\n'
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    assert container_helper.execute('delete_file', {'path': 'source.txt', 'expected_sha256': digest}) == {
        'deleted': True,
    }
    assert not target.exists()


async def test_list_and_delete_dispatch_without_closing_lsp(monkeypatch):
    workspace = Workspace(uuid4())
    workspace.prepared = True
    actions = []
    async def helper(name, arguments, **kwargs):
        actions.append((name, arguments))
        return {'files': [], 'truncated': False} if name == 'list_files' else {'deleted': True}
    async def forbidden_close():
        raise AssertionError('Ordinary file tools must not close LSP')
    monkeypatch.setattr(workspace, '_helper', helper)
    monkeypatch.setattr(workspace, '_close_lsp', forbidden_close)
    dispatcher = ToolDispatcher(workspace)
    calls = [
        ('list', 'list_files', {'path': '.', 'glob': '**/*.py'}),
        ('delete', 'delete_file', {'path': 'old.py', 'expected_sha256': 'a' * 64}),
    ]
    for call_id, name, arguments in calls:
        validated = validate_batch([call(call_id, name, arguments)], set())[0]
        assert (await dispatcher.execute(validated))['ok'] is True
        await workspace.helper_action(name, validated.arguments)
    assert [name for name, _ in actions] == [
        'list_files', 'list_files', 'delete_file', 'delete_file',
    ]


async def test_container_helper_serve_processes_sequential_json_lines(tmp_path, monkeypatch):
    monkeypatch.setattr(container_helper, 'ROOT', tmp_path)
    requests = [
        {'name': 'write_file', 'arguments': {'path': 'served.txt', 'content': 'persistent\n'}},
        {'name': 'read_file', 'arguments': {'path': 'served.txt'}},
    ]
    encoded = b''.join(json.dumps(request).encode() + b'\n' for request in requests)
    stdin = io.TextIOWrapper(io.BytesIO(encoded), encoding='utf-8')
    stdout = io.StringIO()
    monkeypatch.setattr(container_helper.sys, 'stdin', stdin)
    monkeypatch.setattr(container_helper.sys, 'stdout', stdout)
    monkeypatch.setattr(container_helper.sys, 'argv', ['container_helper.py', 'serve'])
    container_helper.main()
    responses = [json.loads(line) for line in stdout.getvalue().splitlines()]
    assert len(responses) == 2
    assert all(response['ok'] for response in responses)
    assert responses[1]['result']['content'] == 'persistent\n'


async def test_workspace_reuses_one_persistent_helper_for_serialized_requests(monkeypatch):
    workspace = Workspace(uuid4())
    workspace.prepared = True
    process = FakeHelperProcess([
        b'{"ok":true,"result":{"value":"first"}}\n',
        b'{"ok":true,"result":{"value":"second"}}\n',
    ])
    starts = []
    async def start():
        starts.append(1)
        return process
    monkeypatch.setattr(workspace, '_start_helper', start)
    first, second = await asyncio.gather(
        workspace._helper('read_file', {'path': 'one.txt'}),
        workspace._helper('read_file', {'path': 'two.txt'}),
    )
    assert (first['value'], second['value']) == ('first', 'second')
    assert len(starts) == 1
    requests = [json.loads(request) for request in process.stdin.requests]
    assert [request['arguments']['path'] for request in requests] == ['one.txt', 'two.txt']


@pytest.mark.parametrize('mode', ['malformed', 'eof', 'exited'])
async def test_bad_helper_response_never_replays_request(monkeypatch, mode):
    workspace = Workspace(uuid4())
    workspace.prepared = True
    valid = b'{"ok":true,"result":{"replayed":true}}\n'
    process = FakeHelperProcess(
        [] if mode == 'eof' else ([valid] if mode == 'exited' else [b'{broken\n', valid]),
        returncode=1 if mode == 'exited' else None,
    )
    starts, cleanups = [], []
    async def start():
        starts.append(1)
        return process
    async def cleanup():
        cleanups.append(1)
        workspace.prepared = False
    monkeypatch.setattr(workspace, '_start_helper', start)
    monkeypatch.setattr(workspace, 'cleanup', cleanup)
    with pytest.raises(WorkspaceError):
        await workspace._helper('edit_file', {'path': 'source.txt', 'content': 'not replayed'})
    assert len(starts) == 1
    assert len(cleanups) == 1
    assert len(process.stdin.requests) == (0 if mode == 'exited' else 1)


async def test_cleanup_closes_kills_and_confirms_host_helper_group(monkeypatch):
    workspace = Workspace(uuid4())
    workspace.prepared = True
    process = await asyncio.create_subprocess_exec(
        'python3', '-c', 'import time; time.sleep(60)',
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL, start_new_session=True,
    )
    workspace._helper_process = process
    monkeypatch.setattr(workspace_module, 'HELPER_SHUTDOWN_TIMEOUT', .05)
    async def docker(*args, **kwargs):
        assert args[:2] == ('container', 'ls')
        return 0, b'', b''
    monkeypatch.setattr(workspace, '_docker', docker)
    try:
        async with asyncio.timeout(2):
            await workspace.cleanup()
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    assert process.stdin.is_closing()
    assert process.returncode is not None
    assert workspace._helper_process is None
    assert workspace.prepared is False
    with pytest.raises(ProcessLookupError):
        os.killpg(process.pid, 0)


async def test_prepare_uses_repository_scoped_named_cache_volumes(monkeypatch):
    async def clone(repository_url, commit, destination, credentials, *, strategy):
        destination.mkdir()
        (destination / 'source.txt').write_text('source\n')
    monkeypatch.setattr(workspace_module, 'clone_fixed_commit', clone)
    urls = ['https://github.com/example/one', 'https://github.com/example/two']
    mounted = {}
    for url in urls:
        workspace = Workspace(uuid4())
        calls = []
        async def docker(*args, _calls=calls, **kwargs):
            _calls.append(args)
            if args[:2] == ('image', 'inspect'):
                return 0, json.dumps({'Id': 'sha256:' + 'a' * 64, 'Config': {}}).encode(), b''
            return 0, b'', b''
        monkeypatch.setattr(workspace, '_docker', docker)
        try:
            await workspace.prepare(
                source=make_source(repository_url=url),
                github_credentials=GitHubGitCredentials(api_token=GITHUB_TOKEN, private_key=''),
                git_auth_strategy='https_token', image='repopilot-dev:local',
            )
            create = next(call for call in calls if call[0] == 'create')
            mounts = [create[index + 1] for index, value in enumerate(create) if value == '--mount']
            digest = hashlib.sha256(url.encode()).hexdigest()
            assert set(mounts) == {
                f'type=volume,source=repopilot-uv-{digest},target=/home/runner/.cache/uv',
                f'type=volume,source=repopilot-npm-{digest},target=/home/runner/.npm',
            }
            assert all(',source=/' not in mount for mount in mounts)
            assert '--network=none' in create
            mounted[url] = mounts
        finally:
            await workspace.cleanup()
    assert mounted[urls[0]] != mounted[urls[1]]


async def test_existing_file_write_and_ambiguous_edit_do_not_destroy_source(tmp_path, monkeypatch):
    monkeypatch.setattr(container_helper, 'ROOT', tmp_path)
    target = tmp_path / 'source.txt'
    target.write_text('old old\n')
    with pytest.raises(FileExistsError):
        container_helper.execute('write_file', {'path': 'source.txt', 'content': 'overwrite'})
    with pytest.raises(ValueError, match='exactly once'):
        container_helper.execute('edit_file', {
            'path': 'source.txt', 'expected_sha256': hashlib.sha256(target.read_bytes()).hexdigest(),
            'old_text': 'old', 'new_text': 'new',
        })
    assert target.read_text() == 'old old\n'


@pytest.mark.parametrize('failure', ['write', 'flush', 'close'])
def test_write_file_io_failures_leave_no_target_or_temporary_file(tmp_path, monkeypatch, failure):
    root = tmp_path / 'workspace'
    root.mkdir()
    monkeypatch.setattr(container_helper, 'ROOT', root)
    target = root / 'new.txt'
    real_path_open = Path.open
    real_fdopen = os.fdopen

    class FailingStream:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            self.stream.__enter__()
            return self

        def __exit__(self, exc_type, exc_value, traceback):
            try:
                if failure == 'flush' and exc_type is None:
                    raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
                self.stream.close()
                if failure == 'close' and exc_type is None:
                    raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
            finally:
                self.stream.close()
            return False

        def write(self, data):
            if failure == 'write':
                self.stream.write(data[:1])
                raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
            return self.stream.write(data)

        def fileno(self):
            return self.stream.fileno()

    def path_open(self, mode='r', *args, **kwargs):
        stream = real_path_open(self, mode, *args, **kwargs)
        return FailingStream(stream) if mode == 'xb' else stream

    def fdopen(fd, mode='r', *args, **kwargs):
        return FailingStream(real_fdopen(fd, mode, *args, **kwargs))

    # Path.open covers the old implementation; os.fdopen drives the atomic one.
    monkeypatch.setattr(Path, 'open', path_open)
    monkeypatch.setattr(container_helper.os, 'fdopen', fdopen)
    with pytest.raises(OSError) as error:
        container_helper.execute('write_file', {'path': 'new.txt', 'content': 'complete contents\n'})
    assert error.value.errno == errno.ENOSPC
    assert not target.exists()
    assert list(root.iterdir()) == []


def test_write_file_never_overwrites_target_created_during_write(tmp_path, monkeypatch):
    root = tmp_path / 'workspace'
    root.mkdir()
    monkeypatch.setattr(container_helper, 'ROOT', root)
    target = root / 'raced.txt'
    real_fdopen = os.fdopen

    class RacingStream:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            self.stream.__enter__()
            return self

        def __exit__(self, *exc_info):
            self.stream.close()
            target.write_text('concurrent creator\n')
            return False

        def write(self, data):
            return self.stream.write(data)

        def fileno(self):
            return self.stream.fileno()

    monkeypatch.setattr(
        container_helper.os, 'fdopen',
        lambda fd, mode='r', *args, **kwargs: RacingStream(real_fdopen(fd, mode, *args, **kwargs)),
    )
    with pytest.raises(FileExistsError):
        container_helper.execute('write_file', {'path': 'raced.txt', 'content': 'must not overwrite\n'})
    assert target.read_text() == 'concurrent creator\n'
    assert not list(root.glob('.repopilot-write-*'))


async def test_links_and_binary_reads_cannot_expose_outside_data(tmp_path, monkeypatch):
    root = tmp_path / 'workspace'
    root.mkdir()
    monkeypatch.setattr(container_helper, 'ROOT', root)
    outside = tmp_path / 'secret.txt'
    outside.write_text('outside secret')
    (root / 'link').symlink_to(outside)
    (root / 'binary').write_bytes(b'\x00secret')
    for path in ('link', '../secret.txt', 'binary'):
        with pytest.raises(ValueError):
            container_helper.execute('read_file', {'path': path})
    assert outside.read_text() == 'outside secret'


async def test_cumulative_input_budget_stops_before_second_model_submission(workspace_fixture, monkeypatch):
    def first_response(payload):
        size = len(json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode())
        monkeypatch.setattr(engine_module, 'MAX_INPUT_BYTES', size + 1)
        return reply(call('first', 'shell', {'command': 'inspect source'}))
    provider = Provider([first_response])
    result, _ = await run_engine(provider)
    assert result.status == 'exhausted'
    assert len(provider.inputs) == 1
    assert workspace_fixture.instances[-1].actions == [('shell', 'inspect source')]


async def test_reasoning_and_tool_output_secrets_never_enter_next_model_turn(workspace_fixture):
    original_shell = workspace_fixture.shell
    async def shell_with_secrets(self, command, timeout=60, *, cwd='.', project=None):
        if command == CHECK:
            return await original_shell(self, command, timeout)
        return CommandResult(0, f'Visible tool output {MODEL_TOKEN} {GITHUB_TOKEN}', False)
    workspace_fixture.shell = shell_with_secrets
    def next_response(payload):
        messages = json.dumps(payload['messages'])
        assert 'Visible tool output' in messages
        assert MODEL_TOKEN not in messages and GITHUB_TOKEN not in messages
        assert 'HIDDEN REASONING' not in messages
        return reply(content='Finished after inspecting actual tool evidence')
    provider = Provider([
        reply(call(), reasoning_content='HIDDEN REASONING'), next_response,
    ])
    result, events = await run_engine(provider)
    assert result.status == 'completed'
    saved = json.dumps(events) + result.report
    assert MODEL_TOKEN not in saved and GITHUB_TOKEN not in saved
    assert 'HIDDEN REASONING' not in saved
