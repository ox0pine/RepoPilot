<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { NButton, NInput, NSelect, NSkeleton } from 'naive-ui'
import { ListChecks, Plus } from '@lucide/vue'
import { followLink } from '../router'
import {
  clearTaskFilters, loadMoreTasks, refreshTasks, removeTask, setArchivedView,
  setTaskArchived, setTaskFilter, setTaskQuery, setTaskRepository, taskStore,
} from '../stores/tasks'
import { formatDateTime } from '../lib/time'
import { repositoryName } from '../lib/github'
import {
  latestRunLabel, latestRunTone, TASK_STATUS_LABELS, TASK_STATUS_ORDER, TASK_STATUS_TONES,
} from '../lib/taskStatus'
import type { TaskStats, TaskSummary } from '../api/tasks'

// Re-read on entry: task detail pages update the store, but the list can be stale after idle time.
onMounted(() => { void refreshTasks() })
const search = ref(taskStore.query)
watch(() => taskStore.query, value => { search.value = value })
const filterLabels = TASK_STATUS_ORDER.map(value => [value, TASK_STATUS_LABELS[value]] as const)
// Only statuses that actually have tasks right now; the row stays quiet otherwise.
const filterOptions = computed(() => {
  const stats: TaskStats | null = taskStore.stats
  if (!stats) return []
  const options: Array<{ value: TaskSummary['status'] | null; label: string; count: number }> = [
    { value: null, label: '全部', count: stats.total },
  ]
  for (const [value, label] of filterLabels) {
    const count = stats[value]
    if (count > 0) options.push({ value, label, count })
  }
  return options
})
const repositoryOptions = computed(() => {
  const urls = [...taskStore.repositories]
  if (taskStore.repository && !urls.includes(taskStore.repository)) urls.push(taskStore.repository)
  return urls.map(value => ({ value, label: repositoryName(value) }))
})
const hasFilters = computed(() => !!(taskStore.filter || taskStore.repository || taskStore.query))
function hasActiveWork(task: TaskSummary): boolean {
  return task.status === 'generating' || task.latest_run?.status === 'queued' || task.latest_run?.status === 'running'
    || task.latest_run?.delivery_status === 'delivering'
}
function confirmDelete(task: TaskSummary): void {
  if (!window.confirm(`确定永久删除任务“${task.title}”及其执行记录吗？此操作不可撤销。`)) return
  void removeTask(task)
}
</script>

