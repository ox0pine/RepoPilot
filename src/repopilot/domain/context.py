from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr


class ContextFile(BaseModel):
    model_config = ConfigDict(extra='forbid')

    path: StrictStr
    blob_sha: StrictStr
    content: StrictStr
    truncated: StrictBool
    reason: StrictStr


class IssueComment(BaseModel):
    model_config = ConfigDict(extra='forbid')

    author: StrictStr
    association: StrictStr
    created_at: StrictStr
    body: StrictStr
    url: StrictStr
    truncated: StrictBool


class ResolvedCommit(BaseModel):
    model_config = ConfigDict(extra='forbid')

    repository_url: StrictStr
    ref: StrictStr
    commit_sha: StrictStr


class RepositoryContext(BaseModel):
    model_config = ConfigDict(extra='forbid')

    commit: StrictStr
    tree: list[StrictStr]
    files: list[ContextFile]
    omissions: list[StrictStr]
    tree_truncated: StrictBool
    issue_comments: list[IssueComment] = Field(default_factory=list)
    comments_truncated: StrictBool = False
