from __future__ import annotations

import asyncio
import re
import tempfile
from pathlib import Path
from urllib.parse import quote, urlsplit

import httpx

from repopilot.domain.runs import RunDelivery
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

    async def create(self, task_id, run_id) -> RunDelivery:
        claimed = await self.repository.claim(task_id, run_id)
        if isinstance(claimed, RunDelivery):
            return claimed
        try:
            saved = await self.settings.load()
            token = saved.api_token.get_secret_value()
            if not token.strip():
                raise TaskError(503, '请先在设置中配置 GitHub token')
            credentials = GitHubGitCredentials(
                api_token=token, private_key=saved.private_key.get_secret_value(),
            )
            result = await self._deliver(claimed, credentials)
            return await self.repository.complete(claimed, **result)
        except GitHubEncryptionUnavailableError:
            error = TaskError(503, 'GitHub 凭据加密主密钥不可用，请检查服务配置')
            await self.repository.fail(claimed, error.detail)
            raise error from None
        except TaskError as error:
            await self.repository.fail(claimed, error.detail)
            raise
        except (SettingsStorageError, GitOperationError):
            await self.repository.fail(claimed, '无法读取或使用已保存的 GitHub 凭据')
            raise TaskError(503, '无法读取或使用已保存的 GitHub 凭据') from None
        except httpx.RequestError:
            await self.repository.fail(claimed, 'GitHub 网络结果未知')
            raise TaskError(502, '无法连接 GitHub；结果可能未知，请重新提交以核对同一分支') from None
        except asyncio.CancelledError:
            # Client cancellation must not leave the Run locked until lease expiry.
            await asyncio.shield(self.repository.fail(claimed, '修复分支提交已取消'))
            raise
        except Exception:  # noqa: BLE001 - release the lease without leaking upstream errors
            error = TaskError(502, '修复分支提交失败，请稍后重试')
            await self.repository.fail(claimed, error.detail)
            raise error from None

    async def _deliver(self, claim: DeliveryClaim, credentials: GitHubGitCredentials) -> dict:
        owner, repository = _coordinates(claim.source.repository_url)
        async with github_http.client(
            self.transport, timeout=20, token=credentials.api_token,
        ) as client:
            user_response, repo_response = await asyncio.gather(
                client.get('/user'), client.get(f'/repos/{owner}/{repository}'),
            )
            _github_status(user_response)
            _github_status(repo_response)
            user, metadata = _json_object(user_response), _json_object(repo_response)
            login, default_branch = user.get('login'), metadata.get('default_branch')
            if not isinstance(login, str) or login.lower() != owner.lower():
                raise TaskError(409, '只能向当前 GitHub token 所属用户自己的仓库提交修复分支')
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
                await _git('commit', '--quiet', '--no-verify', '-m', f'RepoPilot Run {claim.run_id}', cwd=root, environment=commit_environment)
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
