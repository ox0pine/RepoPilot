<script lang="ts">
import { computed, ref, watch, type Ref } from 'vue'
import type { RunDetail } from '../api/runs'
import { nextDiffLineCount, parsePatch, visibleDiffHunks, type DiffFile } from '../lib/patch'
import { buildRunTimeline } from '../lib/runProgress'

export function createRunPresentation(detail: Ref<RunDetail | null>) {
  const patch = computed(() => detail.value?.patch ?? '')
  const diffFiles = computed(() => parsePatch(patch.value))
  const diffStats = computed(() => diffFiles.value.reduce((total, file) => ({ add: total.add + file.add, del: total.del + file.del }), { add: 0, del: 0 }))
  const timeline = computed(() => buildRunTimeline(detail.value?.events ?? [], detail.value?.status ?? 'queued'))
  const expandedFiles = ref<Set<string>>(new Set())
  const visibleLines = ref<Record<string, number>>({})
  const expandedEventDetails = ref<Set<string>>(new Set())
  const fileNavigationOpen = ref(false)

  function isFileExpanded(key: string): boolean { return expandedFiles.value.has(key) }
  function visibleHunks(file: DiffFile, key: string) {
    return visibleDiffHunks(file, visibleLines.value[key] ?? Math.min(300, file.lineCount))
  }
  function toggleFile(key: string, lineCount: number): void {
    const next = new Set(expandedFiles.value)
    if (next.has(key)) next.delete(key)
    else {
      next.add(key)
      if (visibleLines.value[key] === undefined) visibleLines.value = { ...visibleLines.value, [key]: Math.min(300, lineCount) }
    }
    expandedFiles.value = next
  }
  function showMoreLines(key: string, file: DiffFile): void {
    visibleLines.value = { ...visibleLines.value, [key]: nextDiffLineCount(visibleLines.value[key] ?? 300, file.lineCount) }
  }
  function toggleEventDetails(key: string, event: Event): void {
    const next = new Set(expandedEventDetails.value)
    if ((event.target as HTMLDetailsElement).open) next.add(key)
    else next.delete(key)
    expandedEventDetails.value = next
  }
  function toggleFileNavigation(event: Event): void {
    fileNavigationOpen.value = (event.target as HTMLDetailsElement).open
  }
  function resetPatchView(): void {
    expandedFiles.value = new Set()
    visibleLines.value = {}
    expandedEventDetails.value = new Set()
    fileNavigationOpen.value = false
  }
  // Multiple sources compare each value; replacing detail with identical id and
  // patch must not collapse the review UI. The intermediate computed likewise
  // shields the parser from detail replacements that only carry new events.
  watch([() => detail.value?.id, () => detail.value?.patch], resetPatchView)

  return {
    diffFiles, diffStats, timeline, expandedFiles, visibleLines, expandedEventDetails,
    fileNavigationOpen, isFileExpanded, visibleHunks, toggleFile, showMoreLines,
    toggleEventDetails, toggleFileNavigation,
  }
}
</script>

<script setup lang="ts">
import { nextTick, onBeforeUnmount } from 'vue'
import { NButton } from 'naive-ui'
import { cancelRun, createDelivery, createRun, getRunDetail, getRunProgress, listRuns, type RunProgress, type RunStatus, type RunSummary } from '../api/runs'
import { sessionToken, sessionVersion } from '../stores/session'
import { formatDateTime } from '../lib/time'
import { isConflict, isUnknownOutcome, messageOf } from '../lib/errors'
import { createRequestGate } from '../lib/liveRequest'
import { applyRunProgress, boundedEventDetail, formatDuration, isActiveRunStatus, lastRunEventId, mergeRunSummary } from '../lib/runProgress'

const props = defineProps<{ taskId: string; revision: number; goalVersion: number; approved: boolean }>()
const emit = defineEmits<{ changed: []; active: [value: boolean] }>()
const runs = ref<RunSummary[]>([])
const selectedId = ref('')
const detail = ref<RunDetail | null>(null)
const readError = ref('')
const actionError = ref('')
const loading = ref(false)
const busy = ref<'start' | 'cancel' | 'delivery' | null>(null)
const known = ref(false)
const uncertain = ref(false)
let sequence = 0
let detailSequence = 0
let timer: ReturnType<typeof setTimeout> | undefined
const gate = createRequestGate(() => props.taskId)
const activeRun = computed(() => runs.value.find(run => isActiveRunStatus(run.status)))
const guarded = computed(() => !known.value || !!activeRun.value || uncertain.value || !!readError.value || !!busy.value)
const labels: Record<RunStatus, string> = { queued: '排队中', running: '执行中', completed: '检查通过，待审阅', failed: '执行失败', blocked: '需要处理', exhausted: '已达执行上限', cancelled: '已取消', interrupted: '执行中断' }
const tones: Record<RunStatus, string> = { queued: 'accent', running: 'accent', completed: 'success', failed: 'danger', blocked: 'warning', exhausted: 'warning', cancelled: 'muted', interrupted: 'warning' }
const canStart = computed(() => props.approved && !guarded.value)
function isRecord(value: unknown): value is Record<string, unknown> {
  return !!value && typeof value === 'object' && !Array.isArray(value)
}
const environment = computed(() => {
  const events = detail.value?.events ?? []
  for (let index = events.length - 1; index >= 0; index--) {
    const event = events[index]!
    if (event.kind !== 'context') continue
    const value = event.payload.environment
    return isRecord(value) ? value : null
  }
  return null
})
const environmentProjects = computed(() => {
  const projects = environment.value?.projects
  return Array.isArray(projects) ? projects.filter(isRecord) : []
})
const passedChecks = computed(() => detail.value?.checks.filter(entry => entry.exit_code === 0).length ?? 0)

