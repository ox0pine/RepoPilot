from __future__ import annotations

import asyncio
import re
import tempfile
from pathlib import Path
from urllib.parse import quote, urlsplit

import httpx

from repopilot.domain.runs import CreateDeliveryRequest, RunDelivery
from repopilot.domain.tasks import TaskError
from repopilot.execution.git import (
    GitHubGitCredentials,
    GitOperationError,
    clone_fixed_commit,
    github_git_auth,
)
from repopilot.execution.process import OutputLimitExceeded, run_command
from repopilot.integration import github_http
from repopilot.persistence.deliveries import DeliveryClaim, DeliveryRepository
from repopilot.persistence.settings import (
    GitHubEncryptionUnavailableError,
    GitHubSettingsRepository,
    SettingsStorageError,
)

GIT_TIMEOUT = 90
OUTPUT_LIMIT = 16 * 1024


async def _git(
    *args: str, cwd: Path, environment: dict[str, str], data: bytes | None = None,
    allowed: tuple[int, ...] = (0,),
) -> tuple[int, str]:
    try:
        code, output, _ = await run_command(
            ['git', *args], cwd=cwd, env=environment, data=data,
            merge_stderr=True, limit=OUTPUT_LIMIT, timeout=GIT_TIMEOUT,
        )
    except OutputLimitExceeded:
        raise TaskError(502, 'GitHub Git 操作输出超过安全上限') from None
    except TimeoutError:
        raise TaskError(504, 'GitHub 分支提交超时；结果可能未知，请重新提交以核对同一分支') from None
    except OSError:
        raise TaskError(503, '控制面缺少 Git，无法提交修复分支') from None
    if code not in allowed:
        raise TaskError(502, 'GitHub Git 操作失败；未提交或未确认修复分支')
    return code, output.decode('utf-8', errors='replace').strip()


def _coordinates(repository_url: str) -> tuple[str, str]:
    owner, repository = urlsplit(repository_url).path.strip('/').removesuffix('.git').split('/', 1)
    return owner, repository


def _json_object(response: httpx.Response) -> dict:
    try:
        result = response.json()
    except (ValueError, UnicodeError):
        raise TaskError(502, 'GitHub 返回了无效的仓库响应') from None
    if not isinstance(result, dict):
        raise TaskError(502, 'GitHub 返回了无效的仓库响应')
    return result


def _github_status(response: httpx.Response) -> None:
    if response.status_code == 200:
        return
    if response.status_code == 401:
        raise TaskError(422, 'GitHub token 无效或已过期，请在设置中更新')
    if response.status_code == 403:
        raise TaskError(422, 'GitHub 拒绝提交分支，请确认 token 具有 Contents 写权限')
    if response.status_code == 404:
        raise TaskError(422, 'GitHub 仓库不可访问，或 token 缺少提交权限')
    raise TaskError(502, 'GitHub 服务暂时不可用，请稍后重试')


