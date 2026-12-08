<script setup lang="ts">
import { computed, ref } from 'vue'
import { Plus, Save, Box, MoreHorizontal } from 'lucide-vue-next'
import Fields, { type Field, type Value } from './Fields.vue'
import Modal from './Modal.vue'
import PageHeader from './PageHeader.vue'
import CatalogCard from './CatalogCard.vue'
import { newModel, providers, type Model } from '../shared'
import type { ApiModel } from '../api/client'
import { coreApi, modelCatalog, modelError, dirty, pending, reloadModels, writable, errorText, tell } from './store'
const rows = computed(() => modelCatalog.value?.models ?? [])
const current = computed(() => modelCatalog.value?.references.find(item => item.kind === 'preferred')?.id)
const defaultModel = computed(() => modelCatalog.value?.references.find(item => item.kind === 'default')?.id)
const changed = new Set<string>()
const readOnly = computed(() => !writable('models.patch'))
const selected = ref(''),
  editing = ref(false),
  remove = ref(false),
  errors = ref('')
const draft = ref<Record<string, Value>>({}),
  secret = ref(''),
  known = ref(false),
  clearingSecret = ref(false)
const thinking = ref<'default' | 'on' | 'off'>('default')
const anthropic = computed(() => draft.value.provider === 'anthropic')
const showThinking = computed(() => anthropic.value || draft.value.provider === 'dashscope')
function setSecret(value: string) {
  secret.value = value.trim()
  clearingSecret.value = false
  dirty.value = true
}
function select(id: string) {
  const item = rows.value.find((x) => x.id === id)
  changed.clear()
  clearingSecret.value = false
  selected.value = id
  const { enable_thinking, id: _id, hasSecret: _hasSecret, ...values } = { ...newModel(), ...item }
  draft.value = values
  thinking.value = enable_thinking == null ? 'default' : enable_thinking ? 'on' : 'off'
  editing.value = !!item || id === ''
  secret.value = ''
  known.value = item?.hasSecret ?? false
  errors.value = ''
  dirty.value = false
}
function closeEditor() {
  if (pending.value) return
  dirty.value = false
  editing.value = false
  secret.value = ''
  errors.value = ''
}
const choiceLabels: Record<string, string> = {
  openai: 'OpenAI 兼容',
  anthropic: 'Anthropic',
  ollama: 'Ollama',
  gemini: 'Gemini',
  dashscope: '通义千问',
}
const simple = (key: string, label: string, required = false): Field => ({ key, label, required })
const num = (key: string, label: string, min: number, max?: number): Field => ({
  key,
  label,
  min,
  max,
  kind: 'number',
})
const check = (key: string, label: string): Field => ({ key, label, kind: 'check' })
const basic = computed<Field[]>(() => [
  simple('name', '配置名称', true),
  {
    key: 'provider',
    label: '提供方',
    kind: 'select',
    choices: providers.map((value) => ({ value, label: choiceLabels[value] })),
  },
  simple('model_name', '模型标识', true),
  {
    ...simple('api_host', 'API 地址'),
    hint: anthropic.value ? '留空使用 https://api.anthropic.com。' : '留空使用提供方默认地址。',
  },
])
const advanced: Field[] = [
  num('context_window', '上下文窗口', 1024),
  num('max_tokens', '输出上限（Token）', 1),
  num('temperature', '温度', 0, 2),
  num('top_p', 'Top P', 0, 1),
  num('top_k', 'Top K', 0),
  ...[
    ['frequency_penalty', '频率惩罚'],
    ['presence_penalty', '存在惩罚'],
    ['repetition_penalty', '重复惩罚'],
  ].map(([key, label]): Field => ({ key, label, kind: 'number', optionalNumber: true })),
  num('retry_attempts', '重试次数', 1, 10),
  num('congestion_retry_attempts', '拥堵重试次数', 1, 10),
  num('request_timeout_seconds', '请求超时（秒）', 0.1),
  { ...num('input_price', '输入单价 / 百万 Token', 0), optionalNumber: true },
  { ...num('output_price', '输出单价 / 百万 Token', 0), optionalNumber: true },
  { ...num('cached_price', '缓存输入单价 / 百万 Token', 0), optionalNumber: true },
  check('stream', '流式输出'),
  check('multimodal', '多模态输入'),
  check('online_search', '原生联网搜索'),
  check('stream_fallback_on_timeout', '超时后尝试流式传输'),
  check('content_security', '提供方内容审核'),
]
const unusedByAnthropic = new Set([
  'temperature',
  'top_p',
  'top_k',
  'frequency_penalty',
  'presence_penalty',
  'repetition_penalty',
  'online_search',
  'content_security',
])
const activeFields = computed(() =>
  anthropic.value ? advanced.filter((field) => !unusedByAnthropic.has(field.key)) : advanced,
)
function markDirty(key?: string) {
  if (key) changed.add(key)
  dirty.value = true
  errors.value = ''
}
function set(key: string, value: Value) {
  const changedProvider = key === 'provider' && draft.value.provider !== value
  draft.value[key] = value
  markDirty(key)
  if (changedProvider) {
    known.value = false
    secret.value = ''
    thinking.value = 'default'
  }
}
async function save() {
  const data = {
    ...draft.value,
    enable_thinking: !showThinking.value || thinking.value === 'default' ? null : thinking.value === 'on',
  } as Model
  const apiSecret = clearingSecret.value ? { action: 'clear' as const } :
    secret.value ? { action: 'replace' as const, value: secret.value } : undefined
  if (readOnly.value) return
  await perform(async () => {
    if (selected.value) {
      const patch: ApiModel<'ModelPatch'> = Object.fromEntries(
        Object.entries(data).filter(([key]) => changed.has(key)),
      )
      await coreApi('patch', '/api/v1/models/{id}', { path: { id: selected.value }, body: { ...patch, secret: apiSecret } })
    } else {
      await coreApi('post', '/api/v1/models', { body: { ...data, secret: apiSecret } })
    }
    editing.value = false
    dirty.value = false
    secret.value = ''
  }, '模型配置已保存')
}
async function perform(action: () => Promise<void>, message: string) {
  if (pending.value) return
  errors.value = ''
  pending.value = true
  try {
    await action()
    tell(message)
    await reloadModels()
  } catch (err) {
    errors.value = errorText(err)
  } finally {
    pending.value = false
  }
}
async function erase() {
  await perform(async () => {
    await coreApi('delete', '/api/v1/models/{id}', { path: { id: selected.value } })
    remove.value = false
    dirty.value = false
    editing.value = false
    selected.value = ''
  }, '模型配置已删除')
}
async function assign(kind: 'preferred' | 'default') {
  await perform(async () => {
    await coreApi('put', kind === 'preferred' ? '/api/v1/models/preferred' : '/api/v1/models/default', {
      body: { id: selected.value },
    })
  }, '已更新模型用途')
}
const referenceLabels = {
  preferred: '本地首选', default: '启动默认', agent: 'Agent', summary: '会话摘要', review: '审查',
}
const uses = computed(() => modelCatalog.value?.references
  .filter(item => item.id === selected.value).map(item => referenceLabels[item.kind]) ?? [])
