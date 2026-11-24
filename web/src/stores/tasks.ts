import { reactive, watch } from 'vue'
import {
  archiveTask, deleteTask, getTaskStats, listTaskRepositories, listTasks, unarchiveTask,
  type TaskListOptions, type TaskStats, type TaskStatus, type TaskSummary,
} from '../api/tasks'
import { messageOf } from '../lib/errors'
import { sessionToken, sessionVersion } from './session'

export const taskStore = reactive({
  items: [] as TaskSummary[],
  nextCursor: null as string | null,
  listLoading: false,
  listError: null as string | null,
  stats: null as TaskStats | null,
  moreLoading: false,
  filter: null as TaskStatus | null,
  repository: null as string | null,
  query: '',
  archived: false,
  repositories: [] as string[],
  mutationId: null as string | null,
  mutationError: null as string | null,
})

const controllers = new Set<AbortController>()
const autoGenerate = new Set<string>()
let refreshSequence = 0

function abortRequests(): void {
  for (const controller of controllers) controller.abort()
  controllers.clear()
}

function trackRequest(): AbortController {
  const controller = new AbortController()
  controllers.add(controller)
  return controller
}

function isCurrent(version: number, sequence: number, controller: AbortController): boolean {
  return version === sessionVersion() && sequence === refreshSequence && !controller.signal.aborted
}

function listOptions(): TaskListOptions {
  return {
    repository: taskStore.repository,
    query: taskStore.query,
    archived: taskStore.archived,
  }
}

let pollTimer: ReturnType<typeof setTimeout> | undefined
const POLL_INTERVAL = 3000

function stopPoll(): void {
  clearTimeout(pollTimer)
  pollTimer = undefined
}

// Poll only visible work that can still change without a task-list action.
function schedulePoll(): void {
  stopPoll()
  const active = taskStore.items.some(item => item.status === 'generating'
    || item.latest_run?.status === 'queued' || item.latest_run?.status === 'running'
    || item.latest_run?.delivery_status === 'delivering')
  if (!sessionToken.value || !active) return
  const version = sessionVersion()
  const sequence = refreshSequence
  pollTimer = setTimeout(() => {
    pollTimer = undefined
    if (version === sessionVersion() && sequence === refreshSequence) void pollTaskState()
  }, POLL_INTERVAL)
}

// Merges the first page in place: no reordering, no paging, and it never aborts
// another request, so a poll cannot clobber a manual refresh that is in flight.
async function pollTaskState(): Promise<void> {
  const version = sessionVersion()
  const sequence = refreshSequence
  const status = taskStore.filter
  const options = listOptions()
  const listController = trackRequest()
  const statsController = trackRequest()
  await Promise.all([
    (async () => {
      try {
        const result = await listTasks(10, null, listController.signal, status, options)
        if (!isCurrent(version, sequence, listController)) return
        for (const item of result.items) {
          const existing = taskStore.items.find(entry => entry.id === item.id)
          if (existing && item.revision >= existing.revision) Object.assign(existing, item)
        }
        if (taskStore.filter !== null && taskStore.nextCursor === null) {
          const matching = new Set(result.items.map(item => item.id))
          taskStore.items = taskStore.items.filter(item => matching.has(item.id))
        }
      } catch {
        // A poll is best effort; the refresh button reports real errors.
      } finally {
        controllers.delete(listController)
      }
    })(),
    (async () => {
      try {
        const result = await getTaskStats(statsController.signal, options.archived)
        if (isCurrent(version, sequence, statsController)) taskStore.stats = result
      } catch {
        // Ignore; the next poll or a manual refresh will pick it up.
      } finally {
        controllers.delete(statsController)
      }
    })(),
  ])
  if (version === sessionVersion() && sequence === refreshSequence) schedulePoll()
}

export function resetTasks(): void {
  refreshSequence += 1
  stopPoll()
  abortRequests()
  autoGenerate.clear()
  taskStore.items = []
  taskStore.nextCursor = null
  taskStore.listLoading = false
  taskStore.listError = null
  taskStore.stats = null
  taskStore.moreLoading = false
  taskStore.filter = null
  taskStore.repository = null
  taskStore.query = ''
  taskStore.archived = false
  taskStore.repositories = []
  taskStore.mutationId = null
  taskStore.mutationError = null
}

// The version, rather than token text, distinguishes A → B → A and re-login.
watch(() => sessionVersion(), resetTasks, { flush: 'sync' })

