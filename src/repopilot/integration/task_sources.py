from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime
from urllib.parse import quote

import httpx

from repopilot.domain.context import IssueComment, ResolvedCommit
from repopilot.domain.tasks import (
    CreateTask,
    SourceSnapshot,
    TaskError,
    github_source_coordinates,
    normalize_github_issue_url,
    normalize_github_repository_url,
)
from repopilot.integration import github_http

ISSUE_BODY_LIMIT = 64 * 1024
COMMENT_FETCH_LIMIT = 30
COMMENT_LIMIT = 20
COMMENT_BODY_LIMIT = 8 * 1024
COMMENTS_TOTAL_LIMIT = 32 * 1024
MAINTAINER_ASSOCIATIONS = {'OWNER', 'MEMBER', 'COLLABORATOR'}


def _invalid() -> TaskError:
    return TaskError(502, "GitHub 返回的来源数据无效，请稍后重试")


def _check_status(response: httpx.Response, source: str) -> None:
    if response.status_code == 401:
        raise TaskError(422, "GitHub 凭据无效或已过期，请在设置中更新")
    if response.status_code == 403:
        raise TaskError(422, "GitHub 拒绝访问，请检查仓库权限与 API 请求限额")
    if response.status_code in (404, 422):
        raise TaskError(422, f"无法访问所填写的{source}，请检查链接、commit 与 GitHub 读取权限")
    if response.status_code == 429:
        raise TaskError(502, "GitHub 请求限额已用尽，请稍后重试")
    if response.status_code != 200:
        raise TaskError(502, "GitHub 来源服务暂时不可用，请稍后重试")


def _json(response: httpx.Response) -> dict:
    try:
        value = response.json()
    except (ValueError, UnicodeError):
        raise _invalid() from None
    if not isinstance(value, dict):
        raise _invalid()
    return value


def _json_list(response: httpx.Response) -> list:
    try:
        value = response.json()
    except (ValueError, UnicodeError):
        raise _invalid() from None
    if not isinstance(value, list):
        raise _invalid()
    return value


def _limited_utf8(value: str, limit: int) -> tuple[str, bool, int]:
    try:
        raw = value.encode('utf-8')
    except UnicodeError:
        raise _invalid() from None
    limited = raw[:limit].decode('utf-8', errors='ignore')
    return limited, len(raw) > limit, len(limited.encode('utf-8'))


