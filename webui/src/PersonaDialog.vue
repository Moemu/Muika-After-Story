<script setup lang="ts">
import { computed, onBeforeUnmount, ref, shallowRef } from 'vue'
import { Play, Save } from 'lucide-vue-next'
import nunjucks from 'nunjucks'
import type { ApiModel } from '../api/client'
type PersonaCatalog = ApiModel<'TemplateCatalog'>
import { errorText, coreApi, capabilityReason, writable } from './store'
import Modal from './Modal.vue'
import TemplateDataDialog from './TemplateDataDialog.vue'

const props = defineProps<{ catalog: PersonaCatalog; name: string }>()
const emit = defineEmits<{ close: []; update: [catalog: PersonaCatalog] }>()
type Slot = 'persona' | 'agent'
const labels = { persona: '主人格', agent: 'Muika Agent' }
const slots = ['persona', 'agent'] as const
const entry = computed(() => props.catalog.templates.find((item) => item.name === props.name))
const editable = computed(() => entry.value?.editable === true)
const canSave = computed(() => editable.value && writable('templates.update'))
const uses = computed(() => slots.filter((slot) => props.catalog[slot] === props.name).map((slot) => labels[slot]))
const assignmentReason = (slot: Slot) => capabilityReason('templates.assign', '/' + slot)
const source = ref('')
const dataSchema = shallowRef<ApiModel<'TemplateDataSchema'>>()
const dataText = ref('{}')
const dataDialog = ref(false)
const result = ref<string | null>(null)
const renderError = ref('')
const sourceError = ref('')
const sourceLoading = ref(true)
const saved = ref(false)
const pending = ref<'render' | 'save' | Slot>()
let mounted = true
onBeforeUnmount(() => (mounted = false))
const environment = new nunjucks.Environment(null, { autoescape: true })

async function readDataSchema() {
  try {
    const { data } = await coreApi('get', '/api/v1/templates/data-schema')
    if (!mounted) return
    dataSchema.value = data
    dataText.value = JSON.stringify(data.example, null, 2)
  } catch {
    // 字段说明加载失败不阻塞手写数据。
  }
}
readDataSchema()

const dataSummary = computed(() => {
  try {
    const value: unknown = JSON.parse(dataText.value || '{}')
    if (value === null || typeof value !== 'object' || Array.isArray(value)) return '数据必须是 JSON 对象。'
    return `已填写 ${Object.keys(value).length} 个顶层字段`
  } catch {
    return 'JSON 尚未完成'
  }
})

function applyData(text: string) {
  dataText.value = text
  dataDialog.value = false
  result.value = null
  renderError.value = ''
}

async function readSource() {
  sourceLoading.value = true
  sourceError.value = ''
  try {
    const { data } = await coreApi('get', '/api/v1/templates/source', { query: { name: props.name } })
    if (mounted) source.value = data.text
  } catch (err) {
    if (mounted) sourceError.value = errorText(err)
  } finally {
    if (mounted) sourceLoading.value = false
  }
}
readSource()

function render() {
  renderError.value = ''
  result.value = null
  let data: Record<string, unknown>
  try {
    const parsed: unknown = JSON.parse(dataText.value || '{}')
    if (parsed === null || typeof parsed !== 'object' || Array.isArray(parsed))
      throw new TypeError('数据必须是 JSON 对象。')
    data = parsed as Record<string, unknown>
  } catch (err) {
    renderError.value = '请输入有效的 JSON 对象。' + (err instanceof Error ? ' ' + err.message : '')
    return
  }
  try {
    result.value = environment.renderString(source.value, data)
  } catch (err) {
    renderError.value = '渲染失败：' + errorText(err)
  }
}

async function save() {
  if (!canSave.value || pending.value) return
  pending.value = 'save'
  renderError.value = ''
  try {
    const { data } = await coreApi('put', '/api/v1/templates/source', {
      body: { name: props.name, source: source.value },
    })
    if (!mounted) return
    source.value = data.text
    saved.value = true
    setTimeout(() => (saved.value = false), 2400)
    emit('update', props.catalog)
  } catch (err) {
    if (mounted) renderError.value = errorText(err)
  } finally {
    pending.value = undefined
  }
}

async function assign(slot: Slot) {
  if (assignmentReason(slot) || pending.value) return
  pending.value = slot
  renderError.value = ''
  try {
    const { data } = await coreApi('put', '/api/v1/templates/assignments/{slot}', {
      path: { slot },
      body: { name: props.name },
    })
    if (mounted) emit('update', data)
  } catch (err) {
    if (mounted) renderError.value = errorText(err)
  } finally {
    pending.value = undefined
  }
}
</script>