const {
  diffFiles, diffStats, timeline, expandedFiles, visibleLines, expandedEventDetails,
  fileNavigationOpen, isFileExpanded, visibleHunks, toggleFile, showMoreLines,
  toggleEventDetails, toggleFileNavigation,
} = createRunPresentation(detail)
const progressCursors = new Map<string, number>()

function fileKey(index: number): string { return `${selectedId.value}:${index}` }
async function jumpToFile(index: number): Promise<void> {
  const key = fileKey(index)
  const file = diffFiles.value[index]
  if (!file) return
  if (!expandedFiles.value.has(key)) toggleFile(key, file.lineCount)
  await nextTick()
  document.getElementById(`run-diff-${selectedId.value}-${index}`)?.scrollIntoView({ block: 'start', behavior: 'smooth' })
}
function formatTokens(value: number | null): string { return value === null ? '未知' : value.toLocaleString('zh-CN') }
function checkTone(exitCode: number | null): string {
  return exitCode === null ? 'muted' : exitCode === 0 ? 'success' : 'danger'
}
function checkLabel(exitCode: number | null): string {
  return exitCode === null ? '未完成' : exitCode === 0 ? '通过' : `退出码 ${exitCode}`
}
function stop(): void { if (timer !== undefined) clearTimeout(timer); timer = undefined }
function reset(): void {
  sequence++; detailSequence++; stop()
  progressCursors.clear()
  gate.reset()
}
function schedule(): void {
  stop()
  if (
    sessionToken.value && !readError.value && !busy.value
    && (activeRun.value || detail.value?.delivery?.status === 'delivering')
  ) {
    timer = setTimeout(() => { void poll() }, 2000)
  }
}
function merge(value: RunDetail): void {
  if (value.task_id !== props.taskId) return
  // A late read must not move a confirmed terminal state back to running.
  if (value.id === selectedId.value && detail.value?.id === value.id && !isActiveRunStatus(detail.value.status) && isActiveRunStatus(value.status)) return
  runs.value = mergeRunSummary(runs.value, value)
  if (value.id !== selectedId.value) return
  detail.value = value
  progressCursors.set(value.id, lastRunEventId(value.events))
}
function mergeProgress(value: RunProgress): void {
  if (value.task_id !== props.taskId) return
  if (value.id === selectedId.value && detail.value?.id === value.id && !isActiveRunStatus(detail.value.status) && isActiveRunStatus(value.status)) return
  runs.value = mergeRunSummary(runs.value, value)
  const cursor = Math.max(progressCursors.get(value.id) ?? 0, lastRunEventId(value.events))
  progressCursors.set(value.id, cursor)
  if (value.id === selectedId.value && detail.value?.id === value.id) {
    detail.value = applyRunProgress(detail.value, value)
    progressCursors.set(value.id, lastRunEventId(detail.value.events))
  }
}
async function readSelected(): Promise<void> {
  const id = selectedId.value
  if (!id) return
  const ctx = gate.open()
  const order = ++detailSequence
  try {
    const value = await getRunDetail(ctx.id, id, ctx.controller.signal)
    if (ctx.current() && order === detailSequence && id === selectedId.value) merge(value)
  } catch (error) {
    if (ctx.current() && order === detailSequence) { readError.value = messageOf(error); stop() }
  } finally { gate.release(ctx.controller) }
}
async function poll(): Promise<void> {
  stop()
  const target = activeRun.value ?? (
    detail.value?.delivery?.status === 'delivering' ? detail.value : null
  )
  if (!sessionToken.value || !target || readError.value || busy.value) return
  const targetId = target.id
  const readTerminalDetail = isActiveRunStatus(target.status)
  const ctx = gate.open()
  const order = ++detailSequence
  try {
    let after = selectedId.value === targetId && detail.value?.id === targetId
      ? lastRunEventId(detail.value.events)
      : progressCursors.get(targetId) ?? 0
    while (true) {
      const progress = await getRunProgress(ctx.id, targetId, after, ctx.controller.signal)
      if (!ctx.current() || order !== detailSequence) return
      mergeProgress(progress)
      const nextAfter = Math.max(after, lastRunEventId(progress.events))
      if (!isActiveRunStatus(progress.status)) {
        if (readTerminalDetail && selectedId.value === targetId) {
          // Only an execution transition needs the full detail (and its Patch).
          const value = await getRunDetail(ctx.id, targetId, ctx.controller.signal)
          if (ctx.current() && order === detailSequence && selectedId.value === targetId) merge(value)
        }
        if (progress.delivery?.status !== 'delivering') return
      }
      if (!progress.has_more_events) return
      // A compliant non-empty page always advances. If a server is transiently
      // inconsistent, yield to the normal timer instead of spinning forever.
      if (nextAfter === after) return
      after = nextAfter
    }
  } catch (error) {
    if (ctx.current() && order === detailSequence) { readError.value = messageOf(error); stop() }
  } finally {
    gate.release(ctx.controller)
    if (ctx.current() && order === detailSequence) schedule()
  }
}
async function refresh(): Promise<void> {
  if (!sessionToken.value) return
  stop()
  const ctx = gate.open()
  const order = ++sequence
  detailSequence++
  loading.value = true
  try {
    const values = await listRuns(ctx.id, ctx.controller.signal)
    if (!ctx.current() || order !== sequence) return
    runs.value = values
    known.value = true
    uncertain.value = false
    readError.value = ''
    if (!selectedId.value && values[0]) selectedId.value = values[0].id
    await readSelected()
  } catch (error) {
    if (ctx.current() && order === sequence) readError.value = messageOf(error)
  } finally {
    gate.release(ctx.controller)
    if (ctx.current() && order === sequence) { loading.value = false; schedule() }
  }
}
async function select(id: string): Promise<void> {
  if (selectedId.value === id || busy.value) return
  sequence++; detailSequence++; stop()
  gate.reset()
  const epoch = gate.version()
  loading.value = false
  selectedId.value = id
  detail.value = null
  readError.value = ''
  await readSelected()
  if (epoch === gate.version() && selectedId.value === id) schedule()
}
async function mutate(action: 'start' | 'cancel'): Promise<void> {
  if (busy.value || (action === 'start' && !canStart.value) || (action === 'cancel' && (!detail.value || !isActiveRunStatus(detail.value.status)))) return
  const ctx = gate.open()
  const cancelId = detail.value?.id
  busy.value = action
  stop()
  // Invalidate older GETs before the state-changing request.
  sequence++; detailSequence++
  actionError.value = ''
  try {
    const value = action === 'start'
      ? await createRun(ctx.id, { expected_revision: props.revision, goal_version: props.goalVersion }, ctx.controller.signal)
      : await cancelRun(ctx.id, cancelId!, ctx.controller.signal)
    if (!ctx.current()) return
    if (action === 'start') selectedId.value = value.id
    merge(value)
    runs.value = [value, ...runs.value.filter(run => run.id !== value.id)].sort((a, b) => b.created_at.localeCompare(a.created_at)).slice(0, 50)
    emit('changed')
    await refresh()
  } catch (error) {
    if (!ctx.current()) return
    const conflict = isConflict(error)
    const unknown = isUnknownOutcome(error)
    actionError.value = conflict ? '执行状态已更新，请刷新记录后再操作。' : unknown ? '暂时无法确认操作结果，请先刷新记录，避免重复提交。' : messageOf(error)
    uncertain.value = unknown
    emit('changed')
    // Only read to reconcile; never retry a POST automatically.
    await refresh()
  } finally {
    gate.release(ctx.controller)
    if (ctx.current()) { busy.value = null; schedule() }
  }
}
async function deliver(): Promise<void> {
  if (busy.value || !detail.value || detail.value.status !== 'completed' || !detail.value.patch) return
  const existing = detail.value.delivery
  if (existing && existing.status !== 'failed') return
  const ctx = gate.open()
  const runId = detail.value.id
  busy.value = 'delivery'
  actionError.value = ''
  sequence++; detailSequence++
  try {
    const delivery = await createDelivery(ctx.id, runId, {}, ctx.controller.signal)
    if (!ctx.current() || detail.value?.id !== runId) return
    detail.value = { ...detail.value, delivery }
  } catch (error) {
    if (!ctx.current()) return
    const unknown = isUnknownOutcome(error)
    actionError.value = unknown
      ? '暂时无法确认分支是否已提交。请先刷新记录；再次提交会核对原分支，不会覆盖其他变更。'
      : messageOf(error)
    uncertain.value = unknown
    await refresh()
  } finally {
    gate.release(ctx.controller)
    if (ctx.current()) { busy.value = null; schedule() }
  }
}
function download(extension: 'patch' | 'json'): void {
  if (!detail.value) return
  const body = extension === 'patch' ? detail.value.patch : JSON.stringify(detail.value, null, 2)
  const url = URL.createObjectURL(new Blob([body], { type: extension === 'patch' ? 'text/plain;charset=utf-8' : 'application/json;charset=utf-8' }))
  const anchor = document.createElement('a')
  anchor.href = url; anchor.download = `repopilot-${detail.value.id}.${extension}`
  anchor.click()
  setTimeout(() => URL.revokeObjectURL(url), 1000)
}
watch(guarded, value => emit('active', value), { immediate: true, flush: 'sync' })
watch(() => [props.taskId, sessionVersion()] as const, () => {
  reset()
  runs.value = []; detail.value = null; selectedId.value = ''; known.value = false
  readError.value = ''; actionError.value = ''; uncertain.value = false; busy.value = null; loading.value = false
  void refresh()
}, { immediate: true, flush: 'sync' })
onBeforeUnmount(() => { reset(); emit('active', false) })
</script>

