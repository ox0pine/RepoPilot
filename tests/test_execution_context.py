from __future__ import annotations

import json

import pytest

from repopilot.execution.context import ExecutionContext

FIXED = [
    {'role': 'system', 'content': 'Preserve the approved goal and use actual evidence.'},
    {'role': 'user', 'content': json.dumps({
        'approved_goal': {'summary': '修复加法并保留早期根因', 'scope': ['src/early.py']},
        'source_snapshot': {'baseline_commit': 'a' * 40},
    }, ensure_ascii=False)},
]
LARGE = 12_000


def encoded(messages):
    return json.dumps(messages, ensure_ascii=False, allow_nan=False).encode('utf-8')


def call(call_id, name='read_file', arguments=None):
    if arguments is None:
        arguments = {'path': f'src/file-{call_id}.py', 'start_line': 3, 'end_line': 19}
    return {'id': call_id, 'type': 'function', 'function': {
        'name': name, 'arguments': json.dumps(arguments, ensure_ascii=False),
    }}


def tool_batch(number, name='read_file', arguments=None, result=None, *, reasoning=None):
    call_id = f'call-{number}'
    assistant = {
        'role': 'assistant', 'content': None,
        'tool_calls': [call(call_id, name, arguments)],
    }
    if reasoning is not None:
        assistant['reasoning_content'] = reasoning
    if result is None:
        result = {
            'ok': True, 'content': f'PAYLOAD-READ-{number}-' + 'x' * LARGE,
            'sha256': f'{number % 10}' * 64, 'start_line': 3, 'end_line': 19,
            'truncated': False,
        }
    return [assistant, {
        'role': 'tool', 'tool_call_id': call_id,
        'content': json.dumps(result, ensure_ascii=False),
    }]


def check_batch(number, phase='final', output='FINAL-ROOT-CAUSE: assertion failed'):
    check = {
        'phase': phase, 'command': 'python -m pytest -q', 'exit_code': 1,
        'output': output, 'truncated': False,
    }
    prefix = '固定最终检查未通过，不能完成。实际证据：' if phase == 'final' else '实际基准检查：'
    return [
        {'role': 'assistant', 'content': 'This explanatory text is not durable progress.'},
        {'role': 'user', 'content': prefix + json.dumps(check, ensure_ascii=False)},
    ]


def progress_parts(messages):
    progress = next(message for message in messages if message['role'] == 'user'
                    and message.get('content', '').startswith('执行进度（'))
    lines = progress['content'].splitlines()
    assert lines[1].startswith('已修改文件：')
    assert lines[2].startswith('失败尝试：')
    return (json.loads(lines[1].split('：', 1)[1]),
            json.loads(lines[2].split('：', 1)[1]))


def assert_valid_tool_messages(messages):
    """Validate the contiguous assistant tool_calls -> tool messages invariant."""
    index = 0
    while index < len(messages):
        message = messages[index]
        assert message['role'] != 'tool', 'orphan tool message'
        calls = message.get('tool_calls', []) if message['role'] == 'assistant' else []
        if not calls:
            index += 1
            continue
        expected = [item['id'] for item in calls]
        actual = messages[index + 1:index + 1 + len(expected)]
        assert len(actual) == len(expected)
        assert [item['role'] for item in actual] == ['tool'] * len(expected)
        assert [item['tool_call_id'] for item in actual] == expected
        index += len(expected) + 1


def without_bulk_text(value):
    if isinstance(value, dict):
        assert not {'content', 'output', 'reasoning', 'reasoning_content'} & set(value)
        for item in value.values():
            without_bulk_text(item)
    elif isinstance(value, list):
        for item in value:
            without_bulk_text(item)


