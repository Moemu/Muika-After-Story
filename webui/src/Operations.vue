<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import PageHeader from './PageHeader.vue'
import { Copy } from 'lucide-vue-next'
import type { ApiModel } from '../api/client'
import { coreApi, errorText, writable, runtime, pending, tell } from './store'
import Modal from './Modal.vue'
const props = defineProps<{ page: 'logs' | 'tasks' }>()
type Task = ApiModel<'TaskView'>
const selected = ref<Task>()
const review = ref<ApiModel<'ReviewView'>>()
const version = ref<string>()
const filter = ref('全部')
const query = ref('')
const items = ref<Task[]>([])
const error = ref('')
const reviewError = ref('')
const wake = ref('')
const status: Record<Task['status'], string> = {
  queued: '排队中', running: '运行中', recovering: '恢复中', blocked: '等待处理',
  completed: '已完成', failed: '失败', cancelled: '已取消',
}
const tasks = computed(() => items.value.filter(task => filter.value === '全部' ||
  (filter.value === '待审查' ? task.status === 'blocked' && task.reviewId :
    ['completed', 'failed', 'cancelled'].includes(task.status))))
const logs = computed(() => (runtime.value?.log ?? '').split('\n')
  .filter(line => line.toLowerCase().includes(query.value.toLowerCase())).join('\n'))
const reason = computed(() => {
  if (!writable('reviews.decide')) return 'Core 未连接。'
  const capability = review.value?.canDecide
  if (capability?.available !== false || wake.value) return ''
  if (capability.reason === 'already_decided') return '此审查已有决定。'
  if (capability.reason === 'review_expired') return '此审查已失效。'
  return '此审查当前不可提交。'
})
async function load() {
  try {
    items.value = (await coreApi('get', '/api/v1/tasks')).data.items
    error.value = ''
  } catch (err) {
    error.value = errorText(err)
  }
}
watch(() => props.page, page => { if (page === 'tasks') void load() }, { immediate: true })
async function openTask(task: Task) {
  selected.value = task
  review.value = undefined
  version.value = undefined
  reviewError.value = ''
  wake.value = ''
  if (!task.reviewId) return
  try {
    const response = await coreApi('get', '/api/v1/reviews/{id}', { path: { id: task.reviewId } })
    if (selected.value === task) {
      review.value = response.data
      version.value = response.etag ?? undefined
    }
  } catch (err) {
    if (selected.value === task) reviewError.value = errorText(err)
  }
}
async function decide(decision: 'approved' | 'denied') {
  if (!review.value || !version.value || pending.value || reason.value) return
  pending.value = true
  reviewError.value = ''
  try {
    const { data, etag } = await coreApi('put', '/api/v1/reviews/{id}/decision', {
      path: { id: review.value.id }, version: version.value, body: { decision },
    })
    review.value = data.review
    version.value = etag ?? undefined
    wake.value = data.taskWake === 'needs_reconciliation' ? '决定已记录，任务继续状态待核对。' : ''
    await load()
  } catch (err) {
    reviewError.value = errorText(err)
  } finally {
    pending.value = false
  }
}
async function copy() {
  try {
    await navigator.clipboard.writeText(logs.value)
    tell('已复制当前日志')
  } catch {
    tell('浏览器禁止复制，请选中日志后复制')
  }
}
</script>
<template>
  <template v-if="page === 'logs'">
    <PageHeader title="面板日志" description="查看 WebUI 的操作记录。">
      <template #actions>
        <VBtn @click="copy" :disabled="!logs">
          <Copy />
          复制日志
        </VBtn>
      </template>
    </PageHeader>
    <div class="toolbar">
      <VTextField v-model="query" label="查找日志" type="search" />
    </div>
    <pre class="console" aria-label="完整日志">{{ logs || '没有匹配的日志。' }}</pre>
  </template>
  <template v-else-if="page === 'tasks'">
    <PageHeader title="任务与审查" description="查看任务记录和待审查的修改。" />
    <VAlert v-if="error" type="error">{{ error }} <VBtn variant="text" @click="load">重试</VBtn></VAlert>
    <VTabs v-model="filter" class="tabs" aria-label="任务状态">
      <VTab v-for="s in ['全部', '待审查', '已结束']" :key="s" :value="s">{{ s }}</VTab>
    </VTabs>
    <VTable class="tablewrap task-table">
      <thead>
        <tr>
          <th>任务</th>
          <th>类型</th>
          <th>状态</th>
          <th>创建时间</th>
          <th>操作</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="t in tasks" :key="t.id">
          <td class="task-name">{{ t.title }}</td>
          <td>{{ t.reviewId ? '带审查' : '任务' }}</td>
          <td>
            <VChip :color="t.status === 'completed' ? 'success' : undefined">
              {{ status[t.status] }}
            </VChip>
          </td>
          <td class="task-time"><time :datetime="t.createdAt">{{ new Date(t.createdAt).toLocaleString() }}</time></td>
          <td><VBtn color="primary" variant="text" size="small" @click="openTask(t)">详情</VBtn></td>
        </tr>
        <tr v-if="!tasks.length">
          <td colspan="5" class="task-name">暂无本地任务。</td>
        </tr>
      </tbody>
    </VTable>

    <Modal v-if="selected" :title="selected.title" @close="!pending && (selected = undefined)">
      <p>任务状态 {{ status[selected.status] }}</p>
      <VAlert v-if="reviewError" type="error">{{ reviewError }}</VAlert>
      <section v-if="review" class="mt-4">
        <h3>审查依据</h3>
        <p class="mt-2">{{ review.reason }}</p>
        <p v-if="review.impact" class="mt-2">{{ review.impact }}</p>
        <ul v-if="Object.keys(review.files).length" class="mt-2">
          <li v-for="(hash, file) in review.files" :key="file"><code>{{ file }}</code> · {{ hash.slice(0, 12) }}</li>
        </ul>
        <p v-if="wake || reason" class="page-note">{{ wake || reason }}</p>
      </section>
      <footer v-if="review?.status === 'pending' || wake">
        <VBtn v-if="review?.status !== 'approved'" :disabled="pending || !!reason" @click="decide('denied')">拒绝</VBtn>
        <VBtn v-if="review?.status !== 'denied'" color="primary" variant="flat" :disabled="pending || !!reason" @click="decide('approved')">批准这次变更</VBtn>
      </footer>
    </Modal>
  </template>
</template>

<style scoped>
@media (max-width: 680px) {
  .task-table {
    border: 0;
  }
  .task-table :deep(.v-table__wrapper > table) {
    display: block;
  }
  .task-table thead {
    position: absolute;
    width: 1px;
    height: 1px;
    clip-path: inset(50%);
    overflow: hidden;
  }
  .task-table tbody {
    display: grid;
    gap: 12px;
  }
  .task-table tbody tr {
    display: grid;
    grid-template-columns: minmax(0, 1fr) auto;
    align-items: center;
    gap: 8px 12px;
    padding: 12px 14px;
    border: 1px solid var(--line);
    border-radius: 12px;
  }
  .task-table.tablewrap :deep(.v-table__wrapper > table > tbody > tr > td) {
    height: auto;
    padding: 0;
    border: 0;
    overflow-wrap: anywhere;
  }
  .task-table td:nth-child(odd):not(.task-name) {
    justify-self: end;
  }
  .task-name {
    grid-column: 1 / -1;
    font-weight: 620;
  }
  .task-time {
    color: var(--muted);
  }
}
</style>
