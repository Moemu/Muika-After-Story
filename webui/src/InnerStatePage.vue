<script setup lang="ts">
import { computed, ref, shallowRef, watch } from 'vue'
import PageHeader from './PageHeader.vue'
import { Activity, Compass, Heart, ListTodo, RefreshCw } from 'lucide-vue-next'
import type { ApiModel } from '../api/client'
type InnerState = ApiModel<'InnerStateView'>
import { connections, errorText, liveCore, coreApi } from './store'

const snapshot = shallowRef<InnerState>()
const error = ref('')
const refresh = ref(0)
const filter = ref<InnerState['intentions'][number]['status'] | 'all'>('all')
const statuses = {
  open: '未开始',
  acting: '进行中',
  awaiting_feedback: '等待反馈',
  resolved: '已解决',
  abandoned: '已放下',
}
const moods = { calm: '平静', bored: '无聊', lonely: '孤独' }
const metrics = [
  { key: 'attention', label: '专注度', color: 'primary' },
  { key: 'loneliness', label: '陪伴需求', color: 'info' },
  { key: 'curiosity', label: '探索欲', color: 'success' },
  { key: 'boredom', label: '无聊程度', color: 'warning' },
] as const
const formatTime = (value: string | null) => (value ? new Date(value).toLocaleString('zh-CN') : '暂无记录')
const percentage = (value: number) =>
  new Intl.NumberFormat('zh-CN', {
    style: 'percent',
    maximumFractionDigits: 2,
  }).format(value)
const intentions = computed(() => {
  const items = snapshot.value?.intentions ?? []
  return filter.value === 'all' ? items : items.filter((item) => item.status === filter.value)
})

watch(
  [liveCore, () => connections.value?.epoch, refresh],
  async ([core, node], previous, onCleanup) => {
    let current = true
    onCleanup(() => (current = false))
    if (!core || node !== previous?.[1]) snapshot.value = undefined
    error.value = ''
    if (!core) return
    try {
      const data = (await coreApi('get','/api/v1/inner-state')).data
      if (current) snapshot.value = data
    } catch (err) {
      if (current) {
        snapshot.value = undefined
        error.value = errorText(err)
      }
    }
  },
  { immediate: true },
)
</script>

