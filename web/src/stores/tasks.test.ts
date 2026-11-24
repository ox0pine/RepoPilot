import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { TaskList, TaskSummary } from '../api/tasks'
import { establishSession } from './session'
import { loadMoreTasks, refreshTasks, taskStore, upsertTaskSummary } from './tasks'

const mocks = vi.hoisted(() => ({
  listTasks: vi.fn(),
  getTaskStats: vi.fn(),
  listTaskRepositories: vi.fn(),
  archiveTask: vi.fn(),
  unarchiveTask: vi.fn(),
  deleteTask: vi.fn(),
}))
vi.mock('../api/tasks', () => mocks)

function task(id: string, revision = 1): TaskSummary {
  return {
    id, title: id, repository_url: 'https://github.com/example/repo', baseline_commit: 'a'.repeat(40),
    issue_url: 'https://github.com/example/repo/issues/1', status: 'draft', revision,
    current_goal_version: 0, approved_goal_version: null,
    created_at: '2026-01-01T00:00:00Z', updated_at: '2026-01-01T00:00:00Z',
    archived_at: null, latest_run: null,
  }
}

function page(items: TaskSummary[], next: string | null = null): TaskList {
  return { items, next_cursor: next }
}

function deferred<T>() {
  const { promise, resolve } = Promise.withResolvers<T>()
  return { promise, resolve }
}

const stats = { total: 0, draft: 0, generating: 0, awaiting_approval: 0, approved: 0, generation_failed: 0 }

beforeEach(() => {
  vi.clearAllMocks()
  establishSession(`session-${Math.random()}`)
  mocks.getTaskStats.mockResolvedValue(stats)
  mocks.listTaskRepositories.mockResolvedValue([])
})

describe('task store request fencing', () => {
  it('ignores an older refresh that resolves after the newer refresh even without transport abort', async () => {
    const older = deferred<TaskList>()
    const newer = deferred<TaskList>()
    mocks.listTasks.mockReturnValueOnce(older.promise).mockReturnValueOnce(newer.promise)

    const first = refreshTasks()
    const second = refreshTasks()
    newer.resolve(page([task('new')]))
    await second
    older.resolve(page([task('stale')]))
    await first

    expect(taskStore.items.map(item => item.id)).toEqual(['new'])
  })

  it('does not append an old cursor page after a refresh changes the list', async () => {
    mocks.listTasks.mockResolvedValueOnce(page([task('first')], 'cursor-1'))
    await refreshTasks()
    const oldPage = deferred<TaskList>()
    const refreshed = deferred<TaskList>()
    mocks.listTasks.mockReturnValueOnce(oldPage.promise).mockReturnValueOnce(refreshed.promise)

    const more = loadMoreTasks()
    const refresh = refreshTasks()
    refreshed.resolve(page([task('current')]))
    await refresh
    oldPage.resolve(page([task('late-old-page')]))
    await more

    expect(taskStore.items.map(item => item.id)).toEqual(['current'])
    expect(taskStore.nextCursor).toBeNull()
  })

  it('keeps the newer revision during detail-to-list merges', () => {
    taskStore.items = [task('same', 2)]
    upsertTaskSummary({ ...task('same', 1), title: 'stale title' })
    expect(taskStore.items[0]!.title).toBe('same')
    upsertTaskSummary({ ...task('same', 3), title: 'new title' })
    expect(taskStore.items[0]!).toMatchObject({ title: 'new title', revision: 3 })
  })
})