const deleteReason = computed(() => uses.value.length ? '使用中 · ' + uses.value.join('、') : '')
</script>

<template>
  <PageHeader title="模型服务">
    <template #actions>
      <VBtn v-if="modelCatalog && !readOnly" color="primary" variant="tonal" rounded="xl" @click="select('')">
        <Plus />添加模型
      </VBtn>
    </template>
  </PageHeader>
  <VAlert v-if="modelError" :type="modelCatalog ? 'warning' : 'error'">{{ modelError }}</VAlert>
  <VProgressLinear v-if="!modelCatalog && !modelError" indeterminate aria-label="正在读取模型配置" />
  <div v-else-if="rows.length" class="catalog-grid">
    <CatalogCard v-for="item in rows" :key="item.id" :title="item.name">
      <template #icon><Box /></template>
      <template #subtitle>
        <p class="muted small">{{ choiceLabels[item.provider] || item.provider }} · {{ item.model_name }}</p>
      </template>
      <template v-if="item.id === current || item.id === defaultModel" #labels>
        <VChip v-if="item.id === current" variant="outlined">本地首选</VChip>
        <VChip v-if="item.id === defaultModel" variant="outlined">启动默认</VChip>
      </template>
      <template #actions>
        <VBtn color="primary" size="small" @click="select(item.id)">配置</VBtn>
      </template>
    </CatalogCard>
  </div>
  <p v-else-if="modelCatalog" class="empty">暂无模型配置。</p>
  <Modal
    v-if="editing && !remove"
    :title="selected ? rows.find((x) => x.id === selected)?.name ?? '模型配置' : '添加模型'"
    @close="closeEditor"
  >
    <form @submit.prevent="save">
      <Fields :fields="basic.filter((f) => f.key !== 'api_host')" :values="draft" :readonly="readOnly" @change="set" />
      <VTextField
        label="API 密钥"
        :readonly="readOnly"
        class="my-4"
        type="password"
        autocomplete="new-password"
        :model-value="secret"
        :hint="known ? (readOnly ? '已配置' : '已保存，留空保留') : undefined"
        :persistent-hint="known"
        @update:model-value="setSecret"
      />
      <VCheckbox v-if="known && !readOnly" v-model="clearingSecret" label="清除已保存的密钥"
        hide-details @update:model-value="markDirty()" />
      <Fields :fields="basic.filter((f) => f.key === 'api_host')" :values="draft" :readonly="readOnly" @change="set" />
      <VExpansionPanels class="mt-4" variant="accordion">
        <VExpansionPanel title="生成参数与用量计价" elevation="0" class="border" rounded="lg">
          <template #text>
            <Fields :fields="activeFields" :values="draft" :readonly="readOnly" @change="set" />
            <VSelect
              v-if="showThinking"
              v-model="thinking"
              :readonly="readOnly"
              class="mt-3"
              label="思考模式"
              :items="[
                { title: '模型默认', value: 'default' },
                { title: anthropic ? '自适应思考' : '开启', value: 'on' },
                { title: '关闭', value: 'off' },
              ]"
              @update:model-value="markDirty('enable_thinking')"
            />
          </template>
        </VExpansionPanel>
      </VExpansionPanels>
      <VAlert v-if="errors" type="error" class="mt-4">{{ errors }}</VAlert>
      <footer>
        <VMenu v-if="selected && !readOnly">
          <template #activator="{ props }">
            <VBtn
              v-bind="props" type="button" variant="text" :disabled="pending"
              aria-label="更多模型操作"
            ><MoreHorizontal />更多</VBtn>
          </template>
          <VList density="compact" aria-label="模型操作">
            <VListItem
              v-if="selected !== current"
              title="设为本地首选"
              :subtitle="dirty ? '请先保存修改' : undefined"
              :disabled="dirty"
              @click="assign('preferred')"
            />
            <VListItem
              v-if="selected !== defaultModel"
              title="设为启动默认"
              :subtitle="dirty ? '请先保存修改' : undefined"
              :disabled="dirty"
              @click="assign('default')"
            />
            <VListItem
              title="删除模型" :subtitle="deleteReason || undefined"
              :disabled="!!deleteReason" @click="remove = true"
            />
          </VList>
        </VMenu>
        <VBtn v-if="dirty" type="button" class="cancel-action" :disabled="pending" @click="closeEditor">取消</VBtn>
        <VBtn
          v-if="!readOnly && (!selected || dirty)" type="submit" color="primary" variant="tonal" :loading="pending"
        ><Save />保存</VBtn>
      </footer>
    </form>
  </Modal>
  <Modal v-if="remove" title="删除配置" @close="!pending && (remove = false)">
    <p>删除「{{ draft.name }}」？</p>
    <VAlert v-if="errors" type="error" class="mt-3">{{ errors }}</VAlert>
    <footer>
      <VBtn class="cancel-action" :disabled="pending" @click="remove = false">取消</VBtn>
      <VBtn color="error" variant="tonal" :loading="pending" @click="erase">删除</VBtn>
    </footer>
  </Modal>
</template>