def test_twenty_four_rounds_keep_early_root_cause_modifications_and_metadata():
    context = ExecutionContext(FIXED)
    context.append(tool_batch(0, 'edit_file', {
        'path': 'src/early.py', 'expected_sha256': 'a' * 64,
        'old_text': 'return a - b', 'new_text': 'return a + b',
    }, {'ok': True, 'sha256': 'b' * 64}, reasoning='EARLY PRIVATE REASONING'))
    context.append(tool_batch(1, 'shell', {'command': 'python -m pytest -q'}, {
        'ok': True, 'exit_code': 7,
        'output': 'SHELL-ROOT-CAUSE: add returned -1; PAYLOAD-FAIL-' + 'y' * LARGE,
        'truncated': True,
    }))
    context.append(check_batch(2))
    for number in range(3, 24):
        context.append(tool_batch(number))

    messages = context.messages(140_000)
    wire = encoded(messages).decode()
    assert len(encoded(messages)) <= 140_000
    assert messages[:2] == FIXED
    assert_valid_tool_messages(messages)
    assert sum(message['role'] == 'assistant' for message in messages) == 4
    assert sum(message['role'] == 'tool' for message in messages) == 4

    assert 'src/early.py' in wire
    assert 'b' * 64 in wire
    assert 'SHELL-ROOT-CAUSE: add returned -1' in wire
    assert 'FINAL-ROOT-CAUSE: assertion failed' in wire
    assert '已修改文件' in wire and '失败尝试' in wire
    assert 'EARLY PRIVATE REASONING' not in wire

    folded_message = next(message for message in messages
                          if message['role'] == 'user' and '较早批次已折叠' in message.get('content', ''))
    folded = json.loads(folded_message['content'])
    assert folded['folded'] is True
    assert '已折叠' in folded['notice']
    without_bulk_text(folded['batches'])
    assert len(encoded(folded)) < 20_000
    assert 'PAYLOAD-READ-3-' + 'x' * LARGE not in folded_message['content']
    assert 'PAYLOAD-FAIL-' + 'y' * LARGE not in folded_message['content']

    early_read = next(item for item in folded['batches'] if item['round'] == 4)
    assert early_read['tools'][0]['path'] == 'src/file-call-3.py'
    assert early_read['tools'][0]['start_line'] == 3
    assert early_read['tools'][0]['result']['end_line'] == 19
    assert early_read['tools'][0]['result']['sha256'] == '3' * 64
    shell = next(item for item in folded['batches'] if item['round'] == 2)
    assert shell['tools'][0]['result']['exit_code'] == 7
    assert shell['tools'][0]['result']['truncated'] is True
    assert len(shell['tools'][0]['result']['error'].encode()) <= 384


def test_recent_limit_preserves_multiple_tool_associations_as_whole_batches():
    context = ExecutionContext(FIXED)
    for number in range(8):
        first = call(f'{number}-a', arguments={'path': f'src/{number}-a.py'})
        second = call(f'{number}-b', 'search', {'path': 'src', 'query': 'needle'})
        context.append([
            {'role': 'assistant', 'content': None, 'tool_calls': [first, second]},
            {'role': 'tool', 'tool_call_id': first['id'], 'content': json.dumps({
                'ok': True, 'content': 'source', 'sha256': 'a' * 64,
            })},
            {'role': 'tool', 'tool_call_id': second['id'], 'content': json.dumps({
                'ok': True, 'matches': [
                    {'path': f'src/{number}.py', 'line': 11, 'content': 'needle'},
                ], 'truncated': False,
            })},
        ])

    messages = context.messages(100_000)
    assert_valid_tool_messages(messages)
    assert sum(message['role'] == 'assistant' for message in messages) == 4
    assert sum(message['role'] == 'tool' for message in messages) == 8
    folded = json.loads(next(message['content'] for message in messages
                             if message['role'] == 'user' and '较早批次已折叠' in message.get('content', '')))
    without_bulk_text(folded['batches'])
    search = next(item for item in folded['batches'] if item['round'] == 1)['tools'][1]
    assert search['result']['matches'] == [{'path': 'src/0.py', 'line': 11}]


