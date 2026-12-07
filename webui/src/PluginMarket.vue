<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, shallowRef } from 'vue'
import { Puzzle, RefreshCw, Search } from 'lucide-vue-next'
import { requestApi, RequestError, type ApiModel } from '../api/client'
import { connections, errorText, coreApi, writable, marketReceipt } from './store'
import Modal from './Modal.vue'
import PageHeader from './PageHeader.vue'
import CatalogCard from './CatalogCard.vue'
type MarketAction = ApiModel<'MarketOperationRequest'>
const catalog = shallowRef<ApiModel<'MarketCatalog'>>()
const operation = shallowRef<ApiModel<'MarketOperation'>>()
const query = ref<string | null>('')
const catalogError = ref('')
const stateError = ref('')
const submitError = ref('')
const fetching = ref(false)
const sending = ref(false)
const confirmation = shallowRef<MarketAction & { key: string }>()
const core = computed(() => connections.value?.activeNode || '当前 Core')
const labels = { install: '安装', update: '更新', remove: '卸载', refresh: '刷新索引' }
const actionLabel = computed(() => confirmation.value ? labels[confirmation.value.action] : '')
const statuses = { loaded: '已安装', unloaded: '未加载', missing: '文件缺失' }
const busy = computed(() => sending.value || operation.value?.status === 'running' || operation.value?.status === 'queued')
const readOnly = computed(() => !writable('market.submit'))
const cards = computed(() => {
  const installed = new Map(catalog.value?.installed.map(entry => [entry.id, entry]))
  const keyword = query.value?.trim().toLowerCase() ?? ''
  return (catalog.value?.entries ?? []).filter(entry => entry.kind === 'plugin' && !entry.withdrawn)
    .filter(entry => (entry.id + ' ' + entry.description).toLowerCase().includes(keyword))
    .map(entry => {
      const [owner, name] = entry.id.split('/')
      return { entry, owner, name, local: installed.get(entry.id) }
    })
})
let mounted = true
let timer: ReturnType<typeof setTimeout>
onBeforeUnmount(() => { mounted = false; clearTimeout(timer) })
async function load() {
  fetching.value = true
  catalogError.value = ''
  try {
    catalog.value = (await coreApi('get', '/api/v1/market')).data
  } catch (err) {
    catalogError.value = errorText(err)
  } finally {
    fetching.value = false
  }
}
async function poll() {
  clearTimeout(timer)
  const receipt = marketReceipt.value
  if (!receipt || !mounted) return
  try {
    const { data } = await requestApi('get', '/api/v1/market/operations/{id}', {
      path: { id: receipt.id }, query: { nodeId: receipt.nodeId },
    })
    if (!mounted || marketReceipt.value !== receipt) return
    stateError.value = ''
    operation.value = data
    if (data.status === 'queued' || data.status === 'running') timer = setTimeout(poll, 1500)
    else await load()
  } catch (err) {
    if (!mounted || marketReceipt.value !== receipt) return
    if (err instanceof RequestError && [404, 410].includes(err.status)) {
      marketReceipt.value = undefined
      operation.value = undefined
      stateError.value = '原节点回执已失效。'
      return
    }
    stateError.value = '原节点的操作结果待核对。' + errorText(err)
    timer = setTimeout(poll, 3000)
  }
}
onMounted(() => { void load(); void poll() })
function operationKey() {
  const bytes = crypto.getRandomValues(new Uint8Array(16))
  bytes[6] = (bytes[6] & 15) | 64
  bytes[8] = (bytes[8] & 63) | 128
  const hex = Array.from(bytes, byte => byte.toString(16).padStart(2, '0')).join('')
  return [hex.slice(0, 8), hex.slice(8, 12), hex.slice(12, 16), hex.slice(16, 20), hex.slice(20)].join('-')
}
function choose(id: string, action: MarketAction['action']) {
  if (readOnly.value || busy.value) return
  submitError.value = ''
  confirmation.value = { id, action, key: operationKey() }
}
async function submit(refreshOnly = false) {
  const selected = confirmation.value
  if (busy.value || (!refreshOnly && !selected)) return
  const key = refreshOnly ? operationKey() : selected!.key
  const topology = connections.value
  const nodeId = topology?.nodes.find(node => node.name === topology.activeNode)?.origin || topology?.activeNode || catalog.value?.target
  sending.value = true
  submitError.value = ''
  try {
    const { data } = refreshOnly
      ? await coreApi('post', '/api/v1/market/refreshes', { key })
      : await coreApi('post', '/api/v1/market/operations', { key, body: { id: selected!.id, action: selected!.action } })
    operation.value = data
    marketReceipt.value = { id: data.id, nodeId: data.nodeId }
    confirmation.value = undefined
    void poll()
  } catch (err) {
    if ((err instanceof RequestError && err.code === 'outcome_unknown') && nodeId) {
      marketReceipt.value = { id: err.receiptId ?? key, nodeId }
      confirmation.value = undefined
      void poll()
    } else if (refreshOnly) {
      catalogError.value = errorText(err)
    } else {
      submitError.value = errorText(err)
    }
  } finally {
    sending.value = false
  }
}
</script>

