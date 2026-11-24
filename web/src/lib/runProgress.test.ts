import { describe, expect, it } from 'vitest'
import type { RunDetail, RunEvent, RunProgress } from '../api/runs'
import { appendRunEvents, applyRunProgress, buildRunTimeline, lastRunEventId } from './runProgress'

function event(id: number, kind: RunEvent['kind'], payload: Record<string, unknown> = {}): RunEvent {
  return { id, kind, payload, created_at: new Date(id * 1000).toISOString() }
}

const summary = {
  id: 'run-1', task_id: 'task-1', goal_version: 1, status: 'running' as const,
  cancel_requested: false, created_at: '2026-01-01T00:00:00Z', started_at: null,
  finished_at: null, error: null,
}

function detail(events: RunEvent[]): RunDetail {
  return {
    ...summary, image: 'image', image_id: null, setup_command: '', check_command: 'pytest',
    report: 'keep report', patch: 'keep patch', checks: [], events, delivery: null,
  }
}

describe('run progress', () => {
  it('deduplicates overlapping pages without reordering or dropping prior events', () => {
    const initial = [event(1, 'state'), event(3, 'assistant')]
    const merged = appendRunEvents(initial, [event(3, 'assistant'), event(2, 'tool_start'), event(4, 'check')])
    expect(merged.map(item => item.id)).toEqual([1, 3, 2, 4])
    expect(lastRunEventId(merged)).toBe(4)
  })

  it('merges only progress fields and preserves the full patch between terminal loads', () => {
    const progress: RunProgress = {
      ...summary, events: [event(2, 'artifact')], delivery: null, has_more_events: false,
    }
    const merged = applyRunProgress(detail([event(1, 'state')]), progress)
    expect(merged.patch).toBe('keep patch')
    expect(merged.events.map(item => item.id)).toEqual([1, 2])
  })

  it('builds round/tool/check progress and sums payload token usage once per response', () => {
    const timeline = buildRunTimeline([
      event(1, 'assistant', {
        round: 2, usage: { prompt_tokens: 10, completion_tokens: 3, total_tokens: 13 },
      }),
      event(2, 'tool_start', { round: 2, call_id: 'call', name: 'read_file', arguments: { path: 'src/a.py' } }),
      event(3, 'tool_result', {
        round: 2, call_id: 'call', name: 'read_file', duration_ms: 25, result: { ok: true },
      }),
      event(4, 'check', { phase: 'final', exit_code: 1 }),
    ], 'running')
    expect(timeline).toMatchObject({
      round: 2, promptTokens: 10, completionTokens: 3, totalTokens: 13,
    })
    expect(timeline.entries[2]).toMatchObject({ path: 'src/a.py', durationMs: 25, status: '成功' })
    expect(timeline.entries[3]).toMatchObject({ title: '修改后检查', status: '退出码 1', tone: 'danger' })
  })
})