<template>
  <section class="run-panel" aria-labelledby="run-heading">
    <header class="panel-header">
      <h2 id="run-heading">执行</h2>
      <div class="panel-actions">
        <NButton v-if="detail && isActiveRunStatus(detail.status)" size="small" :disabled="detail.cancel_requested || !!busy" :loading="busy === 'cancel'" @click="mutate('cancel')">取消执行</NButton>
        <NButton v-else-if="approved && !activeRun" size="small" :type="runs.length ? 'default' : 'primary'" :disabled="!canStart" :loading="busy === 'start'" @click="mutate('start')">{{ runs.length ? '重新执行' : '开始执行' }}</NButton>
        <NButton size="small" quaternary :disabled="!!busy" :loading="loading" @click="refresh">刷新</NButton>
      </div>
    </header>
    <p class="panel-note">
      每次执行都从任务的基准版本开始，不保留上次执行中的修改。
      <span v-if="!approved">批准方案后才能执行。</span>
      <span v-else-if="guarded && !activeRun">请等待当前操作完成，或刷新执行记录。</span>
    </p>
    <div v-if="actionError" class="notice is-warning" role="alert">{{ actionError }}</div>
    <div v-if="readError" class="notice is-warning" role="alert">无法加载执行记录：{{ readError }}。当前内容可能不是最新状态，请刷新后再操作。</div>

    <p v-if="known && !runs.length" class="empty-note">还没有执行记录。</p>
    <nav v-if="runs.length > 1" class="run-list" aria-label="执行记录">
      <button v-for="run in runs" :key="run.id" type="button" :disabled="!!busy" :aria-pressed="selectedId === run.id" @click="select(run.id)">
        <span class="status" :data-tone="tones[run.status]">{{ run.cancel_requested && isActiveRunStatus(run.status) ? '正在停止' : labels[run.status] }}</span>
        <span class="run-when"><span class="ident">v{{ run.goal_version }}</span>{{ formatDateTime(run.created_at) }}</span>
      </button>
    </nav>

    <article v-if="detail" class="run-detail" aria-label="选中执行的详情">
      <header class="detail-header">
        <h3>{{ detail.cancel_requested && isActiveRunStatus(detail.status) ? '正在停止' : labels[detail.status] }}</h3>
        <span class="detail-meta"><span class="ident">v{{ detail.goal_version }}</span>{{ detail.started_at ? formatDateTime(detail.started_at) : '尚未开始' }}</span>
      </header>
      <p v-if="isActiveRunStatus(detail.status)" class="panel-note">离开页面后任务仍会继续。取消后，请等待状态更新。</p>
      <p v-if="detail.error" class="notice is-warning" role="alert">{{ detail.error }}</p>

      <section class="review-block progress-block" aria-labelledby="progress-title">
        <div class="block-header">
          <h4 id="progress-title">实时执行进度</h4>
          <span class="block-meta num">{{ detail.events.length }} 条事件</span>
        </div>
        <div class="progress-summary">
          <div><span>当前阶段</span><strong>{{ timeline.phase }}</strong></div>
          <div><span>轮次</span><strong class="num">{{ timeline.round === null ? '未知' : timeline.round }} / {{ timeline.maxRounds }}</strong></div>
          <div><span>累计输入</span><strong class="num">{{ formatTokens(timeline.promptTokens) }} <small>Token</small></strong></div>
        </div>
        <p class="token-summary num">
          Token 汇总（已上报）：输入 {{ formatTokens(timeline.promptTokens) }} · 输出 {{ formatTokens(timeline.completionTokens) }} · 合计 {{ formatTokens(timeline.totalTokens) }}
        </p>
        <p v-if="!timeline.entries.length" class="muted">执行事件到达后，工具调用、检查结果和 Token 用量会显示在这里。</p>
        <ol v-else class="run-timeline">
          <li v-for="entry in timeline.entries" :key="entry.key" class="timeline-event">
            <div class="timeline-event-head">
              <strong>{{ entry.title }}</strong>
              <span v-if="entry.round !== null" class="event-round">第 {{ entry.round }} 轮</span>
              <time :datetime="entry.event.created_at">{{ formatDateTime(entry.event.created_at) }}</time>
            </div>
            <div v-if="entry.status || entry.path || entry.durationMs !== null || entry.usage" class="timeline-event-meta">
              <span v-if="entry.status" class="status" :data-tone="entry.tone">{{ entry.status }}</span>
              <code v-if="entry.path" class="event-path">{{ entry.path }}</code>
              <span v-if="entry.durationMs !== null || entry.kind === 'tool_result'">{{ formatDuration(entry.durationMs) }}</span>
              <span v-if="entry.kind === 'assistant' && entry.usage">本轮输入 {{ formatTokens(entry.usage?.prompt_tokens ?? null) }} · 输出 {{ formatTokens(entry.usage?.completion_tokens ?? null) }}</span>
            </div>
            <details v-if="entry.hasDetail" class="event-details" :open="expandedEventDetails.has(entry.key)" @toggle="toggleEventDetails(entry.key, $event)">
              <summary>查看有界详情</summary>
              <pre v-if="expandedEventDetails.has(entry.key)">{{ boundedEventDetail(entry.event.payload) }}</pre>
            </details>
          </li>
        </ol>
      </section>

      <section class="review-block" aria-labelledby="patch-title">
        <div class="block-header">
          <h4 id="patch-title">代码变更</h4>
          <span v-if="diffFiles.length" class="diff-stats"><span class="add">+{{ diffStats.add }}</span><span class="del">−{{ diffStats.del }}</span></span>
          <NButton size="small" quaternary :disabled="!detail.patch" @click="download('patch')">下载补丁</NButton>
        </div>
        <details v-if="diffFiles.length" class="diff-navigation" :open="fileNavigationOpen" @toggle="toggleFileNavigation">
          <summary>文件导航（{{ diffFiles.length }}）</summary>
          <nav v-if="fileNavigationOpen" aria-label="跳转到补丁文件">
            <button v-for="(file, index) in diffFiles" :key="fileKey(index)" type="button" @click="jumpToFile(index)">
              <span>{{ file.path }}</span><span v-if="file.binary">二进制</span><span v-else>+{{ file.add }} / −{{ file.del }}</span>
            </button>
          </nav>
        </details>
        <div v-if="diffFiles.length" class="diff" tabindex="0" aria-label="代码变更补丁">
          <section v-for="(file, fileIndex) in diffFiles" :id="`run-diff-${selectedId}-${fileIndex}`" :key="fileKey(fileIndex)" class="diff-file">
            <button type="button" class="diff-file-head" :aria-expanded="isFileExpanded(fileKey(fileIndex))" :aria-controls="`run-diff-body-${selectedId}-${fileIndex}`" @click="toggleFile(fileKey(fileIndex), file.lineCount)">
              <span class="diff-path">{{ file.path }}</span>
              <span class="diff-stats"><span class="add">+{{ file.add }}</span><span class="del">−{{ file.del }}</span></span>
              <span class="diff-fold">{{ isFileExpanded(fileKey(fileIndex)) ? '收起' : file.binary ? '查看信息' : '展开' }}</span>
            </button>
            <div v-if="isFileExpanded(fileKey(fileIndex))" :id="`run-diff-body-${selectedId}-${fileIndex}`" class="diff-file-body">
              <p v-if="file.meta" class="diff-meta">{{ file.meta }}</p>
              <p v-if="file.binary" class="diff-binary">二进制文件没有可逐行展示的内容；完整数据保留在下载的补丁中。</p>
              <section v-for="(hunk, hunkIndex) in visibleHunks(file, fileKey(fileIndex))" :key="hunkIndex" class="diff-hunk">
                <p class="diff-hunk-head">{{ hunk.header }}</p>
                <div v-for="(line, lineIndex) in hunk.lines" :key="lineIndex" class="diff-line" :class="line.kind">
                  <span class="diff-gutter">
                    <span class="diff-no">{{ line.oldNo ?? '' }}</span>
                    <span class="diff-no">{{ line.newNo ?? '' }}</span>
                    <span class="diff-no diff-no-compact">{{ line.newNo ?? line.oldNo ?? '' }}</span>
                    <span class="diff-sign">{{ line.kind === 'add' ? '+' : line.kind === 'del' ? '−' : line.kind === 'ctx' ? ' ' : '' }}</span>
                  </span>
                  <code class="diff-code">{{ line.text }}</code>
                </div>
              </section>
              <div v-if="(visibleLines[fileKey(fileIndex)] ?? 300) < file.lineCount" class="diff-more">
                <NButton size="small" quaternary @click="showMoreLines(fileKey(fileIndex), file)">继续显示 {{ Math.min(300, file.lineCount - (visibleLines[fileKey(fileIndex)] ?? 300)) }} 行</NButton>
                <span class="num">已显示 {{ visibleLines[fileKey(fileIndex)] ?? 300 }} / {{ file.lineCount }} 行</span>
              </div>
            </div>
          </section>
        </div>
        <p v-else class="muted">暂无可展示的代码变更，请结合执行报告查看原因。</p>
      </section>

      <section class="review-block" aria-labelledby="checks-title">
        <div class="block-header">
          <h4 id="checks-title">检查</h4>
          <span v-if="detail.checks.length" class="block-meta num">{{ passedChecks }} / {{ detail.checks.length }} 通过</span>
        </div>
        <p v-if="!detail.checks.length" class="muted">检查开始后，结果会显示在这里。</p>
        <details v-for="(entry, index) in detail.checks" :key="index" class="check-record" :open="entry.exit_code !== 0">
          <summary>
            <span class="check-phase">{{ entry.phase === 'setup' ? '环境准备' : entry.phase === 'baseline' ? '修改前' : '修改后' }}</span>
            <code class="check-command">{{ entry.command }}</code>
            <span class="status" :data-tone="checkTone(entry.exit_code)">{{ checkLabel(entry.exit_code) }}</span>
          </summary>
          <pre>{{ entry.output || '没有输出' }}</pre>
          <p v-if="entry.truncated" class="muted">内容较长，仅显示部分输出。</p>
        </details>
        <details class="check-config">
          <summary>检查命令与运行环境</summary>
          <h5>检查命令</h5>
          <pre>{{ detail.check_command || '尚未选择检查命令' }}</pre>
          <h5>环境准备命令</h5>
          <pre>{{ detail.setup_command || '暂无准备记录' }}</pre>
          <p class="muted">系统自动准备依赖和代码分析工具。准备期间可能联网安装依赖，代码修改阶段保持离线。</p>
          <template v-if="environment">
            <h5>环境状态</h5>
            <p>{{ environment.ready === true ? '已就绪' : environment.ready === false ? '未就绪' : '尚未确认' }}</p>
            <section v-for="(project, index) in environmentProjects" :key="index" class="environment-project">
              <h5>{{ project.root || '.' }} · {{ project.language || '尚未识别语言' }}</h5>
              <dl>
                <dt>状态</dt><dd>{{ project.ready === true ? '已准备' : project.ready === false ? '未就绪' : '尚未确认' }}</dd>
                <dt>解释器</dt><dd>{{ project.interpreter || '不适用 / 尚未解析' }}</dd>
                <dt>Python / Node 版本</dt><dd>{{ project.python_version || '—' }} / {{ project.node_version || '—' }}</dd>
                <dt>包管理器</dt><dd>{{ project.package_manager || '—' }}</dd>
                <dt>TypeScript SDK</dt><dd>{{ project.typescript_sdk || '—' }}</dd>
              </dl>
              <p v-if="project.blocked_reason" class="notice is-warning">{{ project.blocked_reason }}</p>
              <pre>{{ JSON.stringify(project.servers ?? project.server_argv ?? {}, null, 2) }}</pre>
            </section>
            <details><summary>完整环境数据</summary><pre>{{ JSON.stringify(environment, null, 2) }}</pre></details>
          </template>
          <p v-else class="muted">运行环境尚未准备。</p>
        </details>
      </section>

      <section class="review-block" aria-labelledby="report-title">
        <div class="block-header"><h4 id="report-title">执行报告</h4></div>
        <div class="report-body">{{ detail.report || '执行结束后可查看报告。' }}</div>
      </section>

      <section class="delivery-block" aria-labelledby="delivery-title">
        <div class="block-header"><h4 id="delivery-title">交付到修复分支</h4></div>
        <p class="muted">推送到你的 GitHub 仓库中的独立修复分支。默认分支不会改变，合并由你在 GitHub 上完成。</p>
        <template v-if="detail.delivery">
          <p v-if="detail.delivery.status === 'delivering'" class="panel-note" role="status">
            正在创建 Commit 并推送到固定修复分支。离开页面后交付仍会继续，这里将自动更新结果。
          </p>
          <div v-else-if="detail.delivery.status === 'failed'" class="notice is-warning" role="alert">
            交付失败：{{ detail.delivery.error || '结果未知，请手动重试以核对同一分支。' }}
          </div>
          <dl>
            <dt>分支</dt>
            <dd>
              <a v-if="detail.delivery.branch_url" :href="detail.delivery.branch_url" target="_blank" rel="noopener noreferrer">{{ detail.delivery.branch }}</a>
              <code v-else>{{ detail.delivery.branch }}</code>
            </dd>
            <dt>Commit 信息</dt><dd><code>{{ detail.delivery.commit_message }}</code></dd>
            <template v-if="detail.delivery.commit_sha">
              <dt>Commit</dt><dd><code>{{ detail.delivery.commit_sha }}</code></dd>
            </template>
          </dl>
          <NButton v-if="detail.delivery.status === 'completed' && detail.delivery.compare_url" tag="a" :href="detail.delivery.compare_url" target="_blank" rel="noopener noreferrer" type="primary">在 GitHub 审阅变更</NButton>
          <NButton v-else-if="detail.delivery.status === 'failed'" type="primary" :disabled="!!busy" :loading="busy === 'delivery'" @click="deliver">重试提交同一分支</NButton>
          <NButton v-else type="primary" loading disabled>正在提交修复分支</NButton>
        </template>
        <div v-else class="delivery-actions">
          <NButton type="primary" :disabled="detail.status !== 'completed' || !detail.patch || !!busy" :loading="busy === 'delivery'" @click="deliver">提交修复分支</NButton>
          <p class="muted">需要检查通过、有代码变更，且 GitHub token 具有仓库写入权限。</p>
        </div>
      </section>

      <details class="run-raw">
        <summary>执行信息</summary>
        <dl>
          <dt>执行编号</dt><dd><code>{{ detail.id }}</code></dd>
          <dt>方案版本</dt><dd><span class="ident">v{{ detail.goal_version }}</span></dd>
          <dt>运行镜像</dt><dd>{{ detail.image }} / {{ detail.image_id || '尚未准备' }}</dd>
          <dt>开始 / 结束</dt><dd class="num">{{ detail.started_at ? formatDateTime(detail.started_at) : '尚未开始' }} / {{ detail.finished_at ? formatDateTime(detail.finished_at) : '尚未结束' }}</dd>
        </dl>
        <div class="raw-actions"><NButton size="small" @click="download('json')">下载完整执行记录（含事件 JSON）</NButton></div>
      </details>
    </article>
  </section>
