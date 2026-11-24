<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { NAlert, NButton, NForm, NFormItem, NInput, NRadioButton, NRadioGroup, NSelect, NSpin } from 'naive-ui'
import { KeyRound, RefreshCw } from '@lucide/vue'
import { getSettings, refreshModels, updateModelSettings, type ModelRole, type ModelSettings } from '../api/settings'
import { messageOf } from '../lib/errors'

type ExecutorMode = 'inherit' | 'custom'

const emit = defineEmits<{ busy: [value: boolean] }>()
const keyInput = ref<InstanceType<typeof NInput> | null>(null)
const changeKeyButton = ref<InstanceType<typeof NButton> | null>(null)
const executorKeyInput = ref<InstanceType<typeof NInput> | null>(null)
const changeExecutorKeyButton = ref<InstanceType<typeof NButton> | null>(null)
const loadedModel = ref('')
const loadedExecutorModel = ref('')
let active = true
const settings = ref<ModelSettings>({
  base_url: '', model: '', api_key_configured: false,
  executor_base_url: '', executor_model: '', executor_api_key_configured: false,
})
const executorMode = ref<ExecutorMode>('inherit')
const apiKey = ref('')
const executorApiKey = ref('')
const loadedBaseUrl = ref('')
const loadedExecutorBaseUrl = ref('')
const models = ref<string[]>([])
const executorModels = ref<string[]>([])
const loading = ref(true)
const loaded = ref(false)
const refreshing = ref<ModelRole | null>(null)
const saving = ref(false)
const error = ref('')
const notice = ref('')
const usingSavedKey = computed(() => settings.value.api_key_configured && settings.value.base_url.trim() === loadedBaseUrl.value)
const usingSavedExecutorKey = computed(() => settings.value.executor_api_key_configured && settings.value.executor_base_url.trim() === loadedExecutorBaseUrl.value)
const apiKeyEditing = ref(false)
const executorApiKeyEditing = ref(false)
const canSave = computed(() => {
  const plannerValid = Boolean(settings.value.base_url.trim()) && models.value.includes(settings.value.model)
  const executorValid = executorMode.value === 'inherit' || (
    Boolean(settings.value.executor_base_url.trim()) && executorModels.value.includes(settings.value.executor_model)
  )
  return plannerValid && executorValid
})
watch(saving, value => emit('busy', value), { flush: 'sync' })

const refreshSequences: Record<ModelRole, number> = { planner: 0, executor: 0 }
// Closing the dialog must not leave a credential-bearing request in flight.
const controllers = new Set<AbortController>()
function trackRequest(): AbortSignal {
  const controller = new AbortController()
  controllers.add(controller)
  return controller.signal
}
function abortRequests(): void {
  for (const controller of controllers) controller.abort()
  controllers.clear()
}
async function load(): Promise<void> {
  loading.value = true
  error.value = ''
  try {
    const result = await getSettings(trackRequest())
    if (!active) return
    settings.value = result
    executorMode.value = result.executor_base_url ? 'custom' : 'inherit'
    loadedModel.value = result.model
    loadedBaseUrl.value = result.base_url
    loadedExecutorModel.value = result.executor_model
    loadedExecutorBaseUrl.value = result.executor_base_url
    models.value = result.model ? [result.model] : []
    executorModels.value = result.executor_model ? [result.executor_model] : []
    loaded.value = true
  } catch (cause) {
    if (active) error.value = messageOf(cause, '无法读取模型设置，请重试。')
  } finally {
    if (active) loading.value = false
  }
}
watch([() => settings.value.base_url, apiKey], () => {
  if (loading.value || saving.value) return
  refreshSequences.planner += 1
  models.value = []
  settings.value.model = ''
  if (refreshing.value === 'planner') refreshing.value = null
  notice.value = ''
  error.value = ''
}, { flush: 'sync' })
watch([() => settings.value.executor_base_url, executorApiKey], () => {
  if (loading.value || saving.value) return
  refreshSequences.executor += 1
  executorModels.value = []
  settings.value.executor_model = ''
  if (refreshing.value === 'executor') refreshing.value = null
  notice.value = ''
  error.value = ''
}, { flush: 'sync' })
watch(executorMode, () => {
  if (loading.value || saving.value) return
  refreshSequences.executor += 1
  if (refreshing.value === 'executor') refreshing.value = null
  notice.value = ''
  error.value = ''
}, { flush: 'sync' })

