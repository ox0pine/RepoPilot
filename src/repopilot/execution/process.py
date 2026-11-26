"""One bounded child-process runner for trusted control-plane commands."""

from __future__ import annotations

import asyncio
import os
import signal
from collections.abc import Callable
from pathlib import Path


class OutputLimitExceeded(Exception):
    """A stream crossed the caller's byte budget; the process has been stopped."""


_CLEANUP_TIMEOUT = 2


async def run_command(
    args: list[str],
    *,
    timeout: float,
    limit: int,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    data: bytes | None = None,
    merge_stderr: bool = False,
    poll: Callable[[], None] | None = None,
) -> tuple[int, bytes, bytes]:
    """Run one command in its own session; never leak a process past an error.

    ``limit`` applies per collected stream, and the stderr value is empty when
    ``merge_stderr`` folded it into stdout. ``poll`` runs every 0.1s while the
    process is alive (used to bound a destination directory during a clone).
    Availability and exit-code semantics stay with the caller.
    """
    process = await asyncio.create_subprocess_exec(
        *args,
        stdin=asyncio.subprocess.PIPE if data is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT if merge_stderr else asyncio.subprocess.PIPE,
        cwd=cwd, env=env, start_new_session=True,
    )
    assert process.stdout is not None

    async def collect(stream: asyncio.StreamReader) -> bytes:
        value = bytearray()
        while chunk := await stream.read(65536):
            if len(value) + len(chunk) > limit:
                raise OutputLimitExceeded
            value.extend(chunk)
        return bytes(value)

    async def send() -> None:
        assert process.stdin is not None
        try:
            process.stdin.write(data or b'')
            await process.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            process.stdin.close()
            try:
                await process.stdin.wait_closed()
            except (BrokenPipeError, ConnectionResetError):
                pass

    stdout = asyncio.create_task(collect(process.stdout))
    stderr = None if process.stderr is None else asyncio.create_task(collect(process.stderr))
    waiter = asyncio.create_task(process.wait())
    writer = asyncio.create_task(send()) if data is not None else None
    tasks: list[asyncio.Task] = [task for task in (stdout, stderr, waiter, writer) if task is not None]
    try:
        async with asyncio.timeout(timeout):
            pending = {waiter, stdout}
            if stderr is not None:
                pending.add(stderr)
            while not waiter.done():
                done, pending = await asyncio.wait(
                    pending, timeout=0.1 if poll is not None else None,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                # A collector that stopped at its byte budget must interrupt the
                # process wait: the child may be blocked on the now-unread pipe.
                for completed in done:
                    if completed is not waiter:
                        completed.result()
                if poll is not None:
                    poll()
            await waiter
            output = await stdout
            error = b'' if stderr is None else await stderr
            if writer is not None:
                await asyncio.gather(writer, return_exceptions=True)
        assert process.returncode is not None
        return process.returncode, output, error
    except BaseException as exc:
        cleanup_failures: list[str] = []

        def cleanup_failed(stage: str, error: BaseException) -> None:
            cleanup_failures.append(f'{stage}: {type(error).__name__}: {error}')

        for task in tasks:
            task.cancel()
        # The leader may already have exited while a same-group child still
        # owns a pipe. Always signal the original group on the error path.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except (OSError, RuntimeError) as error:
            cleanup_failed('could not signal process group', error)
        try:
            async with asyncio.timeout(_CLEANUP_TIMEOUT):
                await asyncio.gather(*tasks, return_exceptions=True)
        except (OSError, RuntimeError) as error:
            cleanup_failed('could not finish task cancellation', error)

        # asyncio wakes Process.wait() only after every pipe disconnects. Keep
        # draining after cancellation, without retaining another byte, or a
        # killed writer can leave wait() pending forever (notably on macOS).
        streams = [process.stdout] if process.stderr is None else [process.stdout, process.stderr]

        async def drain(stream: asyncio.StreamReader) -> None:
            while await stream.read(65536):
                pass

        try:
            async with asyncio.timeout(_CLEANUP_TIMEOUT):
                results = await asyncio.gather(*(drain(stream) for stream in streams), return_exceptions=True)
            for result in results:
                if isinstance(result, Exception):
                    cleanup_failed('could not drain process output', result)
        except (OSError, RuntimeError) as error:
            cleanup_failed('output drain exceeded cleanup deadline', error)
        finally:
            # A writer which survived or could not be signalled must not keep
            # the final wait alive. Closing the subprocess transport closes
            # stdin/stdout/stderr without waiting for the peer.
            transport = getattr(process, '_transport', None)
            try:
                if transport is not None:
                    transport.close()
                else:
                    for stream in streams:
                        pipe_transport = getattr(stream, '_transport', None)
                        if pipe_transport is not None:
                            pipe_transport.close()
            except (OSError, RuntimeError) as error:
                cleanup_failed('could not close process channels', error)
        try:
            async with asyncio.timeout(_CLEANUP_TIMEOUT):
                await process.wait()
        except (OSError, RuntimeError) as error:
            cleanup_failed('final process wait exceeded cleanup deadline', error)
        if process.returncode is None:
            cleanup_failed('final process wait', RuntimeError('process exit was not confirmed'))
        for failure in cleanup_failures:
            exc.add_note(failure)
        raise
