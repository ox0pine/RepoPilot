from __future__ import annotations

import asyncio
import signal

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