async function refresh(role: ModelRole): Promise<void> {
  const isExecutor = role === 'executor'
  const baseUrl = isExecutor ? settings.value.executor_base_url.trim() : settings.value.base_url.trim()
  if (saving.value || refreshing.value || !baseUrl) return
  const sequence = ++refreshSequences[role]
  const key = isExecutor ? executorApiKey.value : apiKey.value
  const savedBaseUrl = isExecutor ? loadedExecutorBaseUrl.value : loadedBaseUrl.value
  refreshing.value = role
  error.value = ''
  notice.value = ''
  try {
    const result = await refreshModels({ base_url: baseUrl, api_key: key || (baseUrl === savedBaseUrl ? undefined : ''), role }, trackRequest())
    const currentBaseUrl = isExecutor ? settings.value.executor_base_url.trim() : settings.value.base_url.trim()
    const currentKey = isExecutor ? executorApiKey.value : apiKey.value
    if (!active || sequence !== refreshSequences[role] || baseUrl !== currentBaseUrl || key !== currentKey || (isExecutor && executorMode.value !== 'custom')) return
    const roleModels = isExecutor ? executorModels : models
    roleModels.value = result.models
    if (isExecutor) {
      if (!roleModels.value.includes(settings.value.executor_model)) settings.value.executor_model = ''
    } else if (!roleModels.value.includes(settings.value.model)) {
      settings.value.model = ''
    }
    notice.value = result.models.length ? `已获取 ${result.models.length} 个模型` : '服务已连接，但未返回可用模型。'
  } catch (cause) {
    if (active && sequence === refreshSequences[role]) {
      if (isExecutor) {
        executorModels.value = []
        settings.value.executor_model = ''
      } else {
        models.value = []
        settings.value.model = ''
      }
      error.value = messageOf(cause, '无法获取模型。请检查服务地址和访问密钥。')
    }
  } finally {
    if (sequence === refreshSequences[role]) refreshing.value = null
  }
}

async function save(): Promise<void> {
  if (!loaded.value || saving.value || refreshing.value || !canSave.value) return
  refreshSequences.planner += 1
  refreshSequences.executor += 1
  refreshing.value = null
  saving.value = true
  error.value = ''
  notice.value = ''
  const baseUrl = settings.value.base_url.trim()
  const customExecutor = executorMode.value === 'custom'
  const executorBaseUrl = customExecutor ? settings.value.executor_base_url.trim() : ''
  try {
    const saved = await updateModelSettings({
      base_url: baseUrl,
      api_key: apiKey.value || (baseUrl === loadedBaseUrl.value ? undefined : ''),
      model: settings.value.model,
      executor_base_url: executorBaseUrl,
      executor_model: customExecutor ? settings.value.executor_model : '',
      executor_api_key: customExecutor ? executorApiKey.value || (executorBaseUrl === loadedExecutorBaseUrl.value ? undefined : '') : '',
    }, trackRequest())
    if (!active) return
    settings.value = saved
    executorMode.value = saved.executor_base_url ? 'custom' : 'inherit'
    loadedBaseUrl.value = saved.base_url
    loadedModel.value = saved.model
    loadedExecutorBaseUrl.value = saved.executor_base_url
    loadedExecutorModel.value = saved.executor_model
    apiKey.value = ''
    executorApiKey.value = ''
    apiKeyEditing.value = false
    executorApiKeyEditing.value = false
    if (saved.model && !models.value.includes(saved.model)) models.value.unshift(saved.model)
    if (!saved.executor_base_url) executorModels.value = []
    else if (saved.executor_model && !executorModels.value.includes(saved.executor_model)) executorModels.value.unshift(saved.executor_model)
    notice.value = '模型设置已保存。'
  } catch (cause) {
    if (active) error.value = messageOf(cause, '无法保存模型设置，请检查后重试。')
  } finally {
    if (active) saving.value = false
  }
}

async function startApiKeyEdit(role: ModelRole): Promise<void> {
  if (role === 'executor') executorApiKeyEditing.value = true
  else apiKeyEditing.value = true
  await nextTick()
  if (role === 'executor') executorKeyInput.value?.focus()
  else keyInput.value?.focus()
}