class GitHubSourceClient:
    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.transport = transport

    async def fetch(self, payload: CreateTask, api_token: str) -> SourceSnapshot:
        if not api_token.strip():
            raise TaskError(503, "请先在设置中配置 GitHub 凭据")
        owner, repository, issue_number = github_source_coordinates(
            payload.repository_url, payload.issue_url
        )
        try:
            async with asyncio.timeout(35):
                async with github_http.client(
                    self.transport, timeout=15.0, token=api_token,
                ) as client:
                    async with asyncio.timeout(15):
                        response = await client.get(
                            f"/repos/{owner}/{repository}/commits/{payload.baseline_commit}"
                        )
                    _check_status(response, "仓库或 commit")
                    commit = _json(response)
                    sha = commit.get("sha")
                    if (
                        not isinstance(sha, str)
                        or re.fullmatch(r"[0-9a-fA-F]{40}", sha) is None
                        or sha.lower() != payload.baseline_commit
                    ):
                        raise _invalid()
                    async with asyncio.timeout(15):
                        response = await client.get(
                            f"/repos/{owner}/{repository}/issues/{issue_number}"
                        )
                    _check_status(response, "Issue")
                    issue = _json(response)
                    source_issue = self._source_issue(payload, issue_number, issue)
                    async with asyncio.timeout(15):
                        response = await client.get(
                            f"/repos/{owner}/{repository}/issues/{issue_number}/comments",
                            params={
                                'sort': 'created', 'direction': 'desc',
                                'per_page': COMMENT_FETCH_LIMIT,
                            },
                        )
                    _check_status(response, "Issue 评论")
                    comments, comments_truncated, comment_omissions = self._source_comments(
                        _json_list(response),
                    )
                    issue_text = '\n'.join([
                        source_issue['issue_title'], source_issue['issue_body'],
                        *(comment.body for comment in comments),
                    ])
                    from repopilot.integration.context import RepositoryContextClient

                    context = await RepositoryContextClient(transport=self.transport).fetch(
                        payload, api_token, issue_text,
                        issue_comments=comments, comments_truncated=comments_truncated,
                        comment_omissions=comment_omissions,
                    )
                    return SourceSnapshot(**source_issue, repository_context=context)
        except (TimeoutError, httpx.TimeoutException):
            raise TaskError(504, "读取 GitHub 来源超时，请稍后重试") from None
        except httpx.RequestError:
            raise TaskError(502, "无法连接 GitHub 来源服务，请稍后重试") from None

    async def resolve_commit(
        self, repository_url: str, ref: str, api_token: str,
    ) -> ResolvedCommit:
        if not api_token.strip():
            raise TaskError(503, "请先在设置中配置 GitHub 凭据")
        try:
            normalized_url = normalize_github_repository_url(repository_url)
        except ValueError as error:
            raise TaskError(422, str(error)) from None
        owner, repository = normalized_url.removeprefix('https://github.com/').split('/')
        resolved_ref = ref.strip()
        try:
            async with asyncio.timeout(35):
                async with github_http.client(
                    self.transport, timeout=15.0, token=api_token,
                ) as client:
                    if not resolved_ref:
                        async with asyncio.timeout(15):
                            response = await client.get(f'/repos/{owner}/{repository}')
                        _check_status(response, '仓库')
                        metadata = _json(response)
                        default_branch = metadata.get('default_branch')
                        if not isinstance(default_branch, str) or not default_branch.strip():
                            raise _invalid()
                        resolved_ref = default_branch.strip()
                    try:
                        quoted_ref = quote(resolved_ref, safe='')
                    except UnicodeError:
                        raise TaskError(422, 'GitHub 分支或 commit 引用无效') from None
                    async with asyncio.timeout(15):
                        response = await client.get(
                            f'/repos/{owner}/{repository}/commits/{quoted_ref}',
                        )
                    _check_status(response, '仓库或 commit')
                    commit = _json(response)
                    sha = commit.get('sha')
                    if (
                        not isinstance(sha, str)
                        or re.fullmatch(r'[0-9a-fA-F]{40}', sha) is None
                    ):
                        raise _invalid()
                    return ResolvedCommit(
                        repository_url=normalized_url, ref=resolved_ref, commit_sha=sha.lower(),
                    )
        except (TimeoutError, httpx.TimeoutException):
            raise TaskError(504, '读取 GitHub 来源超时，请稍后重试') from None
        except httpx.RequestError:
            raise TaskError(502, '无法连接 GitHub 来源服务，请稍后重试') from None

    @staticmethod
    def _source_issue(payload: CreateTask, issue_number: int, issue: dict) -> dict:
        if "pull_request" in issue:
            raise TaskError(422, "目前仅支持 GitHub Issue，不支持 Pull Request")
        number = issue.get("number")
        title = issue.get("title")
        body = issue.get("body")
        html_url = issue.get("html_url")
        updated_at = issue.get("updated_at")
        if (
            type(number) is not int
            or number != issue_number
            or not isinstance(title, str)
            or not title.strip()
            or "body" not in issue
            or (body is not None and not isinstance(body, str))
            or not isinstance(html_url, str)
            or not isinstance(updated_at, str)
        ):
            raise _invalid()
        try:
            normalized_url = normalize_github_issue_url(html_url)
            timestamp = datetime.fromisoformat(updated_at)
        except ValueError:
            raise _invalid() from None
        if normalized_url != payload.issue_url or timestamp.utcoffset() is None:
            raise _invalid()
        body = body if body is not None else ""
        try:
            body_size = len(body.encode("utf-8"))
        except UnicodeError:
            raise _invalid() from None
        if body_size > ISSUE_BODY_LIMIT:
            raise TaskError(422, "Issue 正文超过 64 KiB，请缩短内容后重新创建对话")
        return {
            'repository_url': payload.repository_url,
            'baseline_commit': payload.baseline_commit,
            'issue_number': issue_number,
            'issue_title': title,
            'issue_body': body,
            'issue_url': normalized_url,
            'issue_updated_at': timestamp,
            'fetched_at': datetime.now(UTC),
        }

    @staticmethod
    def _source_comments(rows: list) -> tuple[list[IssueComment], bool, list[str]]:
        response_truncated = len(rows) > COMMENT_FETCH_LIMIT
        parsed: list[IssueComment] = []
        for row in rows[:COMMENT_FETCH_LIMIT]:
            if not isinstance(row, dict):
                raise _invalid()
            user = row.get('user')
            login = user.get('login') if isinstance(user, dict) else None
            association = row.get('author_association')
            created_at = row.get('created_at')
            body = row.get('body')
            html_url = row.get('html_url')
            if (
                not isinstance(login, str) or not login.strip()
                or not isinstance(association, str) or not association.strip()
                or not isinstance(created_at, str)
                or not isinstance(body, str)
                or not isinstance(html_url, str) or not html_url.strip()
            ):
                raise _invalid()
            try:
                timestamp = datetime.fromisoformat(created_at)
            except ValueError:
                raise _invalid() from None
            if timestamp.utcoffset() is None:
                raise _invalid()
            limited_body, truncated, _ = _limited_utf8(body, COMMENT_BODY_LIMIT)
            parsed.append(IssueComment(
                author=login, association=association, created_at=created_at,
                body=limited_body, url=html_url, truncated=truncated,
            ))

        prioritized = [
            *(comment for comment in parsed if comment.association in MAINTAINER_ASSOCIATIONS),
            *parsed,
        ]
        candidates: list[IssueComment] = []
        seen: set[str] = set()
        omitted = False
        for comment in prioritized:
            if comment.url in seen:
                continue
            seen.add(comment.url)
            if len(candidates) >= COMMENT_LIMIT:
                omitted = True
                continue
            candidates.append(comment)

        saved: list[IssueComment] = []
        total = 0
        for index, comment in enumerate(candidates):
            remaining = COMMENTS_TOTAL_LIMIT - total
            if remaining <= 0:
                omitted = True
                break
            body, truncated, size = _limited_utf8(comment.body, remaining)
            if comment.body and not body:
                omitted = True
                continue
            if truncated:
                comment = comment.model_copy(update={
                    'body': body, 'truncated': True,
                })
            saved.append(comment)
            total += size
            if total >= COMMENTS_TOTAL_LIMIT and index + 1 < len(candidates):
                omitted = True
                break

        comments_truncated = response_truncated or omitted or any(
            comment.truncated for comment in saved
        )
        omissions = []
        if comments_truncated:
            omissions.append(
                'Issue 评论仅保存维护者与最新评论的并集，最多 20 条、正文总量 32 KiB；'
                '超出部分已截断或省略',
            )
        return saved, comments_truncated, omissions
