import type { RunDetail, RunEvent, RunProgress, RunStatus, RunSummary, RunUsage } from '../api/runs'

export const RUN_MAX_ROUNDS = 24

export type TimelineTone = 'accent' | 'success' | 'danger' | 'warning' | 'muted'

export interface RunTimelineEntry {
  key: string
  kind: RunEvent['kind']
  event: RunEvent
  title: string
  round: number | null
  path: string | null
  status: string
  tone: TimelineTone
  durationMs: number | null
  usage: RunUsage | null
  hasDetail: boolean
}

export interface RunTimeline {
  phase: string
  round: number | null
  maxRounds: number
  promptTokens: number | null
  completionTokens: number | null
  totalTokens: number | null
  entries: RunTimelineEntry[]
}

function finiteNumber(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) && value >= 0 ? value : null
}

function eventRound(event: RunEvent): number | null {
  const value = event.round ?? event.payload.round
  return typeof value === 'number' && Number.isInteger(value) && value > 0 ? value : null
}

function eventDuration(event: RunEvent): number | null {
  return finiteNumber(event.duration_ms ?? event.payload.duration_ms)
}

function eventUsage(event: RunEvent): RunUsage | null {
  const value = event.usage ?? event.payload.usage
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null
  const usage = value as Record<string, unknown>
  const prompt = finiteNumber(usage.prompt_tokens)
  const completion = finiteNumber(usage.completion_tokens)
  const total = finiteNumber(usage.total_tokens)
  return prompt === null || completion === null || total === null
    ? null
    : { prompt_tokens: prompt, completion_tokens: completion, total_tokens: total }
}

function runSummaryOf(value: RunSummary): RunSummary {
  return {
    id: value.id,
    task_id: value.task_id,
    goal_version: value.goal_version,
    status: value.status,
    cancel_requested: value.cancel_requested,
    created_at: value.created_at,
    started_at: value.started_at,
    finished_at: value.finished_at,
    error: value.error,
  }
}

export function isActiveRunStatus(status: RunStatus): status is 'queued' | 'running' {
  return status === 'queued' || status === 'running'
}

export function appendRunEvents(events: RunEvent[], incoming: RunEvent[]): RunEvent[] {
  if (!incoming.length) return events
  const known = new Set(events.map(event => event.id))
  const additions: RunEvent[] = []
  for (const event of [...incoming].sort((a, b) => a.id - b.id)) {
    if (known.has(event.id)) continue
    known.add(event.id)
    additions.push(event)
  }
  return additions.length ? [...events, ...additions] : events
}

export function lastRunEventId(events: RunEvent[]): number {
  return events.reduce((latest, event) => Math.max(latest, event.id), 0)
}

export function mergeRunSummary(runs: RunSummary[], value: RunSummary): RunSummary[] {
  const summary = runSummaryOf(value)
  return runs.map(run => run.id === summary.id ? summary : run)
}

export function applyRunProgress(detail: RunDetail, progress: RunProgress): RunDetail {
  return {
    ...detail,
    ...runSummaryOf(progress),
    events: appendRunEvents(detail.events, progress.events),
    delivery: progress.delivery,
  }
}

function checkPhase(value: unknown): string {
  if (value === 'setup') return '环境准备'
  if (value === 'baseline') return '修改前检查'
  if (value === 'final') return '修改后检查'
  return '检查'
}

function toolPath(event: RunEvent | undefined): string | null {
  const args = event?.payload.arguments
  if (!args || typeof args !== 'object' || Array.isArray(args)) return null
  const values = args as Record<string, unknown>
  for (const key of ['path', 'cwd', 'project']) {
    const value = values[key]
    if (typeof value === 'string' && value) return value
  }
  return null
}

function toolName(event: RunEvent, start: RunEvent | undefined): string {
  const name = event.payload.name ?? start?.payload.name
  return typeof name === 'string' && name ? name : '未知工具'
}

function toolSuccess(event: RunEvent): boolean | null {
  const nested = event.payload.result
  const result = nested && typeof nested === 'object' && !Array.isArray(nested)
    ? nested as Record<string, unknown>
    : event.payload
  if (typeof result.ok === 'boolean') return result.ok
  if (typeof result.error === 'string' && result.error) return false
  return null
}

