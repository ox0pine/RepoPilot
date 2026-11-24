from __future__ import annotations

from uuid import uuid4

from factories import make_source
from test_execution import (
    GITHUB_TOKEN,
    GOAL,
    Provider,
    RecordingSink,
    reply,
    settings,
    workspace_fixture,
)

from repopilot.execution.engine import ExecutionEngine
from repopilot.execution.git import GitHubGitCredentials


async def test_baseline_and_final_checks_use_independent_configured_timeouts(
    workspace_fixture, monkeypatch,
):
    timeouts = []
    original = workspace_fixture.shell

    async def shell(self, command, timeout=60, **kwargs):
        timeouts.append(timeout)
        return await original(self, command, timeout=timeout, **kwargs)

    monkeypatch.setattr(workspace_fixture, 'shell', shell)
    provider = Provider([reply(content='Finished')])
    result = await ExecutionEngine(
        model_transport=provider.transport,
        baseline_check_timeout=123,
        final_check_timeout=234,
    ).run(
        run_id=uuid4(), source=make_source(), goal=GOAL, model=settings(),
        github_credentials=GitHubGitCredentials(api_token=GITHUB_TOKEN, private_key=''),
        git_auth_strategy='https_token', image='repopilot-dev:local', sink=RecordingSink(),
    )

    assert result.status == 'completed'
    assert timeouts == [123, 234]


__all__ = ['workspace_fixture']
