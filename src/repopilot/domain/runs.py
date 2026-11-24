from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictStr, field_validator

from repopilot.domain.lifecycle import DeliveryState, RunStatus
from repopilot.domain.tasks import GoalContent, PositiveInt, SourceSnapshot, TaskError, UTCDateTime

EventKind = Literal['context', 'assistant', 'tool_start', 'tool_result', 'check', 'artifact', 'state']
TERMINAL_STATUSES = frozenset({'completed', 'failed', 'blocked', 'exhausted', 'cancelled', 'interrupted'})
EVENT_KINDS = frozenset({'context', 'assistant', 'tool_start', 'tool_result', 'check', 'artifact', 'state'})


class CreateRunRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')

    expected_revision: PositiveInt
    goal_version: PositiveInt


DeliveryStatus = DeliveryState
DEFAULT_BRANCH_TEMPLATE = 'repopilot/issue-{issue_number}/run-{run_id}'
DEFAULT_COMMIT_MESSAGE_TEMPLATE = 'fix: {goal_summary} (#{issue_number})'
MAX_DELIVERY_BRANCH_BYTES = 200
MAX_DELIVERY_COMMIT_CHARACTERS = 1000
_DELIVERY_PLACEHOLDER = re.compile(r'\{(issue_number|run_id|goal_summary)\}')


def _validate_delivery_template(value: str | None) -> str | None:
    if value is None:
        return None
    if len(value) > MAX_DELIVERY_COMMIT_CHARACTERS:
        raise ValueError('交付模板过长')
    remainder = _DELIVERY_PLACEHOLDER.sub('', value)
    if '{' in remainder or '}' in remainder:
        raise ValueError('交付模板仅支持 {issue_number}、{run_id}、{goal_summary} 占位符')
    return value


def _render_delivery_template(template: str, values: dict[str, str]) -> str:
    return _DELIVERY_PLACEHOLDER.sub(lambda match: values[match.group(1)], template)


def render_delivery_templates(
    run_id: UUID, issue_number: int, goal_summary: str,
    branch_template: str | None = None, commit_message_template: str | None = None,
) -> tuple[str, str]:
    """Render and validate the exact branch and commit subject persisted for an attempt."""
    branch_template = branch_template if branch_template is not None else DEFAULT_BRANCH_TEMPLATE
    commit_template = (
        commit_message_template if commit_message_template is not None
        else DEFAULT_COMMIT_MESSAGE_TEMPLATE
    )
    # Direct repository callers receive the same safety checks as HTTP requests.
    try:
        _validate_delivery_template(branch_template)
        _validate_delivery_template(commit_template)
    except ValueError as error:
        raise TaskError(422, str(error)) from None
    values = {
        'issue_number': str(issue_number), 'run_id': str(run_id),
        'goal_summary': goal_summary,
    }
    branch = _render_delivery_template(branch_template, values)
    commit_message = _render_delivery_template(commit_template, values)
    if not branch or len(branch.encode('utf-8')) > MAX_DELIVERY_BRANCH_BYTES:
        raise TaskError(422, '修复分支名不能为空且 UTF-8 长度不能超过 200 字节')
    if (
        branch == '@' or branch.lower() == 'head'
        or branch.startswith(('/', '-')) or branch.endswith(('/', '.'))
        or '//' in branch or '..' in branch or '@{' in branch
        or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in branch)
        or any(char in '~^:?*[\\' for char in branch)
        or any(part.startswith('.') or part.lower().endswith('.lock') for part in branch.split('/'))
    ):
        raise TaskError(422, '修复分支名不符合 Git 安全格式')
    if not commit_message.strip():
        raise TaskError(422, 'Commit 信息不能为空')
    if len(commit_message) > MAX_DELIVERY_COMMIT_CHARACTERS:
        raise TaskError(422, 'Commit 信息不能超过 1000 个字符')
    if any(ord(char) < 32 or ord(char) == 127 for char in commit_message):
        raise TaskError(422, 'Commit 信息不能包含控制字符或 NUL')
    return branch, commit_message


class RunDelivery(BaseModel):
    model_config = ConfigDict(extra='forbid')

    status: DeliveryStatus
    branch: str
    commit_message: str
    commit_sha: str | None = None
    branch_url: str | None = None
    compare_url: str | None = None
    error: str | None = None
    created_at: UTCDateTime


class CreateDeliveryRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')

    branch_template: StrictStr | None = None
    commit_message_template: StrictStr | None = None

    @field_validator('branch_template', 'commit_message_template')
    @classmethod
    def validate_placeholders(cls, value: str | None) -> str | None:
        return _validate_delivery_template(value)



class RunCheck(BaseModel):
    model_config = ConfigDict(extra='forbid')

    phase: Literal['setup', 'baseline', 'final']
    command: str
    exit_code: int | None = None
    output: str
    truncated: bool = False


class RunEvent(BaseModel):
    id: int
    kind: EventKind
    payload: dict
    created_at: UTCDateTime


class RunSummary(BaseModel):
    id: UUID
    task_id: UUID
    goal_version: int
    status: RunStatus
    cancel_requested: bool
    created_at: UTCDateTime
    started_at: UTCDateTime | None = None
    finished_at: UTCDateTime | None = None
    error: str | None = None


class RunDetail(RunSummary):
    image: str
    image_id: str | None = None
    setup_command: str
    check_command: str
    report: str = ''
    patch: str = ''
    checks: list[RunCheck] = Field(default_factory=list)
    events: list[RunEvent] = Field(default_factory=list)
    delivery: RunDelivery | None = None


class RunProgress(RunSummary):
    events: list[RunEvent]
    delivery: RunDelivery | None
    has_more_events: bool


@dataclass(frozen=True)
class ClaimedRun:
    id: UUID
    task_id: UUID
    worker_token: UUID
    source_snapshot: SourceSnapshot
    goal_content: GoalContent
    image: str
