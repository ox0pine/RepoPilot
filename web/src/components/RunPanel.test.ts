import { effectScope, nextTick, ref } from 'vue'
import { describe, expect, it } from 'vitest'
import type { RunDetail, RunEvent } from '../api/runs'
import { createRunPresentation } from './RunPanel.vue'

const initialPatch = [
  'diff --git a/a.txt b/a.txt',
  '--- a/a.txt',
  '+++ b/a.txt',
  '@@ -1 +1 @@',
  '-before',
  '+after',
].join('\n')

const changedPatch = [
  'diff --git a/b.txt b/b.txt',
  '--- a/b.txt',
  '+++ b/b.txt',
  '@@ -1 +1 @@',
  '-old',
  '+new',
].join('\n')

function detail(patch = initialPatch): RunDetail {
  return {
    id: 'run-1', task_id: 'task-1', goal_version: 1, status: 'completed',
    cancel_requested: false, created_at: '2026-01-01T00:00:00Z',
    started_at: null, finished_at: null, error: null,
    image: 'image', image_id: null, setup_command: '', check_command: '',
    report: '', patch, checks: [], events: [], delivery: null,
  }
}

function event(id: number): RunEvent {
  return {
    id, kind: 'assistant', payload: { text: `event-${id}` },
    created_at: '2026-01-01T00:00:00Z',
  }
}

describe('RunPanel patch presentation', () => {
  it('keeps expansion and parsed files across event-only detail replacements', async () => {
    const scope = effectScope()
    const source = ref<RunDetail | null>(detail())
    const view = scope.run(() => createRunPresentation(source))!
    try {
      const originalFiles = view.diffFiles.value
      view.toggleFile('run-1:0', originalFiles[0]!.lineCount)
      view.toggleFileNavigation({ target: { open: true } } as unknown as Event)

      source.value = { ...detail(), events: [event(1)] }
      await nextTick()
      expect(view.diffFiles.value).toBe(originalFiles)
      expect(view.expandedFiles.value.has('run-1:0')).toBe(true)
      expect(view.visibleLines.value['run-1:0']).toBe(originalFiles[0]!.lineCount)
      expect(view.fileNavigationOpen.value).toBe(true)
      expect(view.timeline.value.entries.map(entry => entry.event.id)).toEqual([1])

      source.value = { ...source.value!, events: [event(1), event(2)] }
      await nextTick()
      expect(view.diffFiles.value).toBe(originalFiles)
      expect(view.expandedFiles.value.has('run-1:0')).toBe(true)
      expect(view.timeline.value.entries.map(entry => entry.event.id)).toEqual([1, 2])
    } finally {
      scope.stop()
    }
  })

  it('resets for a new id without reparsing, and reparses and resets for a new patch', async () => {
    const scope = effectScope()
    const source = ref<RunDetail | null>(detail())
    const view = scope.run(() => createRunPresentation(source))!
    try {
      const originalFiles = view.diffFiles.value
      view.toggleFile('run-1:0', originalFiles[0]!.lineCount)

      source.value = { ...detail(), id: 'run-2' }
      await nextTick()
      expect(view.expandedFiles.value.size).toBe(0)
      expect(view.visibleLines.value).toEqual({})
      expect(view.diffFiles.value).toBe(originalFiles)

      view.toggleFile('run-2:0', originalFiles[0]!.lineCount)
      source.value = { ...source.value!, patch: changedPatch }
      await nextTick()
      expect(view.expandedFiles.value.size).toBe(0)
      expect(view.diffFiles.value).not.toBe(originalFiles)
      expect(view.diffFiles.value.map(file => file.path)).toEqual(['b.txt'])
    } finally {
      scope.stop()
    }
  })
})