</template>

<style scoped>
.run-panel { min-width: 0; margin: 24px 0; padding: 20px; border: 1px solid var(--border); border-radius: 12px; background: var(--surface); overflow-wrap: anywhere; }
.panel-header { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 12px; }
h2 { margin: 0; font-size: 15px; font-weight: 500; }
.panel-actions { display: flex; align-items: center; gap: 8px; }
.panel-note { margin: 8px 0 0; color: var(--text-secondary); font-size: 13px; line-height: 1.7; }
.panel-note span { color: var(--text-muted); }
.empty-note { margin: 16px 0 0; color: var(--text-muted); font-size: 13px; }
.notice { padding: 12px; margin: 16px 0 0; border-radius: 8px; font-size: 13px; white-space: pre-wrap; }
.notice.is-warning { background: var(--warning-bg); color: var(--warning-text); }
.run-list { display: flex; flex-wrap: wrap; gap: 8px; padding: 0; margin: 16px 0 0; list-style: none; }
.run-list button { display: flex; flex-direction: column; gap: 2px; padding: 8px 12px; border: 1px solid var(--border); border-radius: 8px; background: var(--surface); color: var(--text-muted); font: inherit; font-size: 12px; text-align: left; cursor: pointer; }
.run-list button:hover { background: var(--surface-hover); }
.run-list button[aria-pressed="true"] { border-color: var(--text-muted); background: var(--surface-hover); }
.run-when { display: flex; align-items: center; gap: 8px; font-variant-numeric: tabular-nums; }
.run-list button:focus-visible, summary:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
.run-detail { margin-top: 16px; padding-top: 16px; border-top: 1px solid var(--border-soft); }
.detail-header { display: flex; align-items: baseline; flex-wrap: wrap; gap: 8px 12px; }
h3 { margin: 0; font-size: 15px; font-weight: 500; }
.detail-meta { display: flex; align-items: center; gap: 8px; color: var(--text-muted); font-size: 12px; font-variant-numeric: tabular-nums; }
.review-block { margin-top: 24px; }
.block-header { display: flex; align-items: center; gap: 8px; margin-bottom: 8px; }
.block-header > h4 { margin-right: 0; }
.block-header > :last-child:not(:first-child) { margin-left: auto; }
h4 { margin: 0; font-size: 13px; font-weight: 500; color: var(--text-secondary); letter-spacing: .01em; }
.block-meta { color: var(--text-muted); font-size: 12px; }
h5 { margin: 16px 0 8px; font-size: 13px; font-weight: 500; }
.progress-summary { display: grid; grid-template-columns: minmax(0, 2fr) minmax(100px, 1fr) minmax(120px, 1fr); gap: 12px; padding: 12px; border: 1px solid var(--border-soft); border-radius: 8px; background: var(--bg); }
.progress-summary div > span { display: block; margin-bottom: 4px; color: var(--text-muted); font-size: 11px; }
.progress-summary strong { font-size: 13px; font-weight: 500; }
.progress-summary small { color: var(--text-muted); font-size: 10px; font-weight: 400; }
.token-summary { margin: 8px 0 0; color: var(--text-secondary); font-size: 12px; }
.run-timeline { list-style: none; margin: 12px 0 0; padding: 0 0 0 12px; border-left: 1px solid var(--border); }
.timeline-event { position: relative; padding: 10px 0 10px 12px; }
.timeline-event::before { content: ''; position: absolute; left: -16px; top: 17px; width: 7px; height: 7px; border-radius: 50%; background: var(--text-muted); }
.timeline-event + .timeline-event { border-top: 1px solid var(--border-soft); }
.timeline-event-head { display: flex; align-items: baseline; flex-wrap: wrap; gap: 6px 10px; font-size: 12px; }
.timeline-event-head strong { color: var(--text-secondary); font-weight: 500; }
.timeline-event-head time { margin-left: auto; color: var(--text-muted); font-size: 11px; }
.event-round { color: var(--text-muted); font-size: 11px; font-variant-numeric: tabular-nums; }
.timeline-event-meta { display: flex; align-items: center; flex-wrap: wrap; gap: 6px 10px; margin-top: 6px; color: var(--text-muted); font-size: 11px; font-variant-numeric: tabular-nums; }
.event-path { padding: 2px 6px; border-radius: 4px; background: var(--surface-hover); color: var(--text-secondary); font-size: 11px; }
.event-details { margin-top: 6px; }
.event-details > summary { width: max-content; cursor: pointer; color: var(--text-muted); font-size: 11px; }
.event-details > pre { margin-top: 6px; max-height: 240px; }

