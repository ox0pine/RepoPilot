from __future__ import annotations

import json
from copy import deepcopy
from typing import Any

MAX_RECENT_BATCHES = 4
MAX_MODIFIED_FILES = 64
MAX_FAILED_ATTEMPTS = 32
MAX_PATH_BYTES = 256
MAX_ERROR_BYTES = 384
MAX_COMMAND_BYTES = 256
MAX_METADATA_ITEMS = 16

_DROP_METADATA = {
    'arguments', 'command', 'content', 'new_text', 'old_text', 'output',
    'reasoning', 'reasoning_content',
}
_STRING_METADATA = {
    'code', 'cwd', 'error', 'expected_sha256', 'message', 'new_path', 'old_path',
    'path', 'plan_id', 'project', 'root', 'sha256', 'status',
}
_NUMBER_METADATA = {
    'character', 'column', 'end_column', 'end_line', 'exit_code', 'line',
    'severity', 'start_column', 'start_line',
}
_BOOL_METADATA = {'applied', 'deleted', 'ok', 'timed_out', 'truncated'}
_MUTATION_MARKERS = ('edit', 'write', 'apply', 'delete')


def _encoded(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, allow_nan=False).encode('utf-8')


def _compact(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':'))


def _clip(text: str, limit: int) -> str:
    """Bound UTF-8 text while retaining both the cause and its final evidence."""
    raw = text.encode('utf-8')
    if len(raw) <= limit:
        return text
    if limit <= 3:
        return raw[:limit].decode('utf-8', errors='ignore')
    remaining = limit - 3  # U+2026 occupies three UTF-8 bytes.
    head_size = (remaining + 1) // 2
    tail_size = remaining // 2
    head = raw[:head_size].decode('utf-8', errors='ignore')
    tail = raw[-tail_size:].decode('utf-8', errors='ignore') if tail_size else ''
    return head + '…' + tail


def _metadata(value: object, *, depth: int = 0) -> object:
    """Recursively retain verifiable locations and outcomes, never bulk text."""
    if depth > 5:
        return {}
    if isinstance(value, list):
        items = [_metadata(item, depth=depth + 1) for item in value[:MAX_METADATA_ITEMS]]
        items = [item for item in items if item not in ({}, [])]
        if len(value) > MAX_METADATA_ITEMS:
            return {'items': items, 'omitted': len(value) - MAX_METADATA_ITEMS}
        return items
    if not isinstance(value, dict):
        return {}

    result: dict[str, object] = {}
    for key, item in value.items():
        if key in _DROP_METADATA:
            continue
        if key in _BOOL_METADATA:
            if type(item) is bool:
                result[key] = item
        elif key in _NUMBER_METADATA:
            if type(item) is int or (key == 'exit_code' and item is None):
                result[key] = item
        elif key in _STRING_METADATA:
            if isinstance(item, str):
                limit = MAX_ERROR_BYTES if key in {'error', 'message'} else MAX_PATH_BYTES
                result[key] = _clip(item, limit)
            elif key == 'sha256' and item is None:
                result[key] = None
        elif isinstance(item, (dict, list)):
            nested = _metadata(item, depth=depth + 1)
            if nested not in ({}, []):
                result[key] = nested
        if len(result) >= 32:
            result['omitted'] = len(value) - 32
            break
    return result


def _arguments(raw: object) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str):
        return {}
    try:
        value = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}


def _tool_result(message: dict | None) -> dict[str, Any]:
    if message is None:
        return {'ok': False, 'error': '工具结果缺失'}
    content = message.get('content')
    if not isinstance(content, str):
        return {'ok': False, 'error': '工具结果格式无效'}
    try:
        value = json.loads(content)
    except json.JSONDecodeError:
        return {'ok': False, 'error': _clip(content, MAX_ERROR_BYTES)}
    if isinstance(value, dict):
        return value
    return {'ok': False, 'error': '工具结果不是对象'}


