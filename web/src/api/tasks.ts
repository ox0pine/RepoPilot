import { ApiError, request } from './client'
import type { RunStatus } from './runs'

export type { RunStatus } from './runs'
export type TaskStatus = 'draft' | 'generating' | 'awaiting_approval' | 'approved' | 'generation_failed'
export type DeliveryState = 'delivering' | 'failed' | 'completed'
export type GenerationAction = 'generate' | 'revise' | 'retry'

export interface CreateTask {
  repository_url: string
  baseline_commit: string
  issue_url: string
}

export interface GoalContent {
  summary: string
  scope: string[]
  non_goals: string[]
  acceptance_criteria: string[]
  plan: string[]
  open_questions: string[]
}

export interface ContextFile {
  path: string
  blob_sha: string
  content: string
  truncated: boolean
  reason: string
}

export interface RepositoryContext {
  commit: string
  tree: string[]
  files: ContextFile[]
  omissions: string[]
  tree_truncated: boolean
}

export interface TaskGoal {
  version: number
  content: GoalContent
  model: string
  created_at: string
}

export interface TaskMessage {
  id: number
  kind: 'source' | 'feedback' | 'goal' | 'approval'
  text: string
  goal_version: number | null
  created_at: string
}

export interface TaskRunSummary {
  run_id: string
  status: RunStatus
  created_at: string
  finished_at: string | null
  delivery_status: DeliveryState | null
}

export interface TaskSummary extends CreateTask {
  id: string
  title: string
  status: TaskStatus
  revision: number
  current_goal_version: number
  approved_goal_version: number | null
  created_at: string
  updated_at: string
  archived_at: string | null
  latest_run: TaskRunSummary | null
}

export interface TaskDetail extends TaskSummary {
  source_snapshot: CreateTask & {
    issue_number: number
    issue_title: string
    issue_body: string
    issue_updated_at: string
    fetched_at: string
    repository_context: RepositoryContext
  }
  goals: TaskGoal[]
  messages: TaskMessage[]
  approved_at: string | null
  last_error: string | null
  generation_deadline: string | null
}

export interface TaskList {
  items: TaskSummary[]
  next_cursor: string | null
}

export interface TaskStats {
  total: number
  draft: number
  generating: number
  awaiting_approval: number
  approved: number
  generation_failed: number
}

export interface TaskListOptions {
  repository: string | null
  query: string
  archived: boolean
}

export function listTasks(
  limit: number,
  cursor: string | null,
  signal: AbortSignal,
  status: TaskStatus | null = null,
  options: Partial<TaskListOptions> = {},
): Promise<TaskList> {
  const query = new URLSearchParams({ limit: String(limit) })
  if (cursor !== null) query.set('cursor', cursor)
  if (status !== null) query.set('status', status)
  if (options.repository) query.set('repository', options.repository)
  if (options.query?.trim()) query.set('query', options.query.trim())
  if (options.archived) query.set('archived', 'true')
  return request<TaskList>(`/api/tasks?${query}`, { signal })
}

export function getTask(id: string, signal: AbortSignal): Promise<TaskDetail> {
  return request<TaskDetail>(`/api/tasks/${encodeURIComponent(id)}`, { signal })
}

export function getTaskStats(signal: AbortSignal, archived = false): Promise<TaskStats> {
  const query = archived ? '?archived=true' : ''
  return request<TaskStats>(`/api/tasks/stats${query}`, { signal })
}

export function listTaskRepositories(signal: AbortSignal, archived = false): Promise<string[]> {
  const query = archived ? '?archived=true' : ''
  return request<string[]>(`/api/tasks/repositories${query}`, { signal })
}

export function createTask(payload: CreateTask, signal: AbortSignal): Promise<TaskDetail> {
  return request<TaskDetail>('/api/tasks', { method: 'POST', body: JSON.stringify(payload), signal })
}

export function generateGoal(id: string, payload: { expected_revision: number; action: GenerationAction; feedback?: string }, signal: AbortSignal): Promise<TaskDetail> {
  return request<TaskDetail>(`/api/tasks/${encodeURIComponent(id)}/goal`, { method: 'POST', body: JSON.stringify(payload), signal })
}

export function approveGoal(id: string, payload: { expected_revision: number; goal_version: number }, signal: AbortSignal): Promise<TaskDetail> {
  return request<TaskDetail>(`/api/tasks/${encodeURIComponent(id)}/approve`, { method: 'POST', body: JSON.stringify(payload), signal })
}

export function archiveTask(id: string, expectedRevision: number, signal: AbortSignal): Promise<TaskDetail> {
  return request<TaskDetail>(`/api/tasks/${encodeURIComponent(id)}/archive`, {
    method: 'POST', body: JSON.stringify({ expected_revision: expectedRevision }), signal,
  })
}

export function unarchiveTask(id: string, expectedRevision: number, signal: AbortSignal): Promise<TaskDetail> {
  return request<TaskDetail>(`/api/tasks/${encodeURIComponent(id)}/unarchive`, {
    method: 'POST', body: JSON.stringify({ expected_revision: expectedRevision }), signal,
  })
}

export async function deleteTask(id: string, expectedRevision: number, signal: AbortSignal): Promise<void> {
  try {
    await request<void>(`/api/tasks/${encodeURIComponent(id)}`, {
      method: 'DELETE', body: JSON.stringify({ expected_revision: expectedRevision }), signal,
    })
  } catch (error) {
    // The shared JSON reader represents a successful empty 204 response as ApiError.
    if (error instanceof ApiError && error.status === 204) return
    throw error
  }
}