/* The diff is the one place on the screen where color carries meaning. */
.diff-stats { display: inline-flex; align-items: center; gap: 8px; font-family: var(--font-mono); font-size: 12px; font-variant-numeric: tabular-nums; }
.diff-stats .add { color: var(--success-text); }
.diff-stats .del { color: var(--danger-text); }
.diff-navigation { margin-bottom: 8px; border: 1px solid var(--border-soft); border-radius: 8px; }
.diff-navigation > summary { padding: 8px 12px; cursor: pointer; color: var(--text-secondary); font-size: 12px; }
.diff-navigation > nav { max-height: 280px; overflow-y: auto; padding: 4px; border-top: 1px solid var(--border-soft); }
.diff-navigation button { display: flex; align-items: center; gap: 12px; width: 100%; padding: 6px 8px; border: 0; border-radius: 4px; background: none; color: var(--text-secondary); font: inherit; font-size: 11px; text-align: left; cursor: pointer; }
.diff-navigation button:hover { background: var(--surface-hover); }
.diff-navigation button > :first-child { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.diff-navigation button > :last-child { margin-left: auto; flex: none; color: var(--text-muted); font-family: var(--font-mono); }
.diff { max-height: 640px; overflow: auto; border: 1px solid var(--border-soft); border-radius: 8px; background: var(--surface); font-size: 12px; line-height: 20px; }
.diff:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
.diff-file + .diff-file { border-top: 1px solid var(--border); }
.diff-file-head { display: flex; align-items: center; gap: 8px; width: 100%; padding: 8px 12px; border: 0; background: var(--surface-hover); color: var(--text); font: inherit; text-align: left; cursor: pointer; }
.diff-file-head:hover { background: var(--border-soft); }
.diff-path { min-width: 0; flex: 1; font-family: var(--font-mono); font-size: 12px; color: var(--text); }
.diff-fold { flex: none; color: var(--text-muted); font-size: 11px; }
.diff-file-body { border-top: 1px solid var(--border-soft); }
.diff-meta { margin: 0; padding: 4px 12px; color: var(--text-muted); font-family: var(--font-mono); font-size: 11px; white-space: pre-wrap; }
.diff-binary { margin: 0; padding: 12px; color: var(--text-muted); font-size: 12px; }
.diff-more { display: flex; align-items: center; justify-content: center; flex-wrap: wrap; gap: 8px 12px; padding: 8px 12px; border-top: 1px solid var(--border-soft); color: var(--text-muted); font-size: 11px; }
.diff-hunk-head { margin: 0; padding: 4px 12px; border-top: 1px solid var(--border-soft); color: var(--text-muted); font-family: var(--font-mono); font-size: 11px; white-space: pre; }
.diff-line { display: grid; grid-template-columns: 88px minmax(0, 1fr); width: max-content; min-width: 100%; }
.diff-gutter { display: grid; grid-template-columns: 32px 32px 24px; align-items: center; color: var(--text-muted); font-family: var(--font-mono); font-size: 11px; font-variant-numeric: tabular-nums; text-align: right; }
.diff-no { padding-right: 8px; }
.diff-no-compact { display: none; }
.diff-sign { text-align: left; }
.diff-code { padding: 0 12px 0 4px; font-family: var(--font-mono); font-size: 12px; line-height: 20px; white-space: pre; }
.diff-line.add { background: var(--diff-add-bg); }
.diff-line.add .diff-gutter { background: var(--diff-add-mark); color: var(--success-text); }
.diff-line.del { background: var(--diff-del-bg); }
.diff-line.del .diff-gutter { background: var(--diff-del-mark); color: var(--danger-text); }
.diff-line.meta .diff-code { color: var(--text-muted); }

.check-record { margin-bottom: 4px; border-bottom: 1px solid var(--border-soft); }
.check-record > summary { display: grid; grid-template-columns: 64px minmax(0, 1fr) auto; align-items: center; gap: 12px; padding: 8px 4px; cursor: pointer; font-size: 12px; }
.check-record:last-of-type { border-bottom: 0; }
.check-phase { color: var(--text-muted); font-variant-numeric: tabular-nums; }
.check-command { color: var(--text-secondary); background: none; padding: 0; font-size: 12px; overflow-wrap: anywhere; }
.check-record > pre { margin: 4px 0 12px 76px; max-height: 240px; }
.check-config { margin-top: 12px; border: 1px solid var(--border-soft); border-radius: 8px; }
.check-config > summary, .run-raw > summary { padding: 8px 12px; cursor: pointer; color: var(--text-secondary); font-size: 13px; }
.check-config > h5, .check-config > p, .check-config > pre, .check-config > details, .check-config > section { margin-left: 12px; margin-right: 12px; }
.check-config > h5:first-of-type { margin-top: 8px; }
.environment-project { margin-top: 12px; }
dl { display: grid; grid-template-columns: auto minmax(0, 1fr); gap: 8px 16px; margin: 12px 0 0; font-size: 12px; }
dt { color: var(--text-muted); } dd { margin: 0; overflow-wrap: anywhere; }
dd code { font-size: 11px; color: var(--text-secondary); }
.delivery-block { margin-top: 24px; padding: 16px; border: 1px solid var(--border-soft); border-radius: 8px; background: var(--bg); }
.delivery-actions { display: flex; align-items: center; flex-wrap: wrap; gap: 12px; margin-top: 12px; }
.delivery-actions .muted { flex: 1; min-width: 200px; margin: 0; }
.run-raw { margin-top: 24px; border-top: 1px solid var(--border-soft); }
.run-raw > summary { padding: 12px 0; }
.raw-actions { margin-top: 12px; }
.report-body { padding: 12px 16px; border-radius: 8px; background: var(--bg); font-size: 13px; line-height: 1.75; white-space: pre-wrap; }
pre { padding: 12px; margin: 0; white-space: pre-wrap; overflow-wrap: anywhere; word-break: break-word; max-height: 360px; overflow-y: auto; border-radius: 8px; background: var(--surface-hover); font-size: 12px; line-height: 1.6; }
.muted { color: var(--text-muted); font-size: 12px; line-height: 1.7; }
@media (max-width: 640px) {
  .run-panel { padding: 16px; }
  .panel-header { align-items: flex-start; }
  dl { grid-template-columns: minmax(0, 1fr); gap: 4px; }
  dd { margin-bottom: 8px; }
  .check-record > summary { grid-template-columns: minmax(0, 1fr) auto; }
  .check-phase { display: none; }
  .check-record > pre { margin-left: 0; }
  .progress-summary { grid-template-columns: 1fr 1fr; }
  .progress-summary > div:first-child { grid-column: 1 / -1; }
  .timeline-event-head time { width: 100%; margin-left: 0; }
  .diff-file-head { flex-wrap: wrap; }
  .diff-path { flex-basis: 100%; }
  /* A phone reads better with wrapped lines than with sideways scrolling. */
  .diff-line { grid-template-columns: 40px minmax(0, 1fr); width: auto; min-width: 0; }
  .diff-code { white-space: pre-wrap; overflow-wrap: anywhere; }
  .diff-hunk-head { white-space: pre-wrap; overflow-wrap: anywhere; }
  .diff-gutter { display: block; }
  .diff-gutter > .diff-no:not(.diff-no-compact), .diff-sign { display: none; }
  .diff-no-compact { display: block; }
  .delivery-actions > button { width: 100%; }
}
</style>