def _argument_facts(arguments: dict[str, Any]) -> dict[str, object]:
    facts = _metadata(arguments)
    if not isinstance(facts, dict):
        facts = {}
    if isinstance(arguments.get('command'), str):
        facts['command'] = _clip(arguments['command'], MAX_COMMAND_BYTES)
    return facts


def _failed(name: str, result: dict[str, Any]) -> bool:
    return result.get('ok') is False or (
        name == 'shell' and result.get('exit_code') not in (0, None)
    )


def _result_facts(name: str, result: dict[str, Any]) -> dict[str, object]:
    facts = _metadata(result)
    if not isinstance(facts, dict):
        facts = {}
    if _failed(name, result) and 'error' not in facts:
        for key in ('error', 'message', 'output'):
            if isinstance(result.get(key), str):
                facts['error'] = _clip(result[key], MAX_ERROR_BYTES)
                break
    return facts


def _mutation(name: str, result: dict[str, Any]) -> bool:
    return (
        result.get('ok') is True
        and result.get('applied', True) is not False
        and any(marker in name for marker in _MUTATION_MARKERS)
    )


def _result_files(value: object, *, depth: int = 0) -> list[tuple[str, object, bool]]:
    """Return (path, sha256, has_sha256), including apply/delete file lists."""
    if depth > 5:
        return []
    if isinstance(value, list):
        return [entry for item in value for entry in _result_files(item, depth=depth + 1)]
    if not isinstance(value, dict):
        return []
    files: list[tuple[str, object, bool]] = []
    path = value.get('path')
    if isinstance(path, str):
        files.append((_clip(path, MAX_PATH_BYTES), value.get('sha256'), 'sha256' in value))
    for key, item in value.items():
        if key not in _DROP_METADATA and isinstance(item, (dict, list)):
            files.extend(_result_files(item, depth=depth + 1))
    return files


def _check_evidence(content: str) -> dict[str, Any] | None:
    markers = ('实际证据：', '实际基准检查：')
    for marker in markers:
        if marker not in content:
            continue
        candidate = content.split(marker, 1)[1].lstrip()
        try:
            value, _ = json.JSONDecoder().raw_decode(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict) and 'exit_code' in value:
            return value
    return None


def _check_facts(check: dict[str, Any]) -> dict[str, object]:
    facts: dict[str, object] = {}
    if isinstance(check.get('phase'), str):
        facts['phase'] = _clip(check['phase'], 32)
    if isinstance(check.get('command'), str):
        facts['command'] = _clip(check['command'], MAX_COMMAND_BYTES)
    if type(check.get('exit_code')) is int or check.get('exit_code') is None:
        facts['exit_code'] = check['exit_code']
    if type(check.get('truncated')) is bool:
        facts['truncated'] = check['truncated']
    if check.get('exit_code') != 0 and isinstance(check.get('output'), str):
        facts['error'] = _clip(check['output'], MAX_ERROR_BYTES)
    return facts


def _selection(items: list[dict[str, object]], limit: int) -> list[dict[str, object]]:
    """Bound progress without discarding either the earliest or latest evidence."""
    if len(items) <= limit:
        return items
    head = (limit + 1) // 2
    tail = limit - head
    selected = items[:head] + [{'omitted': len(items) - limit}]
    return selected + (items[-tail:] if tail else [])


def _tighten(value: object, *, depth: int = 0) -> object:
    if isinstance(value, str):
        return _clip(value, 128)
    if isinstance(value, list):
        limit = 4 if depth else 8
        items = [_tighten(item, depth=depth + 1) for item in value[:limit]]
        if len(value) > limit:
            items.append({'omitted': len(value) - limit})
        return items
    if isinstance(value, dict):
        return {key: _tighten(item, depth=depth + 1) for key, item in value.items()}
    return value


