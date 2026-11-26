from __future__ import annotations

import ast
import asyncio
import gzip
import hashlib
import io
import json
import os
import shutil
import signal
import tarfile
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from uuid import UUID

from repopilot.domain.tasks import SourceSnapshot
from repopilot.execution.git import (
    GitAuthStrategy,
    GitHubGitCredentials,
    GitOperationError,
    base_git_environment,
    clone_fixed_commit,
)
from repopilot.execution.paths import relative_path
from repopilot.execution.process import OutputLimitExceeded, run_command
from repopilot.repo_policy import IGNORED_DIRECTORIES

MAX_EXPANDED = 200 * 1024 * 1024
MAX_MEMBERS = 20_000
MAX_PATCH = 8 * 1024 * 1024
MAX_HELPER_REQUEST = 128 * 1024 * 1024
MAX_HELPER_RESPONSE = 8 * 1024 * 1024
HELPER_SHUTDOWN_TIMEOUT = 2


def _container_program() -> str:
    """Bundle only controller-owned code for Python's isolated container command."""
    helper = ast.parse(Path(__file__).with_name('container_helper.py').read_text())
    environment = ast.parse(Path(__file__).with_name('environment.py').read_text())
    entrypoint = helper.body.pop()
    if not isinstance(entrypoint, ast.If):
        raise TypeError('Trusted container helper entry point is missing')
    environment.body = [
        node for node in environment.body
        if not (isinstance(node, ast.ImportFrom) and node.module == '__future__')
    ]
    helper.body.extend(environment.body)
    helper.body.append(entrypoint)
    return ast.unparse(helper)


class WorkspaceError(Exception):
    def __init__(self, message: str, *, blocked: bool = False) -> None:
        super().__init__(message)
        self.blocked = blocked


class ToolError(WorkspaceError):
    pass


@dataclass(frozen=True)
class CommandResult:
    exit_code: int | None
    output: str
    truncated: bool


async def _process(args: list[str], *, data: bytes | None = None, timeout: float = 60,
                   limit: int = 1024 * 1024, cwd: Path | None = None,
                   env: dict[str, str] | None = None) -> tuple[int, bytes, bytes]:
    try:
        return await run_command(args, data=data, timeout=timeout, limit=limit, cwd=cwd, env=env)
    except OutputLimitExceeded:
        raise WorkspaceError('执行输出超过安全上限') from None
    except OSError:
        raise WorkspaceError('执行环境缺少所需命令') from None


class _ArchiveReader:
    def __init__(self, data: bytes) -> None:
        raw = io.BytesIO(data)
        self.stream = gzip.GzipFile(fileobj=raw) if data.startswith(b'\x1f\x8b') else raw
        self.remaining = MAX_EXPANDED + MAX_MEMBERS * 2048

    def read(self, size: int = -1) -> bytes:
        if size < 0:
            size = self.remaining + 1
        result = self.stream.read(min(size, self.remaining + 1))
        self.remaining -= len(result)
        if self.remaining < 0:
            raise WorkspaceError('源码归档展开超过安全上限')
        return result


