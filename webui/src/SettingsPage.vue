<script setup lang="ts">
import { computed, onMounted, ref, shallowRef } from 'vue'
import PageHeader from './PageHeader.vue'
import { Save } from 'lucide-vue-next'
import type { ApiModel } from '../api/client'
import { coreApi, capabilities, capabilityReason, errorText, modelCatalog, pending, dirty, connections, tell, writable, invalidateCapabilities } from './store'
import Modal from './Modal.vue'
import PasswordForm from './PasswordForm.vue'
import Fields, { type Field, type Value } from './Fields.vue'
const snapshot = shallowRef<ApiModel<'SettingsView'>>()
const readOnly = computed(() => !writable('settings.patch'))
const draft = ref<Record<string, Value>>({}),
  error = ref(''),
  tab = ref('WebUI')
const changePassword = ref(false)
function passwordSaved() {
  changePassword.value = false
  tell('密码已更新')
}
const f = (key: string, label: string, kind?: Field['kind'], more: Partial<Field> = {}): Field => ({
  key,
  label,
  kind,
  ...more,
})
const model = () => [
  { value: '', label: '跟随上级模型' },
  ...(modelCatalog.value?.models ?? []).map((m) => ({ value: m.id, label: m.name })),
]
const groups = computed(() => [
  {
    name: 'WebUI',
    fields: [],
  },
  {
    name: '对话与模型',
    fields: [
      f('player_timezone', '玩家时区'),
      f('heartbeat_intensity', '内心思考强度', 'select', { choices: ['off', 'low', 'medium', 'high'] }),
      f('enable_agent', '启用行动 Agent', 'check'),
      f('enable_auto_reflection', '自动整理日记', 'check'),
      f('agent_model', 'Agent 模型', 'select', { choices: model() }),
      f('session_summarize_model', '整理模型', 'select', { choices: model() }),
    ],
  },
  {
    name: '权限与审查',
    fields: [
      f('action_permission', '行动权限', 'select', {
        choices: [
          { value: 'read_only', label: '只读' },
          { value: 'write', label: '允许写入' },
          { value: 'self_modify', label: '允许自修改' },
        ],
      }),
      f('code_review_mode', '审查方式', 'select', {
        choices: [
          { value: 'auto', label: '自动审查' },
          { value: 'manual', label: '手动审查' },
        ],
      }),
      f('code_review_model', '审查模型', 'select', { choices: model() }),
      f('fs_allowed_paths', '允许访问的目录', 'list', {
        wide: true,
        hint: '每行一个目录。留空时关闭文件系统工具。',
      }),
      f('plugin_import_blacklist', '插件禁止导入的模块', 'list', { wide: true }),
    ],
  },
  {
    name: '网络',
    fields: [f('proxy', '出站代理')],
  },
  {
    name: '数据与日志',
    fields: [
      f('data_dir', '数据目录'),
      f('plugins_dir', '插件目录'),
      f('self_mod_backup_dir', '自修改备份目录'),
      f('scratch_retention_days', '工作区保留天数', 'number', { min: 0 }),
      f('log_level', '日志级别', 'select', { choices: ['DEBUG', 'INFO', 'WARNING', 'ERROR'] }),
      f('mas_log_only', '只显示框架日志', 'check'),
      f('load_user_skills', '加载用户技能', 'check'),
      f('enable_plugin_hot_reload', '监听插件变更', 'check'),
    ],
  },
  {
    name: '变更感知',
    fields: [
      f('self_change_awareness_enabled', '启用变更感知', 'check'),
      f('self_change_settle_seconds', '静默等待（秒）', 'number', { min: 0 }),
      f('self_change_min_interval_seconds', '最短投递间隔（秒）', 'number', { min: 0 }),
      f('self_change_max_defer_seconds', '最长延后（秒）', 'number', { min: 0 }),
    ],
  },
])
const fields = computed(() => groups.value.find((g) => g.name === tab.value)!.fields.map(field => {
  const capability = capabilities.value?.fields['settings.patch']?.['/' + field.key]
  return { ...field, readonly: capability?.available === false, hint: capability?.reason ? capabilityReason('settings.patch', '/' + field.key) : field.hint }
}))
let original: Record<string, Value> = {}
function apply(data: ApiModel<'SettingsView'>) {
  snapshot.value = data
  original = { ...data.effective, ...data.pending } as Record<string, Value>
  cancel()
}
onMounted(async () => {
  try {
    const response = await coreApi('get', '/api/v1/settings')
    apply(response.data)
  } catch (err) {
    error.value = errorText(err)
  }
})
function change(key: string, value: Value) {
  draft.value[key] = value
  dirty.value = Object.keys(draft.value).some(key => JSON.stringify(draft.value[key]) !== JSON.stringify(original[key]))
  error.value = ''
}
function cancel() {
  draft.value = { ...original }
  dirty.value = false
  error.value = ''
}
async function save() {
  if (readOnly.value || pending.value) return
  const body: Partial<ApiModel<'SettingsView'>['effective']> = Object.fromEntries(
    Object.entries(draft.value).filter(([key, value]) => JSON.stringify(value) !== JSON.stringify(original[key]))
      .map(([key, value]) => [key, Array.isArray(value) ? value.map(item => item.trim()).filter(Boolean) : value]),
  )
  pending.value = true
  try {
    const response = await coreApi('patch', '/api/v1/settings', { body })
    apply(response.data)
    invalidateCapabilities()
    tell(Object.values(response.data.changes).includes('restart_required') ? '设置已保存，重启 Core 后生效。' : '设置已生效。')
  } catch (err) {
    error.value = errorText(err)
  } finally {
    pending.value = false
  }
}
</script>
<template>
  <PageHeader title="设置" description="查看连接状态，管理实例配置和管理员密码。" />
  <VTabs v-model="tab" class="tabs" show-arrows aria-label="设置分类">
    <VTab v-for="g in groups" :key="g.name" :value="g.name">{{ g.name }}</VTab>
  </VTabs>
  <VCard v-if="tab === 'WebUI'" tag="section" class="panel">
    <header>
      <h2>运行时连接</h2>
      <VBtn @click="changePassword = true">修改管理员密码</VBtn>
    </header>
    <dl>
      <div>
        <dt>服务</dt>
        <dd>{{ connections?.role === 'gateway' ? 'Gateway' : 'Core' }}</dd>
      </div>
      <div>
        <dt>连接</dt>
        <dd>{{ connections ? '在线' : '暂不可用' }}</dd>
      </div>
      <div v-if="connections?.activeNode">
        <dt>活动 Core</dt>
        <dd>{{ connections.activeNode }}</dd>
      </div>
    </dl>
  </VCard>
  <form v-else class="settings-form" @submit.prevent="save">
    <p v-if="snapshot && Object.keys(snapshot.pending).length" class="page-note">有待生效设置。使用 Core 的 .restart 指令或进程管理入口重启后生效。</p>
    <Fields v-if="snapshot" :fields="fields" :values="draft" :readonly="readOnly" @change="change" />
    <VAlert v-if="error" type="error" class="mt-4">{{ error }}</VAlert>
    <footer>
      <VBtn type="button" class="cancel-action" :disabled="readOnly || !dirty || pending" @click="cancel">取消</VBtn>
      <span v-if="dirty" class="muted small">有未保存的修改</span>
      <VBtn type="submit" color="primary" variant="flat" :disabled="readOnly || !dirty || pending">
        <Save />
        保存设置
      </VBtn>
    </footer>
  </form>
  <Modal v-if="changePassword" title="修改管理员密码" @close="changePassword = false">
    <PasswordForm @cancel="changePassword = false" @saved="passwordSaved" />
  </Modal>
</template>
