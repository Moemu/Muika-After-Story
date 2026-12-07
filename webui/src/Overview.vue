<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import PageHeader from './PageHeader.vue'
import {
  ArrowDownLeft,
  ArrowUpRight,
  ChartNoAxesColumn,
  ChevronRight,
  MessageCircle,
} from 'lucide-vue-next'
import type { ApiModel } from '../api/client'
type ActivityReport = ApiModel<'UsageReport'>
import { modelCatalog, liveCore, coreApi, duration, tokenCount } from './store'
import { summary, hitRate } from './usage'
import portrait from '../../assets/muika-icon.webp'
defineEmits<{ open: [page: 'models' | 'usage' | 'journal'] }>()
const activity = ref<ActivityReport | null>(null)
const model = computed(() => modelCatalog.value?.models.find((m) => m.id === modelCatalog.value?.references.find(r => r.kind === 'preferred')?.id))
const total = computed(() => (activity.value ? summary(activity.value.rows) : null))
let timer: ReturnType<typeof setInterval>
async function refresh() {
  activity.value = await coreApi('get','/api/v1/usage').then(result => result.data).catch(() => null)
}
onMounted(() => {
  refresh()
  timer = setInterval(refresh, 30000)
})
onUnmounted(() => clearInterval(timer))
</script>
<template>
  <PageHeader title="MAS 状态" description="查看对话模型、上下文窗口和今日用量。" />
  <VCard tag="section" class="companion">
    <img :src="portrait" alt="" />
    <div>
      <h2>Muika-After-Story</h2>
      <div class="identity">
        <VChip :color="liveCore ? 'success' : undefined">{{ liveCore ? '在线' : 'Core 暂不可用' }}</VChip>
        <span v-if="liveCore">已运行 {{ duration(liveCore.started) }}</span>
      </div>
    </div>
  </VCard>
  <div class="reading-pair">
    <VCard tag="section" class="reading">
      <header>
        <h2>对话模型</h2>
        <VBtn
          color="primary"
          variant="text"
          size="small"
          aria-label="查看模型服务"
          @click="$emit('open', 'models')"
        >
          <ChevronRight />
        </VBtn>
      </header>
      <strong>{{ liveCore?.model || model?.model_name || '未配置' }}</strong>
      <p v-if="liveCore || model">
        {{ liveCore?.provider || model?.provider }} · {{ liveCore ? '正在使用' : '本地配置' }}
        <template v-if="liveCore?.multimodal">· 多模态</template>
      </p>
    </VCard>
    <VCard tag="section" class="reading">
      <header>
        <h2>会话上下文</h2>
        <VBtn
          color="primary"
          variant="text"
          size="small"
          aria-label="查看会话"
          @click="$emit('open', 'journal')"
        >
          <MessageCircle />
        </VBtn>
      </header>
      <strong v-if="liveCore">{{ tokenCount(liveCore.window) }} Token</strong>
      <p v-else>等待 Core 连接。</p>
    </VCard>
  </div>
  <VCard tag="section" class="panel usage-summary">
    <header>
      <h2>今日模型用量</h2>
      <VBtn color="primary" variant="text" size="small" @click="$emit('open', 'usage')">
        按模型查看
        <ChevronRight />
      </VBtn>
    </header>
    <div class="usage-metrics">
      <div>
        <span>
          <ArrowUpRight />
          输入 Token
        </span>
        <strong>{{ total ? tokenCount(total.input) : '—' }}</strong>
      </div>
      <div>
        <span>
          <ArrowDownLeft />
          输出 Token
        </span>
        <strong>{{ total ? tokenCount(total.output) : '—' }}</strong>
      </div>
      <div>
        <span>
          <ChartNoAxesColumn />
          缓存命中率
        </span>
        <strong>{{ total ? hitRate(total) : '—' }}</strong>
      </div>
    </div>
    <small v-if="!total">未读取到本机用量记录。</small>
  </VCard>
</template>