def extract_archive(data: bytes, destination: Path, *, strip_root: bool) -> None:
    """Validate the entire member set before creating any files; never use extractall."""
    try:
        with tarfile.open(fileobj=_ArchiveReader(data), mode='r|') as archive:
            members = []
            names: set[tuple[str, ...]] = set()
            roots: set[str] = set()
            total = 0
            for index, member in enumerate(archive):
                if index >= MAX_MEMBERS:
                    raise WorkspaceError('源码归档成员超过安全上限')
                name = member.name
                if not strip_root and name in ('.', './') and member.isdir():
                    continue
                name = name.removeprefix('./')
                parts = tuple(name.rstrip('/').split('/'))
                if name.startswith('/') or not parts or any(p in ('', '.', '..', '.git') for p in parts):
                    raise WorkspaceError('源码归档包含不安全路径')
                if parts in names or not (member.isdir() or member.isreg()):
                    raise WorkspaceError('源码归档包含重复路径、链接或特殊文件')
                names.add(parts)
                roots.add(parts[0])
                total += member.size
                if member.size < 0 or total > MAX_EXPANDED:
                    raise WorkspaceError('源码展开超过安全上限')
                members.append((member, parts))
            if strip_root and (len(roots) != 1 or any(len(p) == 1 and not m.isdir() for m, p in members)):
                raise WorkspaceError('源码归档必须具有唯一根目录')
            relative = [(m, p[1:] if strip_root else p) for m, p in members]
            files = {p for m, p in relative if m.isreg()}
            if any(p[:i] in files for _, p in relative for i in range(1, len(p))):
                raise WorkspaceError('源码归档路径类型冲突')
            if destination.is_symlink() or (destination.exists() and any(destination.iterdir())):
                raise WorkspaceError('源码展开目录必须为空且不是链接')
            destination.mkdir(parents=True, exist_ok=True)
        paths = {m.name: p for m, p in relative}
        with tarfile.open(fileobj=_ArchiveReader(data), mode='r|') as archive:
            for member in archive:
                parts = paths.get(member.name)
                if not parts:
                    continue
                target = destination.joinpath(*parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                if member.isdir():
                    target.mkdir(exist_ok=True)
                else:
                    stream = archive.extractfile(member)
                    if stream is None:
                        raise WorkspaceError('源码归档文件无法读取')
                    with stream, target.open('xb') as output:
                        shutil.copyfileobj(stream, output, 65536)
                    target.chmod(0o755 if member.mode & 0o111 else 0o644)
    except (tarfile.TarError, OSError, EOFError, ValueError):
        raise WorkspaceError('源码归档无效或无法安全展开') from None




def _patch_paths(patch: str) -> str:
    def normalize(value: str) -> str:
        offset = 1 if value.startswith('"') else 0
        if value[offset:offset + 4] not in {'a/a/', 'a/b/', 'b/a/', 'b/b/'}:
            raise WorkspaceError('Patch 路径无法安全规范化')
        return value[:offset + 2] + value[offset + 4:]

    result = []
    header = False
    for line in patch.splitlines(keepends=True):
        if line.startswith('diff --git '):
            header = True
            body = line[len('diff --git '):].rstrip('\n')
            # With rename detection disabled, both tokens carry the same filename
            # and equal-length prefixes, even for spaces and Git C-quoted paths.
            middle = len(body) // 2
            if len(body) % 2 != 1 or body[middle] != ' ':
                raise WorkspaceError('Patch 文件头无法安全规范化')
            line = f'diff --git {normalize(body[:middle])} {normalize(body[middle + 1:])}\n'
        elif header and line.startswith(('--- ', '+++ ')) and line[4:].rstrip('\n') != '/dev/null':
            line = line[:4] + normalize(line[4:])
        elif line.startswith(('@@ ', 'GIT binary patch')):
            header = False
        result.append(line)
    return ''.join(result)


async def generate_patch(baseline: Path, final: Path) -> str:
    """Only trusted host Git sees data; repository configuration/hooks are never used."""
    with tempfile.TemporaryDirectory(prefix='repopilot-diff-') as temporary:
        root = Path(temporary)
        before, after = root / 'a', root / 'b'
        shutil.copytree(baseline, before, ignore=shutil.ignore_patterns('.git'))
        shutil.copytree(final, after)
        tracked = {p.relative_to(before).as_posix() for p in before.rglob('*') if p.is_file()}
        candidates = [p.relative_to(after).as_posix() for p in after.rglob('*') if p.is_file() and p.relative_to(after).as_posix() not in tracked]
        ignore = root / 'ignore'
        ignore.mkdir()
        for rules in before.rglob('.gitignore'):
            if rules.is_file():
                destination = ignore / rules.relative_to(before)
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(rules, destination)
        env = base_git_environment(root)
        rc, _, _ = await _process(['git', 'init', '--quiet', str(ignore)], env=env)
        if rc:
            raise WorkspaceError('无法准备可信差异环境')
        ignored: set[str] = set()
        if candidates:
            rc, out, _ = await _process(['git', '-C', str(ignore), 'check-ignore', '--no-index', '-z', '--stdin'],
                                         data=('\0'.join(candidates) + '\0').encode(), env=env, limit=MAX_EXPANDED)
            if rc not in (0, 1):
                raise WorkspaceError('无法读取基准忽略规则')
            ignored = {v.decode() for v in out.split(b'\0') if v}
        for name in candidates:
            if name in ignored or any(part in IGNORED_DIRECTORIES for part in PurePosixPath(name).parts):
                (after / name).unlink()
        try:
            rc, out, _ = await _process(['git', '-c', 'core.attributesFile=/dev/null', '-c', 'core.fileMode=true',
                                        'diff', '--no-index', '--binary', '--no-ext-diff', '--no-textconv', '--no-renames',
                                        '--src-prefix=a/', '--dst-prefix=b/', '--', 'a', 'b'], cwd=root, env=env, limit=MAX_PATCH)
        except WorkspaceError as exc:
            if str(exc) == '执行输出超过安全上限':
                raise WorkspaceError('成果超过保存上限，未生成完整Patch') from None
            raise
        if rc not in (0, 1):
            raise WorkspaceError('无法生成完整 Patch')
        try:
            return _patch_paths(out.decode('utf-8'))
        except UnicodeError:
            raise WorkspaceError('Patch 路径无法安全编码') from None


class Workspace:
    def __init__(self, run_id: UUID) -> None:
        self.run_id = UUID(str(run_id))
        self.container_name = f'repopilot-run-{self.run_id}'
        self.prepared = False
        self._frozen = False
        self._captured = False
        self._temporary: tempfile.TemporaryDirectory | None = None
        self.baseline: Path | None = None
        self.final: Path | None = None
        self._lock = asyncio.Lock()
        self._helper_lock = asyncio.Lock()
        self._helper_process: asyncio.subprocess.Process | None = None
        self._helper_started = False
        self._lsp_manager = None
        self._environment: dict = {'projects': [], 'ready': True}

    async def _docker(self, *args: str, **kwargs) -> tuple[int, bytes, bytes]:
        return await _process(['docker', *args], **kwargs)

    async def prepare(self, *, source: SourceSnapshot, github_credentials: GitHubGitCredentials,
                      git_auth_strategy: GitAuthStrategy, image: str) -> str:
        if self.prepared or self._temporary is not None:
            raise WorkspaceError('Workspace has already been prepared')
        rc, out, _ = await self._docker('image', 'inspect', '--format', '{{json .}}', '--', image, limit=1024 * 1024)
        if rc:
            raise WorkspaceError('执行镜像不存在，请先准备环境', blocked=True)
        try:
            inspected = json.loads(out)
            image_id = inspected['Id']
            if inspected.get('Config', {}).get('Volumes'):
                raise WorkspaceError('执行镜像声明了额外数据卷，请使用无挂载镜像', blocked=True)
            if not isinstance(image_id, str) or not image_id.startswith('sha256:') or len(image_id) != 71:
                raise ValueError
            int(image_id[7:], 16)
        except (ValueError, KeyError, TypeError):
            raise WorkspaceError('执行镜像标识无效', blocked=True) from None
        self._temporary = tempfile.TemporaryDirectory(prefix=f'repopilot-{self.run_id}-')
        self.baseline = Path(self._temporary.name) / 'baseline'
        self.final = Path(self._temporary.name) / 'final'
        try:
            try:
                await clone_fixed_commit(
                    source.repository_url, source.baseline_commit, self.baseline, github_credentials,
                    strategy=git_auth_strategy,
                )
            except GitOperationError:
                raise WorkspaceError('无法通过已保存的 GitHub 凭据克隆固定版本源码', blocked=True) from None
            cache_digest = hashlib.sha256(source.repository_url.encode('utf-8')).hexdigest()
            rc, _, _ = await self._docker('create', '--name', self.container_name, '--pull=never',
                '--read-only', '--cap-drop=ALL', '--security-opt=no-new-privileges', '--cpus=2',
                '--memory=4g', '--pids-limit=512', '--network=none', '--user=1000:1000',
                '--workdir=/workspace', '--env=HOME=/home/runner',
                '--tmpfs=/workspace:rw,exec,nosuid,nodev,size=3g,uid=1000,gid=1000,mode=0755',
                '--tmpfs=/home/runner:rw,exec,nosuid,nodev,size=768m,uid=1000,gid=1000,mode=0700',
                '--tmpfs=/tmp:rw,nosuid,nodev,size=256m,mode=1777',
                '--mount', f'type=volume,source=repopilot-uv-{cache_digest},target=/home/runner/.cache/uv',
                '--mount', f'type=volume,source=repopilot-npm-{cache_digest},target=/home/runner/.npm',
                '--entrypoint=python3', image_id, '-I', '-S', '-c', 'import time; time.sleep(2147483647)')
            if rc:
                raise WorkspaceError('无法创建隔离执行容器', blocked=True)
            rc, _, _ = await self._docker('start', self.container_name)
            if rc:
                raise WorkspaceError('无法启动执行容器', blocked=True)
            buffer = io.BytesIO()
            with tarfile.open(fileobj=buffer, mode='w') as bundle:
                for file in sorted(self.baseline.rglob('*')):
                    info = bundle.gettarinfo(str(file), arcname=file.relative_to(self.baseline).as_posix())
                    info.uid = info.gid = 1000
                    info.uname = info.gname = 'runner'
                    if file.is_file():
                        with file.open('rb') as stream:
                            bundle.addfile(info, stream)
                    else:
                        bundle.addfile(info)
            program = _container_program()
            rc, _, _ = await self._docker('exec', '-i', '--user=1000:1000', '--workdir=/workspace',
                self.container_name, 'python3', '-I', '-S', '-c', program, 'import',
                data=buffer.getvalue(), timeout=90)
            if rc:
                raise WorkspaceError('无法复制固定版本源码')
            self.prepared = True
            return image_id
        except BaseException:
            await asyncio.shield(self.cleanup())
            raise

    async def _start_helper(self) -> asyncio.subprocess.Process:
        program = _container_program()
        try:
            return await asyncio.create_subprocess_exec(
                'docker', 'exec', '-i', '--user=1000:1000', '--workdir=/workspace',
                self.container_name, 'python3', '-I', '-S', '-c', program, 'serve',
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, start_new_session=True,
                limit=MAX_HELPER_RESPONSE + 1,
            )
        except OSError:
            raise WorkspaceError('执行环境缺少所需命令') from None

    async def _ensure_helper(self) -> asyncio.subprocess.Process:
        if self._helper_process is not None:
            if self._helper_process.returncode is not None:
                raise WorkspaceError('容器工具进程已退出')
            return self._helper_process
        if self._helper_started:
            raise WorkspaceError('容器工具进程不可重新启动')
        self._helper_started = True
        self._helper_process = await self._start_helper()
        return self._helper_process

    async def _stop_helper(self) -> None:
        process, self._helper_process = self._helper_process, None
        if process is None:
            return
        if process.stdin is not None:
            process.stdin.close()
        try:
            async with asyncio.timeout(HELPER_SHUTDOWN_TIMEOUT):
                await process.wait()
        except TimeoutError:
            pass
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except PermissionError:
            raise WorkspaceError('无法终止容器工具宿主进程组') from None
        try:
            async with asyncio.timeout(HELPER_SHUTDOWN_TIMEOUT):
                await process.wait()
        except TimeoutError:
            raise WorkspaceError('无法确认容器工具宿主进程退出') from None
        if process.returncode is None:
            raise WorkspaceError('无法确认容器工具宿主进程退出')
        deadline = time.monotonic() + HELPER_SHUTDOWN_TIMEOUT
        while True:
            try:
                os.killpg(process.pid, 0)
            except ProcessLookupError:
                break
            except PermissionError:
                raise WorkspaceError('无法确认容器工具宿主进程组清理') from None
            if time.monotonic() >= deadline:
                raise WorkspaceError('无法确认容器工具宿主进程组清理')
            await asyncio.sleep(.02)

    async def _helper(self, name: str, arguments: dict, *, timeout: float = 60) -> dict:
        if not self.prepared or self._frozen:
            raise WorkspaceError('Workspace is not available for tools')
        try:
            async with self._helper_lock:
                if not self.prepared or self._frozen:
                    raise WorkspaceError('Workspace is not available for tools')
                async with asyncio.timeout(timeout + 10):
                    payload = json.dumps({'name': name, 'arguments': arguments}, ensure_ascii=False).encode() + b'\n'
                    if len(payload) > MAX_HELPER_REQUEST:
                        raise ToolError('容器工具请求超过安全上限')
                    process = await self._ensure_helper()
                    if process.returncode is not None:
                        raise WorkspaceError('容器工具进程已退出')
                    if process.stdin is None or process.stdout is None:
                        raise WorkspaceError('容器工具进程通道不可用')
                    try:
                        process.stdin.write(payload)
                        await process.stdin.drain()
                        line = await process.stdout.readline()
                    except (BrokenPipeError, ConnectionResetError, asyncio.LimitOverrunError, ValueError):
                        raise WorkspaceError('容器工具进程响应无效或已退出') from None
                    if not line:
                        raise WorkspaceError('容器工具进程已退出，未返回工具结果')
                    if len(line) > MAX_HELPER_RESPONSE:
                        raise WorkspaceError('容器工具响应超过安全上限')
                    if not line.endswith(b'\n'):
                        raise WorkspaceError('容器工具响应不完整')
                    try:
                        response = json.loads(line)
                    except (ValueError, UnicodeError):
                        raise WorkspaceError('容器工具返回损坏的响应') from None
                    if not isinstance(response, dict):
                        raise WorkspaceError('容器工具响应格式无效')
                    if response.get('ok') is True:
                        if set(response) != {'ok', 'result'} or not isinstance(response['result'], dict):
                            raise WorkspaceError('容器工具响应格式无效')
                        return response['result']
                    if response.get('ok') is False and set(response) == {'ok', 'fatal', 'error'} and response['fatal'] is True:
                        raise WorkspaceError('无法确认容器进程清理或工具安全状态')
                    if response.get('ok') is False and set(response) == {'ok', 'error'} and isinstance(response['error'], str):
                        raise ToolError(response['error'])
                    raise WorkspaceError('容器工具响应格式无效')
        except ToolError:
            raise
        except TimeoutError:
            await asyncio.shield(self.cleanup())
            raise WorkspaceError('容器工具响应超时，执行容器已停止') from None
        except BaseException:
            await asyncio.shield(self.cleanup())
            raise

    async def _close_lsp(self) -> None:
        if self._lsp_manager is not None:
            from repopilot.execution.lsp.protocol import ProtocolError
            manager, self._lsp_manager = self._lsp_manager, None
            try:
                async with asyncio.timeout(15):
                    await manager.close()
            except (ProtocolError, OSError, RuntimeError, ValueError, TypeError, AttributeError):
                await asyncio.shield(self.cleanup())
                raise WorkspaceError('Language-server shutdown could not be confirmed; execution container was stopped') from None
            except BaseException:
                await asyncio.shield(self.cleanup())
                raise

    async def environment_info(self) -> dict:
        return json.loads(json.dumps(self._environment))

    async def helper_action(self, name: str, arguments: dict) -> dict:
        if name not in {'lsp_read', 'lsp_snapshot', 'lsp_apply', 'list_files', 'delete_file'}:
            raise ToolError('Unknown trusted helper action')
        return await self._helper(name, arguments)

    async def lsp_tool(self, name: str, arguments: dict) -> dict:
        from repopilot.execution.lsp.protocol import ProtocolError
        async with self._lock:
            if not self.prepared or self._frozen:
                raise ToolError('Workspace is not available for LSP')
            if self._lsp_manager is None:
                from repopilot.execution.lsp import LspManager
                self._lsp_manager = LspManager(self)
            try:
                return await self._lsp_manager.execute(name, arguments)
            except WorkspaceError:
                raise
            except (ProtocolError, OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError):
                await asyncio.shield(self.cleanup())
                raise WorkspaceError('Language-server protocol failed; execution container was stopped') from None

    def _shell_environment(self, cwd: str, project: str | None) -> tuple[str, dict]:
        try:
            cwd = relative_path(cwd, allow_dot=True)
        except ValueError:
            raise ToolError('Shell cwd must be a safe relative workspace directory') from None
        directory = PurePosixPath(cwd)
        profiles = self._environment['projects']
        if project is not None:
            choices = [p for p in profiles if p['root'] == project]
            if not choices:
                raise ToolError('Unknown project environment')
        else:
            containing = [p for p in profiles if p['root'] == '.' or directory == PurePosixPath(p['root']) or PurePosixPath(p['root']) in directory.parents]
            nearest = max(containing, key=lambda p: len(PurePosixPath(p['root']).parts), default=None)
            choices = [p for p in containing if nearest and p['root'] == nearest['root']]
        selected = choices[0]['root'] if choices else cwd
        prefix = '/workspace' if selected == '.' else '/workspace/' + selected
        env = {'PATH': prefix + '/node_modules/.bin:' + prefix + '/.venv/bin:/usr/local/bin:/usr/bin:/bin',
               'REPOPILOT_PROJECT_ROOT': prefix}
        for choice in choices:
            env.update(choice.get('environment', {}))
            if choice.get('typescript_sdk'):
                env['REPOPILOT_TYPESCRIPT_SDK'] = choice['typescript_sdk']
        return cwd, env

    async def shell(self, command: str, *, timeout: float = 60, cwd: str = '.', project: str | None = None) -> CommandResult:
        if not isinstance(command, str) or '\x00' in command or timeout <= 0 or timeout > 300:
            raise ToolError('Invalid shell command or timeout')
        async with self._lock:
            await self._close_lsp()
            cwd, environment = self._shell_environment(cwd, project)
            result = await self._helper('shell', {'command': command, 'timeout': timeout, 'cwd': cwd, 'environment': environment}, timeout=timeout)
            if result.get('timed_out'):
                await self.cleanup()
                raise WorkspaceError('命令超时，执行容器已停止')
            return CommandResult(result['exit_code'], result['output'], result['truncated'])

    async def _prepare_environments(self, *, network: bool, verify: bool = False) -> dict:
        previous = self._environment
        try:
            self._environment = await self._helper(
                'environment', {'network': network, 'verify': verify}, timeout=300,
            )
        except ToolError as exc:
            self._environment = {**previous, 'ready': False, 'blocked_reason': str(exc), 'check_command': ''}
            raise WorkspaceError('Project environment planning failed: ' + str(exc), blocked=True) from None
        for project in self._environment['projects']:
            before = next((p for p in previous['projects'] if p['root'] == project['root'] and p['language'] == project['language']), None)
            if before:
                project['commands'] = before.get('commands', []) + project.get('commands', [])
                project['resolution'] = before.get('resolution', project.get('resolution'))
        self._environment['setup_command'] = ' ; '.join(value for value in (previous.get('setup_command', ''), self._environment.get('setup_command', '')) if value)
        self._environment['executed'] = previous.get('executed', []) + self._environment.get('executed', [])
        return self._environment

    async def setup(self) -> CommandResult:
        try:
            async with asyncio.timeout(300):
                return await self._setup()
        except TimeoutError:
            self._environment.update({'ready': False, 'blocked_reason': 'Automatic environment preparation exceeded 300 seconds', 'check_command': ''})
            raise WorkspaceError('Automatic environment preparation exceeded 300 seconds', blocked=True) from None

    def _ensure_environment_ready(self) -> None:
        if self._environment['ready']:
            return
        blocked = [project for project in self._environment['projects'] if not project['ready']]
        reason = '; '.join(
            project['root'] + ': ' + project['blocked_reason'] for project in blocked
        ) or self._environment.get('blocked_reason', 'Automatic environment preparation failed')
        raise WorkspaceError(reason, blocked=True)

    async def _setup(self) -> CommandResult:
        async with self._lock:
            await self._close_lsp()
            try:
                await self._prepare_environments(network=False)
                if not self._environment['ready']:
                    rc, _, _ = await self._docker('network', 'disconnect', 'none', self.container_name)
                    if rc:
                        raise WorkspaceError('无法切换准备阶段网络', blocked=True)
                    rc, _, _ = await self._docker('network', 'connect', 'bridge', self.container_name)
                    if rc:
                        raise WorkspaceError('无法启用自动准备阶段网络', blocked=True)
                    await self._prepare_environments(network=True)
                    rc, _, _ = await self._docker('network', 'disconnect', 'bridge', self.container_name)
                    if rc:
                        raise WorkspaceError('无法断开准备阶段网络')
                rc, out, _ = await self._docker('inspect', '--format', '{{json .NetworkSettings.Networks}}', self.container_name)
                networks = json.loads(out)
                if rc or not isinstance(networks, dict) or any(name != 'none' for name in networks):
                    raise WorkspaceError('无法确认执行容器已隔离网络')
                self._ensure_environment_ready()
                await self._prepare_environments(network=False, verify=True)
                self._ensure_environment_ready()
                return CommandResult(0, json.dumps(self._environment, ensure_ascii=False), False)
            except BaseException:
                await asyncio.shield(self.cleanup())
                raise

    async def tool(self, name: str, arguments: dict) -> dict:
        # The container compares the whole-file sha256 under the file lock; that
        # check is authoritative, so the host keeps no second copy of it.
        if name not in {'read_file', 'search', 'list_files', 'delete_file', 'edit_file', 'write_file'}:
            raise ToolError('Unknown workspace tool')
        async with self._lock:
            return await self._helper(name, arguments)

    async def capture(self) -> str:
        async with self._lock:
            if not self.prepared or self.baseline is None or self.final is None:
                raise WorkspaceError('容器尚未准备成功，无法提取成果')
            if self._frozen and not self._captured:
                raise WorkspaceError('成果捕获先前失败，无法生成完整 Patch')
            if not self._frozen:
                await self._close_lsp()
                await self._stop_helper()
                # Serialize under the exclusive lock: no future tools can start.
                # The trusted serializer terminates and rechecks all namespace
                # writers before reading; PID1 is our immutable sleeping program.
                self._frozen = True
                program = _container_program()
                try:
                    tracked = [p.relative_to(self.baseline).as_posix() for p in self.baseline.rglob('*')
                               if p.is_file() and '.git' not in p.relative_to(self.baseline).parts]
                    rc, archive, _ = await self._docker('exec', '-i', '--user=1000:1000', '--workdir=/workspace',
                        self.container_name, 'python3', '-I', '-S', '-c', program, 'capture',
                        data=json.dumps(tracked).encode(), limit=MAX_EXPANDED + MAX_MEMBERS * 2048, timeout=90)
                    if rc:
                        raise WorkspaceError('无法安全停止文件写入并读取最终成果')
                    rc, _, _ = await self._docker('pause', self.container_name)
                    if rc:
                        raise WorkspaceError('无法冻结成果文件写入')
                    extract_archive(archive, self.final, strip_root=False)
                    self._captured = True
                except BaseException:
                    await asyncio.shield(self.cleanup())
                    raise
            return await generate_patch(self.baseline, self.final)

    async def cleanup(self) -> None:
        await self._close_lsp()
        await self._stop_helper()
        rc, out, _ = await self._docker('container', 'ls', '--all', '--filter', f'name=^/{self.container_name}$', '--format', '{{.Names}}', limit=4096)
        if rc:
            raise WorkspaceError('无法确认执行容器清理状态')
        if self.container_name in out.decode().splitlines():
            rc, _, _ = await self._docker('rm', '--force', self.container_name, timeout=30)
            if rc:
                raise WorkspaceError('执行容器清理失败')
            rc, out, _ = await self._docker('container', 'ls', '--all', '--filter', f'name=^/{self.container_name}$', '--format', '{{.Names}}', limit=4096)
            if rc or self.container_name in out.decode().splitlines():
                raise WorkspaceError('无法确认执行容器已停止')
        self.prepared = False
        if self._temporary is not None:
            self._temporary.cleanup()
            self._temporary = None