<template>
  <PageHeader title="内心状态" description="查看持续情绪、当前话题和意图。">
    <template #actions>
      <VBtn v-if="liveCore" @click="refresh++">
        <RefreshCw />
        刷新
      </VBtn>
    </template>
  </PageHeader>
  <p v-if="!liveCore" class="muted">当前没有可读取状态的 Core。</p>
  <VAlert v-else-if="error" type="error">{{ error }}</VAlert>
  <VProgressLinear v-else-if="!snapshot" indeterminate aria-label="正在读取内心状态" />
  <template v-else>
    <VCard tag="section" class="panel">
      <header>
        <h2><Activity /> 即时状态</h2>
        <VChip color="primary">{{ moods[snapshot.rhythm.mood] }}</VChip>
      </header>
      <div class="metric-grid">
        <div v-for="metric in metrics" :key="metric.key" class="metric">
          <span>{{ metric.label }}</span>
          <strong>{{ percentage(snapshot.rhythm[metric.key]) }}</strong>
          <VProgressLinear
            :model-value="snapshot.rhythm[metric.key] * 100"
            :color="metric.color"
            :aria-label="metric.label"
          />
        </div>
      </div>
      <dl class="mt-3">
        <div>
          <dt>最近交流</dt>
          <dd>{{ formatTime(snapshot.rhythm.lastInteraction) }}</dd>
        </div>
        <div>
          <dt>最近主动发言</dt>
          <dd>{{ formatTime(snapshot.rhythm.lastProactiveAt) }}</dd>
        </div>
        <div>
          <dt>最近主动思考</dt>
          <dd>{{ formatTime(snapshot.lastConsideredAt) }}</dd>
        </div>
      </dl>
    </VCard>
    <div class="state-grid">
      <VCard tag="section" class="panel">
        <header>
          <h2>
            <Heart />
            持续情绪
          </h2>
          <time v-if="snapshot.moodUpdatedAt" class="muted small" :datetime="snapshot.moodUpdatedAt">
            {{ formatTime(snapshot.moodUpdatedAt) }}
          </time>
        </header>
        <p class="state-text">{{ snapshot.mood || '暂无情绪记录。' }}</p>
        <p v-if="snapshot.reason" class="state-text muted mt-2">变化原因 · {{ snapshot.reason }}</p>
        <div class="mt-4">
          <span>未解决张力 {{ percentage(snapshot.dissonance) }}</span>
          <VProgressLinear :model-value="snapshot.dissonance * 100" aria-label="未解决张力" class="mt-2" />
        </div>
      </VCard>
      <VCard tag="section" class="panel">
        <header>
          <h2><Compass /> 当前话题</h2>
        </header>
        <template v-if="snapshot.topic">
          <p class="state-text">{{ snapshot.topic.seed || '无可见话题内容。' }}</p>
          <dl class="mt-2">
            <div>
              <dt>话题 ID</dt>
              <dd>{{ snapshot.topic.id }}</dd>
            </div>
            <div>
              <dt>类型</dt>
              <dd>{{ snapshot.topic.type }}</dd>
            </div>
            <div>
              <dt>开始时间</dt>
              <dd>{{ formatTime(snapshot.topic.startedAt) }}</dd>
            </div>
            <div>
              <dt>玩家参与</dt>
              <dd>{{ snapshot.topic.userEngaged ? '已参与' : '尚未参与' }}</dd>
            </div>
          </dl>
        </template>
        <p v-else class="muted">当前没有活跃话题。</p>
      </VCard>
    </div>
    <VCard tag="section" class="panel">
      <header>
        <h2>
          <ListTodo />
          意图
        </h2>
        <span class="muted small">{{ intentions.length }} / {{ snapshot.intentions.length }} 条</span>
      </header>
      <VSelect
        v-if="snapshot.intentions.length"
        v-model="filter"
        class="intent-filter"
        label="意图状态"
        :items="[
          { title: '全部', value: 'all' },
          ...Object.entries(statuses).map(([value, title]) => ({ title, value })),
        ]"
      />
      <ol v-if="intentions.length" class="intent-list" aria-label="按更新时间排序的意图">
        <li v-for="item in intentions" :key="item.id">
          <div class="intention">
            <p class="state-text">{{ item.description }}</p>
            <VChip :color="item.status === 'acting' ? 'primary' : undefined">
              {{ statuses[item.status] }}
            </VChip>
          </div>
          <dl class="intent-meta">
            <div>
              <dt>意图 ID</dt>
              <dd>{{ item.id }}</dd>
            </div>
            <div>
              <dt>更新时间</dt>
              <dd>
                <time :datetime="item.updatedAt">{{ formatTime(item.updatedAt) }}</time>
              </dd>
            </div>
            <div>
              <dt>关联任务</dt>
              <dd>{{ item.taskId || '无' }}</dd>
            </div>
            <div>
              <dt>来源引用</dt>
              <dd>{{ item.sourceRefs.join('、') || '无' }}</dd>
            </div>
          </dl>
        </li>
      </ol>
      <p v-else class="muted">
        {{ snapshot.intentions.length ? '没有符合此状态的意图。' : '暂无意图记录。' }}
      </p>
    </VCard>
  </template>
</template>

<style scoped>
.state-text {
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}
.intention {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
}
.metric-grid,
.state-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 15rem), 1fr));
  gap: 14px;
}
.state-grid {
  margin-block: 16px;
}
.state-grid > .panel {
  margin: 0;
}
.metric {
  display: grid;
  gap: 7px;
  padding: 13px 14px;
  border: 1px solid var(--line);
  border-radius: 10px;
}
.metric strong {
  font-size: clamp(1.1rem, 2vw, 1.65rem);
}
.intent-filter {
  max-width: 18rem;
  margin-block-end: 14px;
}
.intent-list {
  display: grid;
  gap: 10px;
  padding: 0;
  list-style: none;
}
.intent-list li {
  display: grid;
  gap: 10px;
  border: 1px solid var(--line);
  border-radius: 10px;
  padding: 14px;
}
.intent-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 18px;
}
.intent-meta > div {
  border: 0;
  gap: 6px;
  padding-block: 5px;
}
.intent-meta :is(dt, dd) {
  font-size: 0.8rem;
}
</style>