async function cancelApiKeyEdit(role: ModelRole): Promise<void> {
  if (role === 'executor') {
    executorApiKey.value = ''
    executorApiKeyEditing.value = false
    if (settings.value.executor_base_url.trim() === loadedExecutorBaseUrl.value && loadedExecutorModel.value) {
      executorModels.value = [loadedExecutorModel.value]
      settings.value.executor_model = loadedExecutorModel.value
    }
  } else {
    apiKey.value = ''
    apiKeyEditing.value = false
    if (settings.value.base_url.trim() === loadedBaseUrl.value && loadedModel.value) {
      models.value = [loadedModel.value]
      settings.value.model = loadedModel.value
    }
  }
  await nextTick()
  if (role === 'executor') changeExecutorKeyButton.value?.$el?.focus()
  else changeKeyButton.value?.$el?.focus()
}

onMounted(() => void load())
onBeforeUnmount(() => {
  active = false
  refreshSequences.planner += 1
  refreshSequences.executor += 1
  apiKey.value = ''
  executorApiKey.value = ''
  abortRequests()
  emit('busy', false)
})
</script>

<template>
  <section class="panel">
    <p class="description">分别选择用于生成方案和执行代码变更的模型。</p>
    <div v-if="loading" role="status"><NSpin size="small" /> 正在读取模型设置…</div>
    <NAlert v-if="error" type="error" role="alert" class="feedback">{{ error }}</NAlert>
    <NAlert v-if="notice" type="info" role="status" class="feedback">{{ notice }}</NAlert>
    <NButton v-if="!loading && !loaded" attr-type="button" :disabled="loading" @click="load">重新读取</NButton>
    <NForm v-if="loaded" label-placement="top" @submit.prevent="save">
      <section class="settings-card" aria-labelledby="planner-title">
        <div class="card-heading"><h3 id="planner-title">方案 Planner</h3><p class="help">用于理解任务、生成方案和目标。</p></div>
        <NFormItem label="服务地址" :label-props="{ for: 'base-url' }">
          <div class="field-content"><NInput :value="settings.base_url" :disabled="saving" :input-props="{ id: 'base-url', autocomplete: 'url', spellcheck: false }" placeholder="https://api.openai.com/v1" @update:value="settings.base_url = $event" /><p class="help">填写 OpenAI 兼容服务的基础地址，通常以 <code>/v1</code> 结尾。</p></div>
        </NFormItem>
        <div v-if="usingSavedKey && !apiKeyEditing" class="saved-key"><KeyRound :size="16" :stroke-width="1.5" aria-hidden="true" /><div><strong>API Key 已保存</strong><p class="help">密钥不会回显。</p></div><NButton size="small" ref="changeKeyButton" attr-type="button" :disabled="saving" @click="startApiKeyEdit('planner')">更换</NButton></div>
        <NFormItem v-else label="API Key" :label-props="{ for: 'api-key' }">
          <div class="field-content"><NInput ref="keyInput" v-model:value="apiKey" type="password" show-password-on="click" :disabled="saving" :input-props="{ id: 'api-key', autocomplete: 'new-password', spellcheck: false }" placeholder="输入访问密钥" /><div class="key-help"><p class="help">{{ usingSavedKey ? '留空将保留当前密钥。' : '密钥仅用于当前服务；免密服务可留空。' }}</p><NButton v-if="usingSavedKey && apiKeyEditing" text attr-type="button" :disabled="saving" @click="cancelApiKeyEdit('planner')">取消更换</NButton></div></div>
        </NFormItem>
        <NFormItem label="模型" :label-props="{ id: 'model-label', for: 'model' }">
          <div class="model-row"><NSelect :value="settings.model || null" :options="models.map(model => ({ label: model, value: model }))" filterable clearable :disabled="saving || refreshing !== null" :input-props="{ id: 'model', 'aria-labelledby': 'model-label' }" placeholder="请先获取模型" @update:value="settings.model = $event ?? ''" /><NButton attr-type="button" :disabled="saving || refreshing !== null || !settings.base_url.trim()" :loading="refreshing === 'planner'" @click="refresh('planner')"><template #icon><RefreshCw :size="16" :stroke-width="1.5" aria-hidden="true" /></template>获取模型</NButton></div>
        </NFormItem>
      </section>
      <section class="settings-card" aria-labelledby="executor-title">
        <div class="card-heading"><h3 id="executor-title">执行 Executor</h3><p class="help">用于执行代码变更，可沿用 Planner 或使用独立服务。</p></div>
        <NFormItem label="配置方式">
          <NRadioGroup v-model:value="executorMode" :disabled="saving || refreshing !== null" class="executor-mode">
            <NRadioButton value="inherit">与 Planner 相同</NRadioButton>
            <NRadioButton value="custom">自定义</NRadioButton>
          </NRadioGroup>
        </NFormItem>
        <p v-if="executorMode === 'inherit'" class="help inheritance-help">执行将使用 Planner 的服务地址、API Key 和模型，不会单独保存密钥。</p>
        <template v-else>
          <NFormItem label="服务地址" :label-props="{ for: 'executor-base-url' }">
            <div class="field-content"><NInput :value="settings.executor_base_url" :disabled="saving" :input-props="{ id: 'executor-base-url', autocomplete: 'url', spellcheck: false }" placeholder="https://api.openai.com/v1" @update:value="settings.executor_base_url = $event" /><p class="help">自定义 Executor 必须同时填写服务地址并选择模型。</p></div>
          </NFormItem>
          <div v-if="usingSavedExecutorKey && !executorApiKeyEditing" class="saved-key"><KeyRound :size="16" :stroke-width="1.5" aria-hidden="true" /><div><strong>Executor API Key 已保存</strong><p class="help">密钥不会回显。</p></div><NButton size="small" ref="changeExecutorKeyButton" attr-type="button" :disabled="saving" @click="startApiKeyEdit('executor')">更换</NButton></div>
          <NFormItem v-else label="API Key" :label-props="{ for: 'executor-api-key' }">
            <div class="field-content"><NInput ref="executorKeyInput" v-model:value="executorApiKey" type="password" show-password-on="click" :disabled="saving" :input-props="{ id: 'executor-api-key', autocomplete: 'new-password', spellcheck: false }" placeholder="输入 Executor 访问密钥" /><div class="key-help"><p class="help">{{ usingSavedExecutorKey ? '留空将保留当前 Executor 密钥。' : '密钥仅用于 Executor 服务；免密服务可留空。' }}</p><NButton v-if="usingSavedExecutorKey && executorApiKeyEditing" text attr-type="button" :disabled="saving" @click="cancelApiKeyEdit('executor')">取消更换</NButton></div></div>
          </NFormItem>
          <NFormItem label="模型" :label-props="{ id: 'executor-model-label', for: 'executor-model' }">
            <div class="model-row"><NSelect :value="settings.executor_model || null" :options="executorModels.map(model => ({ label: model, value: model }))" filterable clearable :disabled="saving || refreshing !== null" :input-props="{ id: 'executor-model', 'aria-labelledby': 'executor-model-label' }" placeholder="请先获取 Executor 模型" @update:value="settings.executor_model = $event ?? ''" /><NButton attr-type="button" :disabled="saving || refreshing !== null || !settings.executor_base_url.trim()" :loading="refreshing === 'executor'" @click="refresh('executor')"><template #icon><RefreshCw :size="16" :stroke-width="1.5" aria-hidden="true" /></template>获取模型</NButton></div>
          </NFormItem>
        </template>
      </section>
      <div class="actions"><NButton type="primary" attr-type="submit" :loading="saving" :disabled="saving || refreshing !== null || !canSave">保存模型设置</NButton></div>
    </NForm>
  </section>
