from __future__ import annotations

import asyncio
import os
import signal
import sys
from pathlib import Path

import pytest

from repopilot.execution import process as process_module
from repopilot.execution.process import OutputLimitExceeded, run_command


class BlockedProcess:
    def __init__(self) -> None:
        self.pid = 12345
        self.returncode: int | None = None
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        self.exited = asyncio.Event()
        self.stdout.feed_data(b'x' * 2048)
        self.stderr.feed_eof()

    async def wait(self) -> int:
        await self.exited.wait()
        while not self.stdout.at_eof() or not self.stderr.at_eof():
            await asyncio.sleep(0)
        assert self.returncode is not None
        return self.returncode


async def test_output_limit_does_not_wait_for_blocked_process_exit(monkeypatch) -> None:
    process = BlockedProcess()

    async def create_process(*_args, **_kwargs) -> BlockedProcess:
        return process

    killed: list[tuple[int, signal.Signals]] = []

    def killpg(pid: int, sig: signal.Signals) -> None:
        killed.append((pid, sig))
        process.stdout.feed_data(b'y' * 2048)
        process.stdout.feed_eof()
        process.returncode = -sig
        process.exited.set()

    monkeypatch.setattr(process_module.asyncio, 'create_subprocess_exec', create_process)
    monkeypatch.setattr(process_module.os, 'killpg', killpg)

    with pytest.raises(OutputLimitExceeded):
        await asyncio.wait_for(
            run_command(['bounded-command'], timeout=30, limit=1024), timeout=1,
        )

    assert killed == [(process.pid, signal.SIGKILL)]


async def test_cleanup_deadline_closes_channels_and_preserves_original_error(monkeypatch) -> None:
    process = BlockedProcess()
    process.returncode = 0
    process.exited.set()

    class PipeTransport:
        closed = False

        def close(self) -> None:
            self.closed = True
            process.stdout.feed_eof()

    transport = PipeTransport()
    process.stdout._transport = transport

    async def create_process(*_args, **_kwargs) -> BlockedProcess:
        return process

    monkeypatch.setattr(process_module.asyncio, 'create_subprocess_exec', create_process)
    monkeypatch.setattr(process_module, '_CLEANUP_TIMEOUT', .05)
    monkeypatch.setattr(process_module.os, 'killpg', lambda *_args: None)
    task = asyncio.create_task(run_command(['stuck-cleanup'], timeout=30, limit=1024))
    try:
        done, _ = await asyncio.wait({task}, timeout=1)
        completed = task in done
    finally:
        if not task.done():
            # Release the un-fixed implementation without awaiting it while it
            # is stuck in its unbounded drain.
            transport.close()
            await asyncio.wait({task}, timeout=1)
        if task.done() and not task.cancelled():
            exception = task.exception()
    assert completed, 'cleanup drain did not have an independent bound'
    assert isinstance(exception, OutputLimitExceeded)
    assert transport.closed
    assert any('output drain exceeded cleanup deadline' in note for note in exception.__notes__)


def _process_running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:
        state = Path(f'/proc/{pid}/stat').read_text().rsplit(') ', 1)[1][0]
    except FileNotFoundError:
        return not Path('/proc').exists()
    return state != 'Z'


async def _assert_process_stopped(pid: int) -> None:
    async with asyncio.timeout(2):
        while _process_running(pid):
            await asyncio.sleep(.01)


@pytest.mark.parametrize('mode,command_timeout,expected', [
    ('idle', .1, TimeoutError),
    ('output', 30, OutputLimitExceeded),
])
async def test_exited_leader_still_cleans_pipe_holding_process_group(
    monkeypatch, tmp_path, mode, command_timeout, expected,
) -> None:
    pid_file = tmp_path / 'child.pid'
    child = {
        'idle': 'import time; time.sleep(60)',
        'output': 'import os\nwhile True: os.write(1, b"x" * 65536)',
    }[mode]
    leader = (
        'import pathlib,subprocess,sys;'
        'child=subprocess.Popen([sys.executable,"-c",sys.argv[2]]);'
        'pathlib.Path(sys.argv[1]).write_text(str(child.pid))'
    )
    real_create = process_module.asyncio.create_subprocess_exec
    processes = []

    async def create_process(*args, **kwargs):
        process = await real_create(*args, **kwargs)
        processes.append(process)
        # Make the original bug deterministic: collection starts only once the
        # leader has exited and its child exclusively owns both pipe writers.
        while process.returncode is None or not pid_file.exists():
            await asyncio.sleep(.001)
        return process

    monkeypatch.setattr(process_module.asyncio, 'create_subprocess_exec', create_process)
    task = asyncio.create_task(run_command(
        [sys.executable, '-c', leader, str(pid_file), child],
        timeout=command_timeout, limit=1024,
    ))
    completed = False
    try:
        done, _ = await asyncio.wait({task}, timeout=3)
        completed = task in done
        if completed:
            with pytest.raises(expected):
                task.result()
    finally:
        if not task.done() and processes:
            # The un-fixed implementation waits here forever. Clean it up
            # manually so this regression fails instead of hanging the suite.
            try:
                os.killpg(processes[0].pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            transport = getattr(processes[0], '_transport', None)
            if transport is not None:
                transport.close()
            await asyncio.wait({task}, timeout=2)
        if task.done() and not task.cancelled():
            task.exception()
    assert completed, 'run_command did not return within its independent cleanup bound'
    assert processes[0].returncode is not None
    await _assert_process_stopped(int(pid_file.read_text()))