<template>
  <div class="task-list">
    <header class="list-header">
      <div class="list-heading">
        <h1>任务</h1>
        <p class="description">每项任务固定一个仓库、一个 commit 和一个 Issue。</p>
      </div>
      <div class="list-actions">
        <NButton quaternary size="small" :loading="taskStore.listLoading" :disabled="taskStore.moreLoading" @click="refreshTasks">刷新</NButton>
        <a class="new-link" href="/app/new" @click="followLink($event, '/app/new')"><Plus :size="16" :stroke-width="1.5" aria-hidden="true" />新建任务</a>
      </div>
    </header>

    <nav class="view-tabs" aria-label="任务视图">
      <button type="button" :class="{ active: !taskStore.archived }" :aria-pressed="!taskStore.archived" @click="setArchivedView(false)">任务</button>
      <button type="button" :class="{ active: taskStore.archived }" :aria-pressed="taskStore.archived" @click="setArchivedView(true)">已归档</button>
    </nav>

    <div class="workbench-filters">
      <NSelect
        class="repository-filter" :value="taskStore.repository" :options="repositoryOptions"
        clearable filterable placeholder="全部仓库" aria-label="按仓库筛选"
        @update:value="setTaskRepository"
      />
      <NInput
        v-model:value="search" class="search-input" clearable placeholder="搜索标题、仓库或 Issue"
        :maxlength="200" :input-props="{ 'aria-label': '搜索任务' }"
        @keyup.enter="setTaskQuery(search)" @clear="setTaskQuery('')"
      />
      <NButton size="small" :disabled="taskStore.listLoading" @click="setTaskQuery(search)">搜索</NButton>
    </div>

    <nav v-if="filterOptions.length > 1" class="filters" aria-label="按状态筛选">
      <button v-for="option in filterOptions" :key="option.label" type="button" :class="{ active: taskStore.filter === option.value }" :aria-pressed="taskStore.filter === option.value" @click="setTaskFilter(option.value)">
        {{ option.label }}<span class="count">{{ option.count }}</span>
      </button>
    </nav>

    <section class="list-card" aria-label="任务列表" :aria-busy="taskStore.listLoading || taskStore.moreLoading">
      <div v-if="taskStore.mutationError" class="error-state" role="alert">
        <p>{{ taskStore.mutationError }}</p>
        <NButton size="small" @click="refreshTasks">刷新任务</NButton>
      </div>
      <div v-if="taskStore.listError" class="error-state" role="alert">
        <p>{{ taskStore.listError }}</p>
        <NButton size="small" :loading="taskStore.listLoading" @click="refreshTasks">重新加载</NButton>
      </div>

      <div v-if="taskStore.listLoading && !taskStore.items.length" class="skeleton" role="status" aria-label="正在加载任务">
        <NSkeleton v-for="index in 3" :key="index" height="72px" :sharp="false" />
      </div>

      <nav v-else-if="taskStore.items.length" class="rows" aria-label="任务">
        <div v-for="task in taskStore.items" :key="task.id" class="row">
          <a class="row-main" :href="`/app/tasks/${task.id}`" @click="followLink($event, `/app/tasks/${task.id}`)">
            <span class="row-copy">
              <span class="row-title" :title="task.title">{{ task.title }}</span>
              <span class="row-repository">{{ repositoryName(task.repository_url) }}</span>
            </span>
            <span class="row-meta">
              <span class="statuses">
                <span class="status" :data-tone="TASK_STATUS_TONES[task.status]" :aria-label="`方案状态：${TASK_STATUS_LABELS[task.status]}`">{{ TASK_STATUS_LABELS[task.status] }}</span>
                <span v-if="task.latest_run" class="status" :data-tone="latestRunTone(task.latest_run)" :aria-label="`最新执行状态：${latestRunLabel(task.latest_run)}`">{{ latestRunLabel(task.latest_run) }}</span>
              </span>
              <time :datetime="task.updated_at">{{ formatDateTime(task.updated_at) }}</time>
            </span>
          </a>
          <div class="row-actions">
            <NButton
              quaternary size="small" :loading="taskStore.mutationId === task.id"
              :disabled="!!taskStore.mutationId || hasActiveWork(task)"
              :title="hasActiveWork(task) ? '目标生成、执行或交付结束后才能变更任务' : undefined"
              @click="setTaskArchived(task, !taskStore.archived)"
            >{{ taskStore.archived ? '恢复' : '归档' }}</NButton>
            <NButton
              quaternary size="small" class="delete-action"
              :disabled="!!taskStore.mutationId || hasActiveWork(task)"
              :title="hasActiveWork(task) ? '目标生成、执行或交付结束后才能删除任务' : undefined"
              @click="confirmDelete(task)"
            >删除</NButton>
          </div>
        </div>
      </nav>

      <div v-else-if="!taskStore.listError" class="empty-state">
        <ListChecks :size="18" :stroke-width="1.5" aria-hidden="true" />
        <h3>{{ hasFilters ? '没有匹配的任务' : taskStore.archived ? '还没有归档任务' : '还没有任务' }}</h3>
        <p v-if="hasFilters">尝试清除状态、仓库或关键词筛选。</p>
        <p v-else-if="taskStore.archived">归档的任务会保留在这里，仍可恢复或删除。</p>
        <p v-else>选择仓库、基准 commit 和一个 Issue，生成可审阅的方案。</p>
        <NButton v-if="hasFilters" size="small" @click="clearTaskFilters">清除筛选</NButton>
        <NButton v-else-if="taskStore.archived" size="small" @click="setArchivedView(false)">查看任务</NButton>
        <a v-else class="new-link" href="/app/new" @click="followLink($event, '/app/new')"><Plus :size="16" :stroke-width="1.5" aria-hidden="true" />新建任务</a>
      </div>

      <div v-if="taskStore.nextCursor" class="load-more">
        <NButton size="small" :loading="taskStore.moreLoading" :disabled="taskStore.listLoading" @click="loadMoreTasks">加载更多</NButton>
      </div>
    </section>

  </div>
</template>

