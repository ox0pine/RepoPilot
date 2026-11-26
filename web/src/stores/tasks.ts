import { reactive, watch } from 'vue'
import {
  archiveTask, deleteTask, getTask, getTaskStats, listTaskRepositories, listTasks, unarchiveTask,
  type TaskListOptions, type TaskStats, type TaskStatus, type TaskSummary,
} from '../api/tasks'
import { isUnknownOutcome, messageOf } from '../lib/errors'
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
const readControllers = new Set<AbortController>()
const autoGenerate = new Set<string>()
let refreshSequence = 0
let activeMutation: AbortController | null = null

function abortRequests(): void {
  for (const controller of controllers) controller.abort()
  controllers.clear()
  readControllers.clear()
}

function abortReadRequests(): void {
  for (const controller of readControllers) {
    controller.abort()
    controllers.delete(controller)
  }
  readControllers.clear()
}

function trackRequest(mutation = false): AbortController {
  const controller = new AbortController()
  controllers.add(controller)
  if (!mutation) readControllers.add(controller)
  return controller
}

function releaseRequest(controller: AbortController): void {
  controllers.delete(controller)
  readControllers.delete(controller)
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

function hasActiveTask(item: TaskSummary): boolean {
  return item.status === 'generating'
    || item.latest_run?.status === 'queued' || item.latest_run?.status === 'running'
    || item.latest_run?.delivery_status === 'delivering'
}

function mergeTaskSummary(summary: TaskSummary): void {
  const existing = taskStore.items.find(item => item.id === summary.id)
  if (existing && summary.revision >= existing.revision) Object.assign(existing, summary)
}

// Poll only loaded work that can still change without a task-list action.
function schedulePoll(): void {
  stopPoll()
  const active = taskStore.items.some(hasActiveTask)
  if (!sessionToken.value || !active) return
  const version = sessionVersion()
  const sequence = refreshSequence
  pollTimer = setTimeout(() => {
    pollTimer = undefined
    if (version === sessionVersion() && sequence === refreshSequence) void pollTaskState()
  }, POLL_INTERVAL)
}

// Refresh the first page without reordering or truncating loaded cursor pages.
// Active tasks outside that page are fetched by ID, rather than requesting every
// historical page on every poll.
async function pollTaskState(): Promise<void> {
  const version = sessionVersion()
  const sequence = refreshSequence
  const status = taskStore.filter
  const options = listOptions()
  const activeIds = taskStore.items.filter(hasActiveTask).map(item => item.id)
  const listController = trackRequest()
  const statsController = trackRequest()
  const covered = new Set<string>()
  await Promise.all([
    (async () => {
      try {
        const result = await listTasks(10, null, listController.signal, status, options)
        if (!isCurrent(version, sequence, listController)) return
        for (const item of result.items) {
          covered.add(item.id)
          mergeTaskSummary(item)
        }
      } catch {
        // Active IDs are still fetched when the first-page request fails.
      } finally {
        releaseRequest(listController)
      }
      if (version !== sessionVersion() || sequence !== refreshSequence) return
      await Promise.all(activeIds.filter(id => !covered.has(id)).map(async id => {
        const controller = trackRequest()
        try {
          const result = await getTask(id, controller.signal)
          if (isCurrent(version, sequence, controller)) mergeTaskSummary(result)
        } catch {
          // A poll is best effort; the refresh button reports real errors.
        } finally {
          releaseRequest(controller)
        }
      }))
      // Status transitions can remove a row from a filtered view. Never use the
      // first page as the complete membership set for already-loaded pages.
      if (status !== null && version === sessionVersion() && sequence === refreshSequence) {
        taskStore.items = taskStore.items.filter(item => item.status === status)
      }
    })(),
    (async () => {
      try {
        const result = await getTaskStats(statsController.signal, options.archived)
        if (isCurrent(version, sequence, statsController)) taskStore.stats = result
      } catch {
        // Ignore; the next poll or a manual refresh will pick it up.
      } finally {
        releaseRequest(statsController)
      }
    })(),
  ])
  if (version === sessionVersion() && sequence === refreshSequence) schedulePoll()
}

export function resetTasks(): void {
  refreshSequence += 1
  stopPoll()
  abortRequests()
  activeMutation = null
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
  abortReadRequests()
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
        releaseRequest(listController)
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
        releaseRequest(statsController)
      }
    })(),
    (async () => {
      try {
        const result = await listTaskRepositories(repositoriesController.signal, options.archived)
        if (isCurrent(version, sequence, repositoriesController)) taskStore.repositories = result
      } catch {
        // Repository options are refreshed with the list; keep the current options on failure.
      } finally {
        releaseRequest(repositoriesController)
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
    releaseRequest(controller)
    if (isCurrent(version, sequence, controller)) taskStore.moreLoading = false
  }
  if (version === sessionVersion() && sequence === refreshSequence) schedulePoll()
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
  const controller = trackRequest(true)
  activeMutation = controller
  taskStore.mutationId = task.id
  taskStore.mutationError = null
  let succeeded = false
  let reconcile = false
  try {
    if (action === 'archive') await archiveTask(task.id, task.revision, controller.signal)
    else if (action === 'unarchive') await unarchiveTask(task.id, task.revision, controller.signal)
    else await deleteTask(task.id, task.revision, controller.signal)
    if (activeMutation !== controller || version !== sessionVersion()) return false
    succeeded = true
    reconcile = true
  } catch (error) {
    if (activeMutation === controller && version === sessionVersion()) {
      taskStore.mutationError = isUnknownOutcome(error)
        ? '暂时无法确认操作结果，请先刷新任务列表，避免重复操作。'
        : messageOf(error)
      reconcile = true
    }
  } finally {
    releaseRequest(controller)
    if (activeMutation === controller) {
      activeMutation = null
      taskStore.mutationId = null
    }
  }
  // A refresh may have advanced the list generation while this write was in
  // flight. A settled write still needs its own same-session reconciliation.
  if (reconcile && version === sessionVersion()) await refreshTasks()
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
  mergeTaskSummary(summary)
}

export function consumeAutoGenerate(id: string): boolean {
  return autoGenerate.delete(id)
}