function currentPhase(status: RunStatus, events: RunEvent[]): string {
  if (status === 'queued') return '排队等待执行'
  if (!isActiveRunStatus(status)) {
    const phases: Record<Exclude<RunStatus, 'queued' | 'running'>, string> = {
      completed: '执行完成，等待审阅', failed: '执行失败', blocked: '执行已阻塞',
      exhausted: '已达到执行上限', cancelled: '执行已取消', interrupted: '执行已中断',
    }
    return phases[status]
  }
  const latest = events.at(-1)
  if (!latest) return '等待执行事件'
  if (latest.kind === 'tool_start') return `正在执行工具：${toolName(latest, undefined)}`
  if (latest.kind === 'tool_result') return '工具已返回，等待模型响应'
  if (latest.kind === 'assistant') return '模型已响应，等待下一步'
  if (latest.kind === 'check') return `${checkPhase(latest.payload.phase)}已记录`
  if (latest.kind === 'artifact') return '正在整理代码变更与执行报告'
  if (latest.kind === 'context') return '运行环境信息已就绪'
  if (latest.kind === 'state') {
    if (latest.payload.status === 'starting') return `正在${checkPhase(latest.payload.phase)}`
    if (latest.payload.status === 'environment_ready') return '环境已就绪，等待模型执行'
    if (latest.payload.status === 'running') return '正在启动执行环境'
  }
  return '执行中'
}

export function buildRunTimeline(events: RunEvent[], status: RunStatus): RunTimeline {
  const starts = new Map<string, RunEvent>()
  let round: number | null = null
  let promptTokens: number | null = null
  let completionTokens: number | null = null
  let totalTokens: number | null = null

  for (const event of events) {
    if (event.kind === 'tool_start' && typeof event.payload.call_id === 'string') {
      starts.set(event.payload.call_id, event)
    }
    const value = eventRound(event)
    if (value !== null) round = Math.max(round ?? 0, value)
    // Model usage belongs to assistant responses. Tool events may repeat the
    // same round's usage and must not multiply the token totals.
    if (event.kind === 'assistant') {
      const usage = eventUsage(event)
      if (usage) {
        promptTokens = (promptTokens ?? 0) + usage.prompt_tokens
        completionTokens = (completionTokens ?? 0) + usage.completion_tokens
        totalTokens = (totalTokens ?? 0) + usage.total_tokens
      }
    }
  }

  const entries = events.map(event => {
    const callId = typeof event.payload.call_id === 'string' ? event.payload.call_id : ''
    const start = event.kind === 'tool_result' ? starts.get(callId) : undefined
    let title = '执行状态'
    let statusText = ''
    let tone: TimelineTone = 'muted'
    if (event.kind === 'assistant') title = '模型响应'
    if (event.kind === 'context') title = '运行环境信息'
    if (event.kind === 'artifact') title = '代码变更与执行报告'
    if (event.kind === 'state') {
      title = event.payload.status === 'starting'
        ? `${checkPhase(event.payload.phase)}开始`
        : event.payload.status === 'environment_ready' ? '运行环境已就绪' : '执行状态更新'
    }
    if (event.kind === 'tool_start') {
      title = `工具调用 · ${toolName(event, undefined)}`
      statusText = '已发起'
      tone = 'accent'
    }
    if (event.kind === 'tool_result') {
      title = `工具结果 · ${toolName(event, start)}`
      const success = toolSuccess(event)
      statusText = success === null ? '结果已记录' : success ? '成功' : '失败'
      tone = success === null ? 'muted' : success ? 'success' : 'danger'
    }
    if (event.kind === 'check') {
      title = checkPhase(event.payload.phase)
      const exitCode = event.payload.exit_code
      if (typeof exitCode === 'number' && Number.isFinite(exitCode)) {
        statusText = exitCode === 0 ? '通过' : `退出码 ${exitCode}`
        tone = exitCode === 0 ? 'success' : 'danger'
      } else {
        statusText = exitCode === null ? '未完成' : '退出码未知'
      }
    }
    return {
      key: String(event.id), kind: event.kind, event, title, round: eventRound(event),
      path: event.kind === 'tool_start' ? toolPath(event) : event.kind === 'tool_result' ? toolPath(start) : null,
      status: statusText, tone, durationMs: eventDuration(event), usage: eventUsage(event),
      hasDetail: Object.keys(event.payload).length > 0,
    }
  })

  return {
    phase: currentPhase(status, events), round, maxRounds: RUN_MAX_ROUNDS,
    promptTokens, completionTokens, totalTokens, entries,
  }
}

export function boundedEventDetail(payload: Record<string, unknown>, limit = 2000): string {
  let text: string
  try {
    text = JSON.stringify(payload, null, 2) ?? '没有可显示的详情'
  } catch {
    return '详情无法显示'
  }
  const bounded = Math.max(100, Math.floor(limit))
  return text.length <= bounded ? text : `${text.slice(0, bounded)}\n… 详情已截断，可下载完整执行记录。`
}

export function formatDuration(milliseconds: number | null): string {
  if (milliseconds === null) return '耗时未知'
  if (milliseconds < 1000) return `${milliseconds} ms`
  return `${(milliseconds / 1000).toFixed(milliseconds < 10000 ? 1 : 0)} s`
}