<style scoped>
.task-list { width: 100%; max-width: var(--content-width); }
.list-header { display: flex; align-items: flex-start; justify-content: space-between; gap: 16px; margin-bottom: 16px; }
.list-heading { min-width: 0; }
.list-actions { display: flex; align-items: center; gap: 8px; flex-shrink: 0; }
h1 { margin: 0; font-size: 26px; font-weight: 500; line-height: 1.3; }
.description { margin: 4px 0 0; color: var(--text-secondary); font-size: 13px; font-variant-numeric: tabular-nums; }
.new-link { display: inline-flex; align-items: center; justify-content: center; gap: 8px; flex-shrink: 0; min-height: 32px; padding: 0 12px; border-radius: 8px; background: var(--accent); color: var(--on-accent); text-decoration: none; font-weight: 500; font-size: 13px; }
.new-link:hover { background: var(--accent-hover); color: var(--on-accent); }
a:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
.view-tabs { display: flex; gap: 16px; margin-bottom: 12px; border-bottom: 1px solid var(--border); }
.view-tabs button { padding: 6px 2px 9px; border: 0; border-bottom: 2px solid transparent; background: transparent; color: var(--text-secondary); font: inherit; font-size: 13px; cursor: pointer; }
.view-tabs button.active { border-bottom-color: var(--accent); color: var(--text); }
.view-tabs button:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
.workbench-filters { display: flex; gap: 8px; margin-bottom: 12px; }
.repository-filter { width: 240px; flex-shrink: 0; }
.search-input { max-width: 360px; }
.filters { display: flex; flex-wrap: wrap; gap: 4px; margin: 0 0 16px; }
.filters button { display: inline-flex; align-items: center; gap: 6px; min-height: 28px; padding: 2px 10px; border: 1px solid transparent; border-radius: 6px; background: transparent; color: var(--text-secondary); font: inherit; font-size: 13px; cursor: pointer; }
.filters button:hover { background: var(--surface-hover); color: var(--text); }
.filters button.active { border-color: var(--border); background: var(--surface); color: var(--text); }
.filters button:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
.filters .count { color: var(--text-muted); font-size: 12px; font-variant-numeric: tabular-nums; }
.list-card { overflow: hidden; border: 1px solid var(--border); border-radius: 12px; background: var(--surface); }
.rows { display: flex; flex-direction: column; }
.row { display: flex; align-items: center; gap: 8px; min-height: 72px; padding: 12px 12px 12px 20px; color: var(--text); border-bottom: 1px solid var(--border-soft); }
.row-main { display: flex; align-items: center; gap: 16px; flex: 1; min-width: 0; color: inherit; text-decoration: none; }
.row-meta { display: grid; grid-template-columns: minmax(176px, auto) 104px; align-items: center; gap: 16px; flex-shrink: 0; }
.statuses { display: flex; flex-wrap: wrap; justify-content: flex-end; gap: 4px; }
.row-actions { display: flex; align-items: center; flex-shrink: 0; }
.delete-action { color: var(--danger-text); }
.row:last-child { border-bottom: 0; }
.row:hover { background: var(--surface-hover); }
.row-main:focus-visible { outline-offset: -2px; }
.row-copy { display: flex; flex-direction: column; flex: 1; min-width: 0; gap: 4px; }
.row-title { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-weight: 500; }
.row-repository { color: var(--text-muted); font-size: 12px; overflow-wrap: anywhere; font-family: var(--font-mono); }
time { color: var(--text-muted); font-size: 12px; white-space: nowrap; font-variant-numeric: tabular-nums; }
.skeleton { display: flex; flex-direction: column; gap: 16px; padding: 20px; }
.empty-state { display: flex; flex-direction: column; align-items: center; padding: 56px 24px; color: var(--text-muted); text-align: center; }
.empty-state h3 { margin: 12px 0 0; font-size: 15px; font-weight: 500; color: var(--text); }
.empty-state p { margin: 4px 0 24px; font-size: 13px; }
.error-state { display: flex; align-items: center; justify-content: space-between; gap: 16px; margin: 16px 20px; padding: 12px 16px; border-radius: 8px; background: var(--danger-bg); color: var(--danger-text); }
.error-state p { margin: 0; font-size: 13px; overflow-wrap: anywhere; }
.load-more { display: flex; justify-content: center; padding: 12px; border-top: 1px solid var(--border-soft); }
@media (max-width: 768px) {
  .list-header { align-items: flex-start; gap: 12px; }
  .list-actions .new-link { display: none; }
  .workbench-filters { flex-wrap: wrap; }
  .repository-filter { width: 100%; }
  .search-input { flex: 1; min-width: 180px; }
  .row { flex-wrap: wrap; gap: 8px 12px; padding: 12px 16px; }
  .row-main { flex-basis: 100%; flex-wrap: wrap; gap: 8px 12px; }
  .row-copy { flex-basis: 100%; }
  .row-meta { display: flex; flex-wrap: wrap; gap: 8px 12px; }
  .statuses { justify-content: flex-start; }
  .row-actions { margin-left: auto; }
  .error-state { flex-direction: column; align-items: flex-start; margin: 12px 16px; }
}
</style>