</template>

<style scoped>
.description { margin: 0 0 20px; color: var(--text-secondary); font-size: 13px; }
h3 { margin: 0; font-size: 15px; font-weight: 500; }
.settings-card { padding: 20px; border: 1px solid var(--border); border-radius: 12px; margin-bottom: 20px; background: var(--surface); }
.card-heading { margin-bottom: 20px; }
.help { color: var(--text-secondary); margin: 8px 0 0; font-size: 13px; line-height: 1.7; }
.field-content, .model-row { width: 100%; min-width: 0; }
.model-row { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 8px; }
.saved-key { display: flex; align-items: center; gap: 12px; padding: 12px; background: var(--bg); border-radius: 8px; }
.saved-key > svg { flex-shrink: 0; color: var(--text-muted); }
.saved-key > div { flex: 1; min-width: 0; }
.saved-key strong { font-size: 13px; font-weight: 500; }
.saved-key .help { margin-top: 4px; }
.key-help { display: flex; justify-content: space-between; align-items: flex-start; gap: 12px; }
.key-help > button { margin-top: 8px; flex-shrink: 0; }
.actions { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 12px; }
.actions .help { margin: 0; }
.feedback { margin-bottom: 16px; overflow-wrap: anywhere; }
code { background: var(--surface-hover); border-radius: 4px; padding: 1px 4px; font-size: 12px; }
@media (max-width: 640px) { .settings-card { padding: 16px; } .model-row { grid-template-columns: 1fr; } .saved-key { flex-wrap: wrap; } .actions > button { width: 100%; } }
</style>