class DeliveryService:
    def __init__(
        self, repository: DeliveryRepository, settings: GitHubSettingsRepository,
        *, transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.repository = repository
        self.settings = settings
        self.transport = transport
        self._tasks: dict[asyncio.Task[None], DeliveryClaim] = {}

    async def create(
        self, task_id, run_id, payload: CreateDeliveryRequest | None = None,
    ) -> RunDelivery:
        # The lease and fixed templates commit before any credential, network or Git work.
        claimed = await self.repository.claim(task_id, run_id, payload)
        if isinstance(claimed, RunDelivery):
            return claimed
        task = asyncio.create_task(self._execute(claimed))
        self._tasks[task] = claimed
        task.add_done_callback(self._task_done)
        return RunDelivery(
            status='delivering', branch=claimed.branch, commit_message=claimed.commit_message,
            created_at=claimed.created_at,
        )

    def _task_done(self, task: asyncio.Task[None]) -> None:
        self._tasks.pop(task, None)

    async def close(self) -> None:
        """Cancel every operation and persist its retryable failure before DB shutdown."""
        tasks = tuple(self._tasks.items())
        for task, _ in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*(task for task, _ in tasks), return_exceptions=True)
            # Cancellation before a coroutine's first step cannot run its except block.
            for _, claim in tasks:
                await self.repository.fail(
                    claim, '交付因服务关闭而中断，请重试以核对同一分支',
                )

    async def _execute(self, claimed: DeliveryClaim) -> None:
        try:
            saved = await self.settings.load()
            token = saved.api_token.get_secret_value()
            if not token.strip():
                raise TaskError(503, '请先在设置中配置 GitHub token')
            credentials = GitHubGitCredentials(
                api_token=token, private_key=saved.private_key.get_secret_value(),
            )
            result = await self._deliver(claimed, credentials)
            await self.repository.complete(claimed, **result)
        except GitHubEncryptionUnavailableError:
            await self.repository.fail(claimed, 'GitHub 凭据加密主密钥不可用，请检查服务配置')
        except TaskError as error:
            await self.repository.fail(claimed, error.detail)
        except (SettingsStorageError, GitOperationError):
            await self.repository.fail(claimed, '无法读取或使用已保存的 GitHub 凭据')
        except httpx.RequestError:
            await self.repository.fail(claimed, 'GitHub 网络结果未知，请重试以核对同一分支')
        except asyncio.CancelledError:
            # Shutdown must leave a durable terminal state rather than a stale lease.
            await asyncio.shield(self.repository.fail(
                claimed, '交付因服务关闭而中断，请重试以核对同一分支',
            ))
            raise
        except Exception:  # noqa: BLE001 - never leak upstream exception text into task results
            await self.repository.fail(claimed, '修复分支提交失败，请稍后重试')

    async def _deliver(self, claim: DeliveryClaim, credentials: GitHubGitCredentials) -> dict:
        owner, repository = _coordinates(claim.source.repository_url)
        async with github_http.client(
            self.transport, timeout=20, token=credentials.api_token,
        ) as client:
            repo_response = await client.get(f'/repos/{owner}/{repository}')
            _github_status(repo_response)
            metadata = _json_object(repo_response)
            default_branch = metadata.get('default_branch')
            permissions = metadata.get('permissions')
            push_allowed = permissions.get('push') if isinstance(permissions, dict) else None
            if push_allowed is not True:
                raise TaskError(422, 'GitHub token 没有该仓库的 Contents 写权限，无法提交修复分支')
            if not isinstance(default_branch, str) or not default_branch:
                raise TaskError(502, 'GitHub 仓库响应缺少默认分支')

        with tempfile.TemporaryDirectory(prefix='repopilot-delivery-') as directory:
            root = Path(directory) / 'repository'
            try:
                await clone_fixed_commit(
                    claim.source.repository_url, claim.source.baseline_commit, root,
                    credentials, strategy='https_token', timeout=GIT_TIMEOUT,
                )
            except GitOperationError:
                raise TaskError(502, '无法从 Run 固定基线安全克隆仓库') from None
            async with github_git_auth(
                claim.source.repository_url, credentials, strategy='https_token',
            ) as auth:
                await _git('apply', '--check', '--whitespace=nowarn', '-', cwd=root, environment=auth.environment, data=claim.patch.encode())
                await _git('apply', '--index', '--whitespace=nowarn', '-', cwd=root, environment=auth.environment, data=claim.patch.encode())
                changed, _ = await _git('diff', '--cached', '--quiet', cwd=root, environment=auth.environment, allowed=(0, 1))
                if changed == 0:
                    raise TaskError(409, 'Patch 应用后没有代码变更，已停止交付')
                _, paths = await _git('diff', '--cached', '--name-only', '-z', cwd=root, environment=auth.environment)
                if any(path == '.git' or path.startswith('.git/') for path in paths.split('\0')):
                    raise TaskError(409, 'Patch 包含 Git 元数据变更，已停止交付')
                # clone_fixed_commit sets the requested identity; repeat at the commit boundary.
                await _git('config', 'user.name', 'RepoPilot', cwd=root, environment=auth.environment)
                await _git('config', 'user.email', 'repopilot@users.noreply.github.com', cwd=root, environment=auth.environment)
                commit_environment = {
                    **auth.environment,
                    'GIT_AUTHOR_DATE': claim.finished_at.isoformat(),
                    'GIT_COMMITTER_DATE': claim.finished_at.isoformat(),
                }
                await _git(
                    'commit', '--quiet', '--no-verify', '--cleanup=verbatim',
                    '-m', claim.commit_message, cwd=root, environment=commit_environment,
                )
                _, commit_sha = await _git('rev-parse', 'HEAD', cwd=root, environment=auth.environment)
                if re.fullmatch(r'[0-9a-f]{40}', commit_sha) is None:
                    raise TaskError(502, 'Git 未返回有效的交付 commit')
                _, remote = await _git('ls-remote', '--heads', 'origin', claim.branch, cwd=root, environment=auth.environment)
                if remote:
                    remote_sha = remote.split()[0] if remote.split() else ''
                    if remote_sha != commit_sha:
                        raise TaskError(409, '修复分支已存在且内容不同，不会覆盖')
                else:
                    await _git('push', '--porcelain', 'origin', f'HEAD:refs/heads/{claim.branch}', cwd=root, environment=auth.environment)

        repository_url = f'https://github.com/{owner}/{repository}'
        branch_path = quote(claim.branch, safe='/')
        base_path = quote(default_branch, safe='/')
        return {
            'commit_sha': commit_sha,
            'branch_url': f'{repository_url}/tree/{branch_path}',
            'compare_url': f'{repository_url}/compare/{base_path}...{branch_path}',
        }
