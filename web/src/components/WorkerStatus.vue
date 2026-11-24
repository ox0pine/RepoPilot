<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { getHealth, type HealthResponse } from '../api/health'
import { createRequestGate } from '../lib/liveRequest'
import { formatDateTime } from '../lib/time'
import { sessionToken, sessionVersion } from '../stores/session'

const worker = ref<HealthResponse['worker'] | null>(null)
const failed = ref(false)
const gate = createRequestGate(() => 'worker')
let active = false
let sequence = 0
let timer: ReturnType<typeof setTimeout> | undefined

const label = computed(() => {
  if (failed.value) return '执行引擎状态不可用'
  if (!worker.value) return '正在检查执行引擎'
  return worker.value.status === 'online' ? '执行引擎在线' : '执行引擎离线'
})
const tone = computed(() => {
  if (failed.value || !worker.value) return 'muted'
  return worker.value.status === 'online' ? 'success' : 'danger'
})

function stop(): void {
  if (timer !== undefined) clearTimeout(timer)
  timer = undefined
}
function reset(): void {
  sequence++
  stop()
  gate.reset()
}
async function poll(): Promise<void> {
  stop()
  if (!active || !sessionToken.value) return
  const order = ++sequence
  const ctx = gate.open()
  try {
    const health = await getHealth(ctx.controller.signal)
    if (active && order === sequence && ctx.current()) {
      worker.value = health.worker
      failed.value = false
    }
  } catch {
    if (active && order === sequence && ctx.current()) {
      worker.value = null
      failed.value = true
    }
  } finally {
    gate.release(ctx.controller)
    if (active && order === sequence && ctx.current()) {
      timer = setTimeout(() => { void poll() }, 5000)
    }
  }
}
function restart(): void {
  reset()
  worker.value = null
  failed.value = false
  if (active && sessionToken.value) void poll()
}

watch(() => sessionVersion(), restart, { flush: 'sync' })
onMounted(() => {
  active = true
  void poll()
})
onBeforeUnmount(() => {
  active = false
  reset()
})
</script>

<template>
  <section class="worker-status" aria-label="执行引擎状态" role="status" aria-live="polite">
    <span class="status" :data-tone="tone">{{ label }}</span>
    <template v-if="worker">
      <span class="heartbeat-separator" aria-hidden="true">·</span>
      <time v-if="worker.last_heartbeat" class="last-heartbeat" :datetime="worker.last_heartbeat">最后心跳 {{ formatDateTime(worker.last_heartbeat) }}</time>
      <span v-else class="last-heartbeat">最后心跳 无记录</span>
    </template>
  </section>
</template>

<style scoped>
.worker-status { display: flex; align-items: center; justify-content: flex-end; flex-wrap: wrap; gap: 6px; width: 100%; max-width: var(--content-width); min-height: 22px; margin: 0 0 12px; }
.heartbeat-separator { color: var(--text-muted); }
.last-heartbeat { color: var(--text-muted); font-size: 12px; white-space: nowrap; font-variant-numeric: tabular-nums; }
@media (max-width: 768px) {
  .worker-status { justify-content: flex-start; margin-bottom: 16px; }
}
</style>
