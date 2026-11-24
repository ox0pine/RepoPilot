import type { DeliveryState, RunStatus, TaskRunSummary, TaskStatus } from '../api/tasks'

export const TASK_STATUS_LABELS: Record<TaskStatus, string> = {
  draft: '待生成', generating: '生成中', awaiting_approval: '待批准',
  approved: '已批准', generation_failed: '生成失败',
}

export const TASK_STATUS_TONES: Record<TaskStatus, string> = {
  draft: 'muted', generating: 'accent', awaiting_approval: 'warning',
  approved: 'success', generation_failed: 'danger',
}

// Review order, not lifecycle order: what needs a decision comes first.
export const TASK_STATUS_ORDER: TaskStatus[] = [
  'awaiting_approval', 'generation_failed', 'generating', 'draft', 'approved',
]

export const RUN_STATUS_LABELS: Record<RunStatus, string> = {
  queued: '排队中', running: '执行中', completed: '检查通过', failed: '执行失败',
  blocked: '需要处理', exhausted: '已达执行上限', cancelled: '已取消', interrupted: '执行中断',
}

export const RUN_STATUS_TONES: Record<RunStatus, string> = {
  queued: 'accent', running: 'accent', completed: 'success', failed: 'danger',
  blocked: 'warning', exhausted: 'warning', cancelled: 'muted', interrupted: 'warning',
}

export const DELIVERY_STATE_LABELS: Record<DeliveryState, string> = {
  delivering: '交付中', failed: '交付失败', completed: '已交付',
}

export function latestRunLabel(run: TaskRunSummary): string {
  return run.delivery_status ? DELIVERY_STATE_LABELS[run.delivery_status] : RUN_STATUS_LABELS[run.status]
}

export function latestRunTone(run: TaskRunSummary): string {
  if (run.delivery_status === 'delivering') return 'accent'
  if (run.delivery_status === 'failed') return 'danger'
  if (run.delivery_status === 'completed') return 'success'
  return RUN_STATUS_TONES[run.status]
}
