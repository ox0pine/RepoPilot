import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ApiError } from '../api/client'
import type { TaskList, TaskSummary } from '../api/tasks'
import { establishSession } from './session'
import {
  loadMoreTasks, refreshTasks, resetTasks, setTaskArchived, setTaskFilter,
  taskStore, upsertTaskSummary,
} from './tasks'

const mocks = vi.hoisted(() => ({
  listTasks: vi.fn(),
  getTask: vi.fn(),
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
  const { promise, resolve, reject } = Promise.withResolvers<T>()
  return { promise, resolve, reject }
}

function latestRun(
  status: NonNullable<TaskSummary['latest_run']>['status'],
  delivery_status: NonNullable<TaskSummary['latest_run']>['delivery_status'] = null,
): NonNullable<TaskSummary['latest_run']> {
  return {
    run_id: 'run-1', status, delivery_status,
    created_at: '2026-01-01T00:00:00Z', finished_at: null,
  }
}

const stats = { total: 0, draft: 0, generating: 0, awaiting_approval: 0, approved: 0, generation_failed: 0 }

beforeEach(() => {
  vi.resetAllMocks()
  establishSession(`session-${Math.random()}`)
  mocks.getTaskStats.mockResolvedValue(stats)
  mocks.listTaskRepositories.mockResolvedValue([])
})

afterEach(() => {
  resetTasks()
  vi.useRealTimers()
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

describe('task store mutation reconciliation', () => {
  it('does not abort a deferred write on refresh and reconciles after it succeeds', async () => {
    const write = deferred<TaskSummary>()
    mocks.archiveTask.mockReturnValue(write.promise)
    mocks.listTasks.mockResolvedValue(page([]))
    const mutation = setTaskArchived(task('archive-me'), true)
    const signal = mocks.archiveTask.mock.calls[0]![2] as AbortSignal

    const refresh = refreshTasks()
    expect(signal.aborted).toBe(false)
    await refresh
    write.resolve(task('archive-me', 2))

    await expect(mutation).resolves.toBe(true)
    expect(taskStore.mutationId).toBeNull()
    expect(taskStore.mutationError).toBeNull()
    // One manual refresh and one post-write reconciliation.
    expect(mocks.listTasks).toHaveBeenCalledTimes(2)
  })

  it('keeps a failed write fenced by session rather than a filter generation', async () => {
    const write = deferred<TaskSummary>()
    mocks.archiveTask.mockReturnValue(write.promise)
    mocks.listTasks.mockResolvedValue(page([]))
    const mutation = setTaskArchived(task('archive-me'), true)
    const signal = mocks.archiveTask.mock.calls[0]![2] as AbortSignal

    setTaskFilter('draft')
    await vi.waitFor(() => expect(taskStore.listLoading).toBe(false))
    expect(signal.aborted).toBe(false)
    write.reject(new ApiError('任务已变化', 409))

    await expect(mutation).resolves.toBe(false)
    expect(taskStore.mutationId).toBeNull()
    expect(taskStore.mutationError).toBe('任务已变化')
    expect(mocks.listTasks).toHaveBeenCalledTimes(2)
  })

  it('reports an unknown abort outcome and releases the mutation', async () => {
    const write = deferred<TaskSummary>()
    mocks.archiveTask.mockReturnValue(write.promise)
    mocks.listTasks.mockResolvedValue(page([]))
    const mutation = setTaskArchived(task('archive-me'), true)
    const signal = mocks.archiveTask.mock.calls[0]![2] as AbortSignal
    const refresh = refreshTasks()
    expect(signal.aborted).toBe(false)

    write.reject(new DOMException('Aborted', 'AbortError'))
    await expect(mutation).resolves.toBe(false)
    await refresh
    expect(taskStore.mutationId).toBeNull()
    expect(taskStore.mutationError).toBe('暂时无法确认操作结果，请先刷新任务列表，避免重复操作。')
  })

  it('does not let an old session finally clear a newer mutation', async () => {
    const oldWrite = deferred<TaskSummary>()
    const newWrite = deferred<TaskSummary>()
    mocks.archiveTask.mockReturnValueOnce(oldWrite.promise).mockReturnValueOnce(newWrite.promise)
    mocks.listTasks.mockResolvedValue(page([]))
    const oldMutation = setTaskArchived(task('old'), true)
    const oldSignal = mocks.archiveTask.mock.calls[0]![2] as AbortSignal

    establishSession('next-session')
    expect(oldSignal.aborted).toBe(true)
    const newMutation = setTaskArchived(task('new'), true)
    expect(taskStore.mutationId).toBe('new')

    oldWrite.reject(new DOMException('Aborted', 'AbortError'))
    await expect(oldMutation).resolves.toBe(false)
    expect(taskStore.mutationId).toBe('new')
    expect(taskStore.mutationError).toBeNull()

    newWrite.resolve(task('new', 2))
    await expect(newMutation).resolves.toBe(true)
    expect(taskStore.mutationId).toBeNull()
  })
})

function usePollingTimers(): void {
  // Leave setImmediate real so a timer turn can drain the fire-and-forget
  // poll's complete list -> active-ID -> reschedule promise chain.
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
}

async function advancePolling(): Promise<void> {
  await vi.advanceTimersByTimeAsync(3000)
  const { promise, resolve } = Promise.withResolvers<void>()
  setImmediate(resolve)
  await promise
}

describe('task store polling across cursor pages', () => {
  it('keeps matching later-page rows when the filtered first page is polled', async () => {
    usePollingTimers()
    const first = Array.from({ length: 10 }, (_, index) => ({
      ...task(`task-${index}`), status: 'generating' as const,
    }))
    const later = { ...task('task-10'), status: 'generating' as const }
    taskStore.filter = 'generating'
    mocks.listTasks
      .mockResolvedValueOnce(page(first, 'cursor-1'))
      .mockResolvedValueOnce(page([later]))
      .mockResolvedValue(page([...first]))
    mocks.getTask.mockResolvedValue({ ...later, title: 'later updated', revision: 2 })

    await refreshTasks()
    await loadMoreTasks()
    expect(taskStore.items).toHaveLength(11)
    expect(taskStore.nextCursor).toBeNull()

    await advancePolling()
    expect(mocks.getTask).toHaveBeenCalledTimes(1)
    expect(mocks.getTask).toHaveBeenCalledWith('task-10', expect.objectContaining({ aborted: false }))
    expect(taskStore.items).toHaveLength(11)
    expect(taskStore.items.at(-1)).toMatchObject({ id: 'task-10', title: 'later updated', revision: 2 })
    expect(vi.getTimerCount()).toBe(1)
  })

  const activeCases: Array<{
    name: string
    active: Partial<TaskSummary>
    terminal: Partial<TaskSummary>
  }> = [
    { name: 'generating', active: { status: 'generating' }, terminal: { status: 'awaiting_approval' } },
    { name: 'queued', active: { status: 'approved', latest_run: latestRun('queued') }, terminal: { latest_run: latestRun('completed') } },
    { name: 'running', active: { status: 'approved', latest_run: latestRun('running') }, terminal: { latest_run: latestRun('completed') } },
    { name: 'delivering', active: { status: 'approved', latest_run: latestRun('completed', 'delivering') }, terminal: { latest_run: latestRun('completed', 'completed') } },
  ]

  it.each(activeCases)('starts and continues polling a later-page $name task', async ({ active, terminal }) => {
    usePollingTimers()
    const first = Array.from({ length: 10 }, (_, index) => task(`task-${index}`))
    const activeTask = { ...task('later'), ...active }
    const progress = { ...activeTask, title: 'later progress', revision: 2 }
    const terminalTask = { ...progress, ...terminal, title: 'later done', revision: 3 }
    mocks.listTasks
      .mockResolvedValueOnce(page(first, 'cursor-1'))
      .mockResolvedValueOnce(page([activeTask]))
      .mockResolvedValue(page([...first]))
    mocks.getTask.mockResolvedValueOnce(progress).mockResolvedValueOnce(terminalTask)

    await refreshTasks()
    expect(vi.getTimerCount()).toBe(0)
    await loadMoreTasks()
    expect(vi.getTimerCount()).toBe(1)

    await advancePolling()
    expect(taskStore.items.find(item => item.id === 'later')).toMatchObject({ title: 'later progress', revision: 2 })
    expect(vi.getTimerCount()).toBe(1)

    await advancePolling()
    expect(taskStore.items.find(item => item.id === 'later')).toMatchObject({
      ...terminal, title: 'later done', revision: 3,
    })
    expect(mocks.getTask.mock.calls.map(call => call[0])).toEqual(['later', 'later'])
    // Refresh, load-more, and two first-page polls: no historical cursor sweep.
    expect(mocks.listTasks).toHaveBeenCalledTimes(4)
    expect(vi.getTimerCount()).toBe(0)
  })
})
