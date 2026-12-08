<script setup lang="ts">
import { computed, ref } from 'vue'
import { Check, RotateCcw } from 'lucide-vue-next'
import type { ApiModel } from '../api/client'
import Modal from './Modal.vue'

type TemplateDataSchema = ApiModel<'TemplateDataSchema'>
const props = defineProps<{ schema?: TemplateDataSchema; data: string }>()
const emit = defineEmits<{ close: []; save: [data: string] }>()
const draft = ref(props.data)
const error = ref('')
const highlight = ref<HTMLElement>()
const input = ref<HTMLTextAreaElement>()
const fields = computed(() => props.schema?.fields ?? [])
const hasExample = computed(() => !!props.schema)
const fieldHint = '{{ 字段路径 }}'

const highlighted = computed(() => {
  const escaped = draft.value.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
  return (
    escaped.replace(
      /("(?:\\.|[^"\\])*")(\s*:)?|\b(?:true|false|null)\b|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?/g,
      (token: string, string: string | undefined, colon: string | undefined) => {
        if (string !== undefined) {
          const kind = colon ? 'json-key' : 'json-string'
          return `<span class="${kind}">${string}</span>${colon ?? ''}`
        }
        if (token === 'true' || token === 'false' || token === 'null')
          return `<span class="json-literal">${token}</span>`
        return `<span class="json-number">${token}</span>`
      },
    ) + '\n'
  )
})

function syncScroll() {
  if (!highlight.value || !input.value) return
  highlight.value.scrollTop = input.value.scrollTop
  highlight.value.scrollLeft = input.value.scrollLeft
}

function loadExample() {
  if (!props.schema) return
  draft.value = JSON.stringify(props.schema.example, null, 2)
  error.value = ''
}

function apply() {
  error.value = ''
  let value: unknown
  try {
    value = JSON.parse(draft.value || '{}')
  } catch {
    error.value = '请输入有效的 JSON。'
    return
  }
  if (value === null || typeof value !== 'object' || Array.isArray(value)) {
    error.value = '模板数据必须是 JSON 对象。'
    return
  }
  emit('save', JSON.stringify(value, null, 2))
}
</script>

<template>
  <Modal title="编辑模板数据" :max-width="1320" @close="$emit('close')">
    <div class="data-editor">
      <section class="data-json" aria-labelledby="data-json-heading">
        <h3 id="data-json-heading">模板数据（JSON 对象）</h3>
        <p class="muted small">渲染在浏览器内完成；数据由你自行填写，不会读取 Core 的记忆或状态。</p>
        <div class="json-editor">
          <pre ref="highlight" class="json-highlight" aria-hidden="true"><code v-html="highlighted" /></pre>
          <textarea
            ref="input"
            v-model="draft"
            class="json-input"
            spellcheck="false"
            wrap="off"
            aria-label="模板数据 JSON"
            @scroll="syncScroll"
          />
        </div>
        <VAlert v-if="error" type="error">{{ error }}</VAlert>
        <div class="data-actions">
          <VBtn variant="text" :disabled="!hasExample" @click="loadExample"><RotateCcw />载入示例数据</VBtn>
          <VSpacer />
          <VBtn variant="text" @click="$emit('close')">取消</VBtn>
          <VBtn color="primary" @click="apply"><Check />应用</VBtn>
        </div>
      </section>

      <aside class="data-fields" aria-labelledby="data-fields-heading">
        <h3 id="data-fields-heading">可用字段（{{ fields.length }}）</h3>
        <p class="muted small">模板里用 <code>{{ fieldHint }}</code> 读取；未列出的字段也可手写。</p>
        <ul>
          <li v-for="field in fields" :key="field.path">
            <div class="field-heading">
              <code>{{ field.path }}</code>
              <span class="field-type">{{ field.type }}</span>
              <span v-if="field.readonly" class="field-readonly">只读</span>
            </div>
            <p class="muted small">{{ field.description }}</p>
          </li>
        </ul>
      </aside>
    </div>
  </Modal>
</template>

<style scoped>
.data-editor {
  display: grid;
  grid-template-columns: minmax(0, 1.25fr) minmax(0, 1fr);
  gap: 20px;
  block-size: min(66dvh, 40rem);
  min-block-size: 0;
  color: var(--fg);
}
.data-json,
.data-fields {
  display: grid;
  gap: 8px;
  min-block-size: 0;
  min-width: 0;
}
.data-json {
  grid-template-rows: auto auto minmax(0, 1fr) auto auto;
}
.data-fields {
  grid-template-rows: auto auto minmax(0, 1fr);
  padding: 12px;
  border: 1px solid var(--line);
  border-radius: 12px;
  background: var(--bg);
}
.data-fields ul {
  display: grid;
  align-content: start;
  gap: 10px;
  min-block-size: 0;
  margin: 0;
  padding: 0 4px 0 0;
  overflow: auto;
  list-style: none;
}
.field-heading {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 4px 8px;
}
.field-heading code {
  color: var(--accent);
}
.field-type {
  color: var(--muted);
  font-size: 0.8rem;
}
.field-readonly {
  border-radius: 999px;
  padding: 0 6px;
  background: var(--wash);
  color: var(--muted);
  font-size: 0.75rem;
}
.data-fields li p {
  margin: 0;
}
.json-editor {
  position: relative;
  min-block-size: 0;
  overflow: hidden;
  border: 1px solid var(--line);
  border-radius: 8px;
  background: var(--wash);
}
.json-highlight,
.json-input {
  position: absolute;
  inset: 0;
  margin: 0;
  padding: 12px;
  border: 0;
  font: 0.85rem/1.55 ui-monospace, Consolas, monospace;
  tab-size: 2;
  white-space: pre;
}
.json-highlight {
  overflow: hidden;
  color: var(--fg);
  pointer-events: none;
}
.json-input {
  resize: none;
  background: transparent;
  color: transparent;
  caret-color: var(--fg);
  outline: none;
  overflow: auto;
}
.json-input::selection {
  background: rgba(148, 84, 68, 0.28);
}
.json-key {
  color: var(--accent);
}
.json-string {
  color: rgb(var(--v-theme-secondary));
}
.json-number {
  color: rgb(var(--v-theme-warning));
}
.json-literal {
  color: var(--muted);
  font-weight: 600;
}
.data-actions {
  display: flex;
  align-items: center;
  gap: 8px;
}
@media (max-width: 900px) {
  .data-editor {
    grid-template-columns: minmax(0, 1fr);
    block-size: auto;
    max-block-size: 78dvh;
    overflow: auto;
  }
  .data-fields {
    max-block-size: 30dvh;
  }
  .json-editor {
    block-size: 40dvh;
  }
}
</style>