def _minimal_batch(summary: dict[str, object]) -> dict[str, object]:
    result: dict[str, object] = {'round': summary['round']}
    tools = summary.get('tools')
    if isinstance(tools, list):
        compact_tools = []
        for tool in tools[:4]:
            if not isinstance(tool, dict):
                continue
            item: dict[str, object] = {}
            for key in ('name', 'path', 'start_line', 'end_line'):
                if key in tool:
                    item[key] = tool[key]
            facts = tool.get('result')
            if isinstance(facts, dict):
                for key in ('ok', 'exit_code', 'sha256', 'truncated', 'error'):
                    if key in facts:
                        item[key] = _clip(facts[key], 96) if isinstance(facts[key], str) else facts[key]
            compact_tools.append(item)
        result['tools'] = compact_tools
        if len(tools) > 4:
            result['omitted_tools'] = len(tools) - 4
    check = summary.get('check')
    if isinstance(check, dict):
        result['check'] = {
            key: (_clip(value, 96) if isinstance(value, str) else value)
            for key, value in check.items() if key in {'phase', 'exit_code', 'truncated', 'error'}
        }
    return result


class ExecutionContext:
    """Persistent execution facts with whole-batch recent OpenAI message history."""

    def __init__(self, fixed_messages: list[dict]):
        self._fixed = deepcopy(fixed_messages)
        self._batches: list[list[dict]] = []
        self._summaries: list[dict[str, object]] = []
        self._modified: dict[str, dict[str, object]] = {}
        self._failures: dict[str, dict[str, object]] = {}

    def _remember_modified(self, path: str, name: str, sha256: object, has_sha256: bool) -> None:
        previous = self._modified.get(path, {})
        item: dict[str, object] = {'path': path, 'operation': name}
        if has_sha256:
            item['sha256'] = sha256
        elif 'sha256' in previous:
            item['sha256'] = previous['sha256']
        self._modified[path] = item
        if len(self._modified) > MAX_MODIFIED_FILES:
            self._modified.pop(next(iter(self._modified)))

    def _remember_failure(self, item: dict[str, object]) -> None:
        key = json.dumps(item, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(',', ':'))
        if key in self._failures:
            return
        self._failures[key] = item
        if len(self._failures) > MAX_FAILED_ATTEMPTS:
            self._failures.pop(next(iter(self._failures)))

    def _record_tool(self, call: dict, tool_message: dict | None) -> dict[str, object]:
        function = call.get('function') if isinstance(call.get('function'), dict) else {}
        name = function.get('name') if isinstance(function.get('name'), str) else 'unknown'
        arguments = _arguments(function.get('arguments'))
        result = _tool_result(tool_message)
        argument_facts = _argument_facts(arguments)
        result_facts = _result_facts(name, result)

        if _mutation(name, result):
            files = _result_files(result)
            if isinstance(arguments.get('path'), str):
                files.append((_clip(arguments['path'], MAX_PATH_BYTES), result.get('sha256'), 'sha256' in result))
            seen: set[str] = set()
            for path, digest, has_digest in files:
                if path not in seen:
                    self._remember_modified(path, name, digest, has_digest)
                    seen.add(path)
        if _failed(name, result):
            failure: dict[str, object] = {'tool': name, **argument_facts}
            for key in ('ok', 'exit_code', 'truncated', 'status', 'error'):
                if key in result_facts:
                    failure[key] = result_facts[key]
            self._remember_failure(failure)
        return {'name': name, **argument_facts, 'result': result_facts}

    def append(self, batch: list[dict]) -> None:
        """Append one indivisible assistant/tool or assistant/user round."""
        stored = deepcopy(batch)
        self._batches.append(stored)
        summary: dict[str, object] = {'round': len(self._batches)}
        assistant = next((message for message in stored if message.get('role') == 'assistant'), {})
        raw_calls = assistant.get('tool_calls')
        calls = raw_calls if isinstance(raw_calls, list) else []
        tool_messages = {
            message.get('tool_call_id'): message
            for message in stored
            if message.get('role') == 'tool' and isinstance(message.get('tool_call_id'), str)
        }
        tools = [self._record_tool(call, tool_messages.get(call.get('id')))
                 for call in calls if isinstance(call, dict)]
        if tools:
            summary['tools'] = tools

        for message in stored:
            if message.get('role') != 'user' or not isinstance(message.get('content'), str):
                continue
            check = _check_evidence(message['content'])
            if check is None:
                continue
            facts = _check_facts(check)
            summary['check'] = facts
            if check.get('exit_code') != 0:
                self._remember_failure({'check': facts.get('phase', 'final'), **facts})
        self._summaries.append(summary)

    def _progress(self, mode: int) -> list[dict]:
        if not self._modified and not self._failures:
            return []
        modified = list(self._modified.values())
        failures = list(self._failures.values())
        if mode == 1:
            modified = _selection(modified, 16)
            failures = _selection(failures, 16)
            failures = [_tighten(item) for item in failures]
        elif mode == 2:
            modified = [
                {'path': item['path']} if 'path' in item else item
                for item in _selection(modified, 8)
            ]
            compact_failures = []
            for item in _selection(failures, 8):
                compact_failures.append({
                    key: (_clip(value, 64) if isinstance(value, str) else value)
                    for key, value in item.items()
                    if key in {'tool', 'check', 'path', 'exit_code', 'error', 'omitted'}
                })
            failures = compact_failures
        content = (
            '执行进度（自动维护、去重且有界，不记录 reasoning）。\n'
            '已修改文件：' + _compact(modified) + '\n'
            '失败尝试：' + _compact(failures)
        )
        return [{'role': 'user', 'content': content}]

    @staticmethod
    def _folded(summaries: list[dict[str, object]], mode: int) -> list[dict]:
        if not summaries:
            return []
        if mode == 0:
            batches: object = summaries
        elif mode == 1:
            batches = _tighten(summaries)
        elif mode == 2:
            batches = [_minimal_batch(summary) for summary in summaries]
        else:
            counts: dict[str, int] = {}
            for summary in summaries:
                tools = summary.get('tools')
                if isinstance(tools, list):
                    for tool in tools:
                        if isinstance(tool, dict) and isinstance(tool.get('name'), str):
                            counts[tool['name']] = counts.get(tool['name'], 0) + 1
                if 'check' in summary:
                    counts['check'] = counts.get('check', 0) + 1
            batches = {'batch_count': len(summaries), 'event_counts': counts}
        content = _compact({
            'folded': True,
            'notice': '较早批次已折叠；仅保留有界的可验证元数据，原始 content/output 与 reasoning 已删除。',
            'batches': batches,
        })
        return [{'role': 'user', 'content': content}]

    def _candidate(self, keep: int, summary_mode: int, progress_mode: int) -> list[dict]:
        folded_count = len(self._batches) - keep
        messages = list(self._fixed)
        messages.extend(self._progress(progress_mode))
        messages.extend(self._folded(self._summaries[:folded_count], summary_mode))
        if keep:
            for batch in self._batches[-keep:]:
                messages.extend(batch)
        return messages

    def messages(self, max_bytes: int) -> list[dict]:
        """Return messages whose actual repository-standard JSON encoding fits max_bytes."""
        if len(_encoded(self._fixed)) > max_bytes:
            raise ValueError('固定 system/Goal 消息超过最小上下文预算')
        if not self._batches:
            return list(self._fixed)

        # Recency is reduced first. Only whole batches are removed, so a tool
        # message can never be separated from its assistant tool_call.
        for keep in range(min(MAX_RECENT_BATCHES, len(self._batches)), -1, -1):
            candidate = self._candidate(keep, 0, 0)
            if len(_encoded(candidate)) <= max_bytes:
                return candidate

        # Once no full batch fits, tighten folded facts and finally progress.
        for summary_mode in (1, 2, 3):
            candidate = self._candidate(0, summary_mode, 0)
            if len(_encoded(candidate)) <= max_bytes:
                return candidate
        for progress_mode in (1, 2):
            candidate = self._candidate(0, 3, progress_mode)
            if len(_encoded(candidate)) <= max_bytes:
                return candidate
        raise ValueError('固定消息与最小折叠进度超过上下文预算')
