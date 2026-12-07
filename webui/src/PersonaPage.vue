<script setup lang="ts">
import { ref, shallowRef, watch } from 'vue'
import { FileCode2, Plus, RefreshCw, Trash2 } from 'lucide-vue-next'
import type { ApiModel } from '../api/client'
type PersonaCatalog = ApiModel<'TemplateCatalog'>
type PersonaTemplate = ApiModel<'PersonaTemplate'>
import { connections, errorText, coreApi } from './store'
import Modal from './Modal.vue'
import PageHeader from './PageHeader.vue'
import PersonaDialog from './PersonaDialog.vue'

const catalog = shallowRef<PersonaCatalog>()
const selected = shallowRef<PersonaTemplate>()
const error = ref('')
const creating = ref(false)
const newName = ref('')
const newSource = ref('')
const createError = ref('')
const creatingPending = ref(false)
const deleting = ref('')
function update(data: PersonaCatalog) {
  catalog.value = data
}
const reload = ref(0)

watch(
  [() => connections.value?.epoch, () => connections.value?.coreInstance, reload],
  async (_, __, onCleanup) => {
    let current = true
    onCleanup(() => (current = false))
    selected.value = undefined
    catalog.value = undefined
    error.value = ''
    try {
      const { data } = await coreApi('get', '/api/v1/templates')
      if (current) update(data)
    } catch (err) {
      if (current) error.value = errorText(err)
    }
  },
  { immediate: true },
)

async function createTemplate() {
  if (creatingPending.value) return
  createError.value = ''
  creatingPending.value = true
  try {
    await coreApi('post', '/api/v1/templates', { body: { name: newName.value.trim(), source: newSource.value } })
    creating.value = false
    newName.value = ''
    newSource.value = ''
    reload.value++
  } catch (err) {
    createError.value = errorText(err)
  } finally {
    creatingPending.value = false
  }
}

async function removeTemplate(entry: PersonaTemplate) {
  if (deleting.value || !window.confirm(`删除模板 ${entry.name}？`)) return
  deleting.value = entry.name
  error.value = ''
  try {
    await coreApi('delete', '/api/v1/templates/{name}', { path: { name: entry.name } })
    reload.value++
  } catch (err) {
    error.value = errorText(err)
  } finally {
    deleting.value = ''
  }
}
</script>

<template>
  <PageHeader title="人格模板" description="查看模板源码、在浏览器内渲染并配置用途。">
    <template #actions>
      <VBtn @click="creating = true"><Plus />新建模板</VBtn>
      <VBtn @click="reload++"><RefreshCw />刷新列表</VBtn>
    </template>
  </PageHeader>
  <VAlert v-if="error" type="error">{{ error }}</VAlert>
  <VProgressLinear v-else-if="!catalog" indeterminate aria-label="正在读取人格模板" />
  <p v-else-if="!catalog.templates.length" class="empty">暂无人格模板。</p>
  <div v-else class="catalog-grid">
    <VCard
      v-for="entry in catalog.templates"
      :key="entry.name"
      tag="article"
      variant="outlined"
      class="template-card"
      :class="{ 'template-card-current': catalog.persona === entry.name }"
      role="button"
      tabindex="0"
      @click="selected = entry"
      @keydown.enter="selected = entry"
    >
      <FileCode2 aria-hidden="true" />
      <div>
        <h2>{{ entry.name }}</h2>
        <div class="template-card-meta">
          <span class="muted small">{{ entry.source === 'builtin' ? '内置模板' : '用户模板' }}</span>
          <span v-if="catalog.persona === entry.name" class="current-persona small">当前主人格</span>
        </div>
      </div>
      <VBtn
        v-if="entry.editable"
        class="delete-template"
        icon
        variant="text"
        size="small"
        aria-label="删除用户模板"
        :loading="deleting === entry.name"
        @click.stop="removeTemplate(entry)"
      ><Trash2 /></VBtn>
    </VCard>
  </div>

  <PersonaDialog
    v-if="catalog && selected"
    :catalog="catalog"
    :name="selected.name"
    @close="selected = undefined"
    @update="update"
  />

  <Modal v-if="creating" title="新建用户模板" :max-width="880" @close="!creatingPending && (creating = false)">
    <div class="create-template">
      <VTextField v-model="newName" label="文件名" placeholder="custom.md.jinja2" :disabled="creatingPending" />
      <VTextarea
        v-model="newSource"
        class="template-code"
        label="模板源码（Jinja2）"
        rows="18"
        :disabled="creatingPending"
      />
      <VAlert v-if="createError" type="error">{{ createError }}</VAlert>
      <div class="create-actions">
        <VBtn variant="text" :disabled="creatingPending" @click="creating = false">取消</VBtn>
        <VBtn color="primary" :disabled="!newName.trim()" :loading="creatingPending" @click="createTemplate">创建</VBtn>
      </div>
    </div>
  </Modal>
</template>

<style scoped>
.template-card.v-card {
  display: flex;
  align-items: flex-start;
  gap: 12px;
  min-width: 0;
  padding: 16px;
  border-color: var(--line);
  color: var(--fg);
  text-align: start;
  overflow-wrap: anywhere;
  cursor: pointer;
}
.template-card :deep(.lucide) {
  margin-block-start: 3px;
  color: var(--accent);
}
.template-card-current.v-card {
  border-color: var(--accent);
}
.template-card-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 4px 8px;
  margin-block-start: 6px;
}
.current-persona {
  border-radius: 999px;
  padding: 1px 8px;
  background: var(--wash);
  color: var(--accent);
  font-weight: 600;
}
.delete-template {
  margin-inline-start: auto;
}
.create-template {
  display: grid;
  gap: 12px;
}
.template-code :deep(textarea) {
  font: 0.85rem/1.6 ui-monospace, Consolas, monospace;
}
.create-actions {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
}
</style>
