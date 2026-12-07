<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { Blocks, Puzzle, Search } from 'lucide-vue-next'
import type { ApiModel } from '../api/client'
import { coreApi, writable, pending, errorText, dirty, tell } from './store'
import Fields, { type Field, type Value } from './Fields.vue'
import Modal from './Modal.vue'
import PageHeader from './PageHeader.vue'
import CatalogCard from './CatalogCard.vue'
type Extension = ApiModel<'ExtensionView'>
const plugins = ref<Extension[]>([])
const query = ref<string | null>('')
const detail = ref<Extension>()
const editor = ref<Extension>()
const config = ref<ApiModel<'ExtensionConfig'>>()
const error = ref('')
const loading = ref(true)
const editorError = ref('')
const values = ref<ApiModel<'ExtensionConfigUpdate'>['values']>({})
const secrets = ref<Record<string, string | null>>({})
const readOnly = computed(() => !writable('extensions.update_config'))
const rows = computed(() => {
  const keyword = query.value?.trim().toLowerCase() ?? ''
  return plugins.value.filter(p => (p.name + ' ' + p.id + ' ' + p.description).toLowerCase().includes(keyword))
})
async function load() {
  loading.value = true
  error.value = ''
  try {
    const { data } = await coreApi('get', '/api/v1/extensions')
    plugins.value = data.items
  } catch (err) {
    error.value = errorText(err)
  } finally {
    loading.value = false
  }
}
onMounted(load)
const labels: Record<string,string> = { provider: '搜索服务', api_key: 'API 密钥' }
const editorFields = computed<Field[]>(() => config.value?.fields.map(field => ({
  key: field.key, label: labels[field.key] ?? field.key, kind: field.kind === 'text' ? undefined : field.kind,
  choices: field.options ?? undefined,
  readonly: config.value?.capabilities[field.key]?.available === false,
  hint: config.value?.capabilities[field.key]?.available === false ? '由进程环境管理。' :
    config.value?.hasSecret.includes(field.key) ? '已保存，留空保留。' : undefined,
})) ?? [])
const editorValues = computed(() => Object.assign(
  Object.fromEntries(config.value?.fields.map(field => [field.key, field.value]) ?? []),
  values.value, secrets.value,
))
function change(key: string, value: Value) {
  if (config.value?.fields.find(field => field.key === key)?.kind === 'password') secrets.value[key] = String(value ?? '')
  else if (value !== null && !Array.isArray(value)) values.value[key] = value
  dirty.value = true
}
async function configure(plugin: Extension) {
  editor.value = plugin
  config.value = undefined
  editorError.value = ''
  secrets.value = {}
  values.value = {}
  dirty.value = false
  try {
    const { data } = await coreApi('get', '/api/v1/extensions/{id}/config', { path: { id: plugin.id } })
    if (editor.value !== plugin) return
    config.value = data
  } catch (err) {
    editorError.value = errorText(err)
  }
}
function clearSecret(key: string, clear: boolean) {
  secrets.value[key] = clear ? null : ''
  dirty.value = true
}
function close() {
  if (pending.value) return
  editor.value = undefined
  dirty.value = false
}
function enabledReason(plugin: Extension) {
  if (plugin.builtin) return '内置插件不能停用。'
  if (!plugin.canSetEnabled.available) return '当前插件不能切换启用状态。'
  return writable('extensions.set_enabled') ? '' : 'Core 未连接。'
}
async function setEnabled(plugin: Extension, enabled: boolean) {
  if (pending.value || enabledReason(plugin)) return
  pending.value = true
  try {
    await coreApi('put', '/api/v1/extensions/{id}/enabled', { path: { id: plugin.id }, body: { enabled } })
    await load()
  } catch (err) {
    error.value = errorText(err)
  } finally {
    pending.value = false
  }
}
async function save() {
  if (!editor.value || !config.value || readOnly.value || pending.value) return
  pending.value = true
  editorError.value = ''
  try {
    await coreApi('put', '/api/v1/extensions/{id}/config', {
      path: { id: editor.value.id },
      body: {
        values: values.value,
        secrets: Object.fromEntries(Object.entries(secrets.value).flatMap<[string, { action: 'clear' } | { action: 'replace'; value: string }]>(([key, value]) =>
          value === null ? [[key, { action: 'clear' }]] :
            value ? [[key, { action: 'replace', value }]] : [],
        )),
      },
    })
    editor.value = undefined
    dirty.value = false
    tell('扩展配置已保存，重启 Core 后生效。')
    await load()
  } catch (err) {
    editorError.value = errorText(err)
  } finally {
    pending.value = false
  }
}
</script>
<template>
  <PageHeader title="扩展" description="查看已安装插件。" />
  <div class="toolbar">
    <VTextField v-model="query" type="search" label="搜索已安装插件" clearable>
      <template #prepend-inner><Search /></template>
    </VTextField>
  </div>
  <VAlert v-if="error" type="error">
    {{ error }}
    <VBtn variant="text" color="primary" @click="load">重试</VBtn>
  </VAlert>
  <VProgressLinear v-if="loading" indeterminate aria-label="正在读取已安装插件" />
  <p v-else-if="!rows.length" class="empty">{{ query ? '没有匹配的插件。' : '暂无已安装插件。' }}</p>
  <div v-else class="catalog-grid">
    <CatalogCard v-for="p in rows" :key="p.id" :title="p.name" :description="p.description">
      <template #icon><component :is="p.builtin ? Blocks : Puzzle" /></template>
      <template v-if="p.builtin || (p.enabled && !p.loaded)" #labels>
        <VChip v-if="p.builtin" variant="outlined">内置</VChip>
        <VChip v-if="p.enabled && !p.loaded" variant="outlined">未加载</VChip>
      </template>
      <template #control>
        <VTooltip :text="enabledReason(p) || (p.enabled ? '停用' : '启用')">
          <template #activator="{ props }">
            <span v-bind="props">
              <VSwitch
                class="plugin-switch"
                :model-value="p.enabled"
                color="success"
                inset
                :disabled="pending || !!enabledReason(p)"
                :aria-label="'启用 ' + p.name"
                @update:model-value="setEnabled(p, !!$event)"
              />
            </span>
          </template>
        </VTooltip>
      </template>
      <template #actions>
        <VBtn size="small" variant="text" :aria-label="p.name + ' 详情'" @click="detail = p">详情</VBtn>
        <VBtn v-if="p.canConfigure.available" size="small" color="primary" :aria-label="'配置 ' + p.name" @click="configure(p)">
          配置
        </VBtn>
      </template>
    </CatalogCard>
  </div>
  <Modal v-if="detail" :title="detail.name" @close="detail = undefined">
    <p class="text-body-1">{{ detail.description }}</p>
    <dl>
      <div>
        <dt>插件 ID</dt>
        <dd>{{ detail.id }}</dd>
      </div>
      <div>
        <dt>来源</dt>
        <dd>{{ detail.builtin ? '内置' : '本地插件' }}</dd>
      </div>
      <div v-if="detail.usage">
        <dt>用法</dt>
        <dd>{{ detail.usage }}</dd>
      </div>
    </dl>
    <a
      v-if="/^https?:\/\//i.test(detail.homepage)"
      :href="detail.homepage"
      target="_blank"
      rel="noopener noreferrer"
      class="text-primary"
    >
      插件主页
    </a>
  </Modal>
  <Modal v-if="editor" :title="editor.name" @close="close">
    <form @submit.prevent="save">
      <VAlert v-if="editorError" type="error">{{ editorError }}</VAlert>
      <VProgressLinear v-if="!config && !editorError" indeterminate />
      <Fields :fields="editorFields" :values="editorValues" :readonly="readOnly" @change="change" />
      <template v-if="!readOnly">
        <VCheckbox
          v-for="key in config?.hasSecret.filter(name => config?.capabilities[name]?.available !== false)"
          :key="key" :label="'清除' + (labels[key] ?? key)"
          :model-value="secrets[key] === null" hide-details
          @update:model-value="clearSecret(key, !!$event)"
        />
      </template>
      <footer>
        <VBtn type="button" class="cancel-action" variant="text" :disabled="pending" @click="close">{{ readOnly ? '关闭' : '取消' }}</VBtn>
        <VBtn v-if="!readOnly" type="submit" color="primary" variant="tonal" :disabled="!dirty || pending">保存</VBtn>
      </footer>
    </form>
  </Modal>
</template>

<style scoped>
.plugin-switch :deep(.v-selection-control:not(.v-selection-control--dirty) .v-switch__track) {
  border: 1px solid var(--muted);
  background: var(--wash);
  opacity: 1;
}
.plugin-switch :deep(.v-selection-control:not(.v-selection-control--dirty) .v-switch__thumb) {
  background: var(--muted);
}
</style>

