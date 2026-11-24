import { request } from './client'

export interface ResolveCommitRequest {
  repository_url: string
  ref: string
}

export interface ResolveCommitResponse extends ResolveCommitRequest {
  commit_sha: string
}

export function resolveCommit(payload: ResolveCommitRequest, signal: AbortSignal): Promise<ResolveCommitResponse> {
  return request<ResolveCommitResponse>('/api/tasks/resolve-commit', {
    method: 'POST',
    body: JSON.stringify(payload),
    signal,
  })
}