export async function refreshTasks(): Promise<void> {
  if (!sessionToken.value) {
    resetTasks()
    return
  }
  const version = sessionVersion()
  const sequence = ++refreshSequence
  const status = taskStore.filter
  const options = listOptions()
  stopPoll()
  abortRequests()
  taskStore.listLoading = true
  taskStore.moreLoading = false
  taskStore.listError = null
  taskStore.nextCursor = null
  const listController = trackRequest()
  const statsController = trackRequest()
  const repositoriesController = trackRequest()

  await Promise.all([
    (async () => {
      try {
        const result = await listTasks(10, null, listController.signal, status, options)
        if (!isCurrent(version, sequence, listController)) return
        taskStore.items = result.items
        taskStore.nextCursor = result.next_cursor
      } catch (error) {
        if (isCurrent(version, sequence, listController)) taskStore.listError = messageOf(error)
      } finally {
        controllers.delete(listController)
        if (isCurrent(version, sequence, listController)) taskStore.listLoading = false
      }
    })(),
    (async () => {
      try {
        const result = await getTaskStats(statsController.signal, options.archived)
        if (isCurrent(version, sequence, statsController)) taskStore.stats = result
      } catch {
        // 列表侧的 listError 已表达失败
      } finally {
        controllers.delete(statsController)
      }
    })(),
    (async () => {
      try {
        const result = await listTaskRepositories(repositoriesController.signal, options.archived)
        if (isCurrent(version, sequence, repositoriesController)) taskStore.repositories = result
      } catch {
        // Repository options are refreshed with the list; keep the current options on failure.
      } finally {
        controllers.delete(repositoriesController)
      }
    })(),
  ])
  if (version === sessionVersion() && sequence === refreshSequence) schedulePoll()
}

export async function loadMoreTasks(): Promise<void> {
  const cursor = taskStore.nextCursor
  if (!sessionToken.value || !cursor || taskStore.listLoading || taskStore.moreLoading) return
  const version = sessionVersion()
  const sequence = refreshSequence
  const status = taskStore.filter
  const options = listOptions()
  const controller = trackRequest()
  taskStore.moreLoading = true
  taskStore.listError = null
  try {
    const result = await listTasks(10, cursor, controller.signal, status, options)
    if (!isCurrent(version, sequence, controller) || taskStore.nextCursor !== cursor) return
    const ids = new Set(taskStore.items.map(item => item.id))
    for (const item of result.items) {
      if (!ids.has(item.id)) {
        taskStore.items.push(item)
        ids.add(item.id)
      }
    }
    taskStore.nextCursor = result.next_cursor
  } catch (error) {
    if (isCurrent(version, sequence, controller)) taskStore.listError = messageOf(error)
  } finally {
    controllers.delete(controller)
    if (isCurrent(version, sequence, controller)) taskStore.moreLoading = false
  }
}

export function setTaskFilter(status: TaskStatus | null): void {
  if (taskStore.filter === status) return
  taskStore.filter = status
  void refreshTasks()
}

export function setTaskRepository(repository: string | null): void {
  if (taskStore.repository === repository) return
  taskStore.repository = repository
  void refreshTasks()
}

export function setTaskQuery(query: string): void {
  const normalized = query.trim()
  if (taskStore.query === normalized) return
  taskStore.query = normalized
  void refreshTasks()
}

export function setArchivedView(archived: boolean): void {
  if (taskStore.archived === archived) return
  taskStore.archived = archived
  void refreshTasks()
}

export function clearTaskFilters(): void {
  if (!taskStore.filter && !taskStore.repository && !taskStore.query) return
  taskStore.filter = null
  taskStore.repository = null
  taskStore.query = ''
  void refreshTasks()
}

async function mutateTask(task: TaskSummary, action: 'archive' | 'unarchive' | 'delete'): Promise<boolean> {
  if (!sessionToken.value || taskStore.mutationId) return false
  const version = sessionVersion()
  const sequence = refreshSequence
  const controller = trackRequest()
  taskStore.mutationId = task.id
  taskStore.mutationError = null
  let succeeded = false
  try {
    if (action === 'archive') await archiveTask(task.id, task.revision, controller.signal)
    else if (action === 'unarchive') await unarchiveTask(task.id, task.revision, controller.signal)
    else await deleteTask(task.id, task.revision, controller.signal)
    if (!isCurrent(version, sequence, controller)) return false
    succeeded = true
  } catch (error) {
    if (isCurrent(version, sequence, controller)) taskStore.mutationError = messageOf(error)
  } finally {
    controllers.delete(controller)
    if (isCurrent(version, sequence, controller)) taskStore.mutationId = null
  }
  if (succeeded && version === sessionVersion() && sequence === refreshSequence) await refreshTasks()
  return succeeded
}

export function setTaskArchived(task: TaskSummary, archived: boolean): Promise<boolean> {
  return mutateTask(task, archived ? 'archive' : 'unarchive')
}

export function removeTask(task: TaskSummary): Promise<boolean> {
  return mutateTask(task, 'delete')
}

export function setAutoGenerate(id: string): void {
  if (sessionToken.value) autoGenerate.add(id)
}

// Detail-page writes carry the new revision; the list must show it without a refetch.
export function upsertTaskSummary(summary: TaskSummary): void {
  const existing = taskStore.items.find(item => item.id === summary.id)
  if (existing && summary.revision >= existing.revision) Object.assign(existing, summary)
}

export function consumeAutoGenerate(id: string): boolean {
  return autoGenerate.delete(id)
}