def test_arbitrary_tighter_budgets_never_exceed_limit_or_truncate_fixed_goal():
    context = ExecutionContext(FIXED)
    context.append(check_batch(0, 'baseline', 'BASELINE-ROOT-CAUSE: expected 5, got -1'))
    for number in range(1, 13):
        context.append(tool_batch(number))

    generous = 100_000
    assert len(encoded(context.messages(generous))) <= generous
    fixed_size = len(encoded(FIXED))

    def fits(budget):
        try:
            context.messages(budget)
        except ValueError:
            return False
        return True

    low, high = fixed_size - 1, generous
    while high - low > 1:
        middle = (low + high) // 2
        if fits(middle):
            high = middle
        else:
            low = middle
    minimum = high
    budgets = sorted({minimum, minimum + 1, generous, *(
        minimum + (generous - minimum) * step // 32 for step in range(33)
    )})

    previous_recent = 0
    for budget in budgets:
        messages = context.messages(budget)
        assert len(encoded(messages)) <= budget
        assert messages[:2] == FIXED
        assert messages[1]['content'] == FIXED[1]['content']
        assert 'BASELINE-ROOT-CAUSE' in encoded(messages).decode()
        assert_valid_tool_messages(messages)
        recent = sum(message['role'] == 'assistant' and bool(message.get('tool_calls'))
                     for message in messages)
        assert previous_recent <= recent <= 4
        previous_recent = recent

    with pytest.raises(ValueError):
        context.messages(minimum - 1)
    with pytest.raises(ValueError):
        context.messages(fixed_size - 1)
    assert ExecutionContext(FIXED).messages(fixed_size) == FIXED


def test_progress_deduplicates_mutation_types_and_failures_without_reasoning():
    context = ExecutionContext(FIXED)
    mutations = [
        ('edit_file', {'path': 'src/a.py'}, {'ok': True, 'sha256': 'a' * 64}),
        ('edit_file', {'path': 'src/a.py'}, {'ok': True, 'sha256': 'b' * 64}),
        ('write_file', {'path': 'src/b.py'}, {'ok': True, 'sha256': 'c' * 64}),
        ('apply_workspace_edit', {'plan_id': 'plan-1'}, {'ok': True, 'applied': True, 'files': [
            {'path': 'src/c.py', 'sha256': 'd' * 64},
            {'path': 'src/d.py', 'sha256': None},
        ]}),
        ('delete_file', {'path': 'src/e.py'}, {'ok': True, 'deleted': True}),
    ]
    for number, (name, arguments, result) in enumerate(mutations):
        context.append(tool_batch(number, name, arguments, result,
                                  reasoning=f'NEVER-RECORD-REASONING-{number}'))
    failure = {'ok': True, 'exit_code': 2, 'output': 'same assertion', 'truncated': False}
    context.append(tool_batch(5, 'shell', {'command': 'pytest'}, failure))
    context.append(tool_batch(6, 'shell', {'command': 'pytest'}, failure))
    context.append(check_batch(7))
    context.append(check_batch(8))
    for number in range(9, 14):
        context.append(tool_batch(number))

    messages = context.messages(100_000)
    modified, failures = progress_parts(messages)
    assert {item['path'] for item in modified} == {
        'src/a.py', 'src/b.py', 'src/c.py', 'src/d.py', 'src/e.py',
    }
    assert next(item for item in modified if item['path'] == 'src/a.py')['sha256'] == 'b' * 64
    assert sum(item.get('tool') == 'shell' for item in failures) == 1
    assert sum(item.get('check') == 'final' for item in failures) == 1
    wire = encoded(messages).decode()
    assert 'NEVER-RECORD-REASONING' not in wire


def test_progress_collections_remain_bounded():
    context = ExecutionContext(FIXED)
    for number in range(70):
        context.append(tool_batch(number, 'write_file', {'path': f'src/file-{number}.py'},
                                  {'ok': True, 'sha256': 'a' * 64}))
    for number in range(70, 110):
        context.append(tool_batch(number, 'shell', {'command': f'check-{number}'}, {
            'ok': False, 'error': f'failure-{number}',
        }))

    messages = context.messages(200_000)
    modified, failures = progress_parts(messages)
    assert len(modified) <= 64
    assert len(failures) <= 32
    assert_valid_tool_messages(messages)