<template>
  <Modal :title="name" :max-width="1480" @close="!pending && $emit('close')">
    <div class="persona-dialog-layout">
      <section class="persona-source" aria-labelledby="persona-source-heading">
        <h3 id="persona-source-heading">模板源码<span v-if="!editable" class="muted small"> · 内置模板只读</span></h3>
        <VProgressLinear v-if="sourceLoading" indeterminate aria-label="正在读取模板源码" />
        <VAlert v-else-if="sourceError" type="error">
          {{ sourceError }}
          <VBtn size="small" variant="text" @click="readSource">重试</VBtn>
        </VAlert>
        <VTextarea
          v-else
          v-model="source"
          class="template-code source-code"
          aria-label="Jinja 模板源码"
          :readonly="!editable"
          rows="22"
        />
      </section>

      <div class="persona-controls">
        <section class="persona-operation" aria-labelledby="persona-preview-heading">
          <h3 id="persona-preview-heading">渲染</h3>
          <p class="muted small">渲染在浏览器内完成；数据由你自行填写，不会读取 Core 的记忆或状态。</p>
          <section class="data-summary" aria-label="模板数据">
            <div class="data-summary-heading">
              <div>
                <h4>模板数据</h4>
                <p class="muted small">{{ dataSummary }}</p>
              </div>
              <VBtn size="small" variant="tonal" @click="dataDialog = true">编辑模板数据</VBtn>
            </div>
          </section>
          <VAlert v-if="renderError" type="error">{{ renderError }}</VAlert>
          <div class="persona-actions">
            <VBtn color="primary" variant="flat" :loading="pending === 'render'" @click="render">
              <Play />渲染
            </VBtn>
            <VBtn v-if="editable" color="primary" variant="tonal" :disabled="!canSave" :loading="pending === 'save'" @click="save">
              <Save />保存模板
            </VBtn>
            <span v-if="saved" class="muted small">已保存</span>
          </div>
          <section v-if="result !== null" class="template-result" aria-live="polite">
            <h4>渲染结果</h4>
            <pre class="template-code result-code" tabindex="0" aria-label="渲染结果">{{ result || '模板输出为空。' }}</pre>
          </section>
        </section>

        <section class="persona-operation" aria-labelledby="persona-settings-heading">
          <h3 id="persona-settings-heading">用途</h3>
          <dl class="template-uses">
            <div><dt>当前用途</dt><dd aria-live="polite">{{ uses.join('、') || '未使用' }}</dd></div>
          </dl>
          <div v-if="uses.length < slots.length" class="persona-actions">
            <template v-for="slot in slots" :key="slot">
              <VBtn
                v-if="catalog[slot] !== name"
                color="primary"
                :disabled="!!assignmentReason(slot) || !!pending"
                :loading="pending === slot"
                @click="assign(slot)"
              ><Save />设为{{ labels[slot] }}模板</VBtn>
              <p v-if="catalog[slot] !== name && assignmentReason(slot)" class="muted small">{{ assignmentReason(slot) }}</p>
            </template>
          </div>
        </section>
      </div>
    </div>
  </Modal>
  <TemplateDataDialog
    v-if="dataDialog"
    :schema="dataSchema"
    :data="dataText"
    @close="dataDialog = false"
    @save="applyData"
  />
</template>

<style scoped>
.persona-dialog-layout {
  display: grid;
  grid-template-columns: minmax(0, 2fr) minmax(19rem, 1fr);
  align-items: start;
  gap: 20px;
  color: var(--fg);
}
.persona-source,
.persona-controls,
.persona-operation,
.template-result {
  display: grid;
  gap: 12px;
  min-width: 0;
}
.persona-dialog-layout h3 {
  font-size: 0.95rem;
}
.persona-operation {
  padding: 16px;
  border: 1px solid var(--line);
  border-radius: 12px;
  background: var(--bg);
}
.template-uses > div {
  padding-block: 0;
}
.persona-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}
.template-code :deep(textarea) {
  font: 0.85rem/1.6 ui-monospace, Consolas, monospace;
}
.variable-input :deep(textarea) {
  font: 0.85rem/1.55 ui-monospace, Consolas, monospace;
}
.result-code {
  max-block-size: 28dvh;
}
.data-summary {
  padding: 12px;
  border: 1px solid var(--line);
  border-radius: 12px;
  background: var(--bg);
}
.data-summary-heading {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}
.data-summary-heading h4 {
  margin: 0;
}
.data-summary-heading p {
  margin: 4px 0 0;
}
@media (max-width: 740px) {
  .persona-dialog-layout {
    grid-template-columns: minmax(0, 1fr);
    gap: 16px;
  }
  .source-code {
    block-size: auto;
    max-block-size: 42dvh;
  }
}
</style>