<template>
  <PageHeader title="插件市场" description="浏览已发布的插件。">
    <template #actions>
      <VBtn :loading="fetching || sending" :disabled="busy || readOnly" @click="submit(true)"><RefreshCw />刷新索引</VBtn>
    </template>
  </PageHeader>
  <div class="toolbar">
    <VTextField v-model="query" type="search" label="搜索市场" clearable>
      <template #prepend-inner><Search /></template>
    </VTextField>
    <VChip v-if="catalog" variant="outlined" :title="'操作目标：' + core">{{ core }}</VChip>
  </div>
  <VAlert v-if="stateError" type="warning" variant="tonal" class="mb-4">{{ stateError }}</VAlert>
  <VAlert v-if="catalogError" type="error" variant="tonal" class="mb-4">{{ catalogError }}</VAlert>
  <VAlert
    v-if="operation"
    :type="operation.status === 'failed' ? 'error' : operation.status === 'succeeded' ? 'success' : 'info'"
    variant="tonal"
    class="mb-4"
  >
    {{ operation.status === 'running' || operation.status === 'queued' ? `正在${labels[operation.action]} ${operation.entryId ?? ''}` : operation.message }}
    <VProgressLinear v-if="operation.status === 'running'" indeterminate class="mt-2" />
  </VAlert>

  <VProgressLinear
    v-if="!catalog && fetching"
    indeterminate
    aria-label="正在读取插件市场"
  />
  <p v-else-if="catalog && !cards.length" class="empty">
    {{ query ? '没有匹配的插件。' : '暂无插件索引条目。' }}
  </p>
  <div v-else-if="cards.length" class="catalog-grid">
    <CatalogCard v-for="card in cards" :key="card.entry.id" :title="card.name" :description="card.entry.description">
      <template #icon><Puzzle /></template>
      <template #subtitle>
        <p class="muted small">
          {{ card.owner }} · {{ card.entry.source === 'branch' ? card.entry.branch : '稳定版本' }}
        </p>
      </template>
      <template v-if="card.local" #labels>
        <VChip variant="outlined">{{ statuses[card.local.status] }}</VChip>
        <VChip variant="outlined">{{ card.local.ref }} · {{ card.local.sha.slice(0, 7) }}</VChip>
      </template>
      <template #actions>
        <VBtn
          :href="'https://github.com/' + card.entry.repository"
          target="_blank"
          rel="noopener noreferrer"
          variant="text"
          size="small"
        >仓库</VBtn>
        <template v-if="card.local">
          <VBtn color="error" variant="text" size="small" :disabled="readOnly || busy" @click="choose(card.entry.id, 'remove')">
            卸载
          </VBtn>
          <VBtn color="primary" size="small" :disabled="readOnly || busy" @click="choose(card.entry.id, 'update')">
            更新
          </VBtn>
        </template>
        <VBtn
          v-else
          color="primary"
          size="small"
          :disabled="readOnly || busy"
          @click="choose(card.entry.id, 'install')"
        >安装</VBtn>
      </template>
    </CatalogCard>
  </div>

  <Modal v-if="confirmation" :title="actionLabel + '插件'" @close="!sending && (confirmation = undefined)">
    <p>{{ actionLabel }} {{ confirmation.id }} · {{ core }}</p>
    <p v-if="confirmation.action === 'remove'" class="muted mt-2">卸载后保留插件配置和数据。</p>
    <VAlert v-if="submitError" type="error" variant="tonal" class="mt-3">{{ submitError }}</VAlert>
    <footer>
      <VBtn class="cancel-action" variant="text" :disabled="sending" @click="confirmation = undefined">取消</VBtn>
      <VBtn
        :color="confirmation.action === 'remove' ? 'error' : 'primary'"
        variant="tonal"
        :loading="sending"
        @click="submit()"
      >
        确认{{ actionLabel }}
      </VBtn>
    </footer>
  </Modal>
</template>

