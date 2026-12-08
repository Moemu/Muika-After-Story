<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { coreApi, tokenCount, errorText } from './store'
import { summary, group, tokens, hitRate, trend, type Counts } from './usage'
import PageHeader from './PageHeader.vue'
import type { ApiModel } from '../api/client'
type ActivityReport = ApiModel<'UsageReport'>

const periods = [
  ['today', '今天'],
  ['week', '近 7 天'],
  ['month', '近 30 天'],
  ['all', '全部时间'],
] as const
const period = ref<'today' | 'week' | 'month' | 'all'>('all'),
  model = ref(''),
  mode = ref<'model' | 'day'>('model')
const report = ref<ActivityReport | null>(null),
  error = ref(''),
  reload = ref(0),
  limit = ref(10),
  selected = ref('')
watch(
  [period, reload],
  async (_, __, onCleanup) => {
    let active = true
    onCleanup(() => {
      active = false
    })
    report.value = null
    error.value = ''
    try {
      const data = (await coreApi('get','/api/v1/usage', {query: {period: period.value}})).data
      if (active) report.value = data
    } catch (e) {
      if (active) error.value = errorText(e)
    }
  },
  { immediate: true },
)
watch([period, model, mode], () => {
  limit.value = 10
  selected.value = ''
})
const models = computed(() => {
  const names = new Set(report.value?.rows.map((r) => r.model))
  if (model.value) names.add(model.value)
  return [...names].sort()
})
const rows = computed(() =>
  (report.value?.rows ?? []).filter((r) => !model.value || r.model === model.value),
)
const total = computed(() => summary(rows.value))
const dates = computed(() => group(rows.value, 'day'))
const series = computed(() =>
  report.value && rows.value.length
    ? trend(dates.value, report.value.since, report.value.until)
    : { monthly: false, bins: [] },
)
const peak = computed(() => series.value.bins.reduce((max, r) => Math.max(max, tokens(r)), 1))
const inspection = computed(() => series.value.bins.find((r) => r.label === selected.value))
const breakdown = computed(() => {
  const groups = mode.value === 'day' ? dates.value : group(rows.value, 'model')
  return [...groups].sort(([a, x], [b, y]) =>
    mode.value === 'day' ? b.localeCompare(a) : tokens(y) - tokens(x) || a.localeCompare(b),
  )
})
const format = (n: number) => n.toLocaleString('zh-CN')
const otherInput = (counts: Counts) => counts.input - counts.cached
const cachedText = (counts: Counts) => (format(counts.cached))
const share = (n: number) => (tokens(total.value) ? (100 * n) / tokens(total.value) : 0)
</script>
<template>
  <PageHeader title="模型用量" description="按时段和模型查看输入、输出及缓存命中量。" />
  <div class="usage-filters">
    <VTabs v-model="period" aria-label="统计时段">
      <VTab v-for="[id, label] in periods" :key="id" :value="id">{{ label }}</VTab>
    </VTabs>
    <VSelect
      v-model="model"
      label="筛选模型"
      :items="[{ title: '全部模型', value: '' }, ...models.map((m) => ({ title: m, value: m }))]"
      class="usage-model"
    />
  </div>
  <VAlert v-if="error" type="error">
    {{ error }}
    <VBtn @click="reload++">重试</VBtn>
  </VAlert>
  <p v-else-if="!report" role="status">正在读取用量…</p>
  <template v-else>
    <div class="usage-cards">
      <VCard
        tag="article"
        v-for="[label, value] in [
          ['总 Token', tokens(total)],
          ['输入 Token', total.input],
          ['输出 Token', total.output],
        ] as const"
        :key="label"
      >
        <span>{{ label }}</span>
        <strong :title="format(value)">{{ tokenCount(value) }}</strong>
      </VCard>
      <VCard tag="article">
        <span>缓存命中率</span>
        <strong>{{ hitRate(total) }}</strong>
        <small>
          {{ '命中 ' + format(total.cached) + ' 个输入 Token' }}
        </small>
      </VCard>
    </div>
    <p v-if="!rows.length" class="panel">这个时段还没有模型用量。</p>
    <template v-else>
      <VCard tag="section" class="panel usage-chart">
        <header>
          <h2>{{ series.monthly ? '每月' : '每日' }}用量趋势</h2>
          <div class="usage-legend">
            <span class="seg-cached">缓存命中</span>
            <span class="seg-input">输入</span>
            <span class="seg-output">输出</span>
          </div>
        </header>
        <div class="usage-plot">
          <div class="usage-scale">
            <small>{{ tokenCount(peak) }}</small>
            <small>0</small>
          </div>
          <div class="usage-bars" role="group" aria-label="选择日期查看用量">
            <button
              v-for="b in series.bins"
              :key="b.label"
              type="button"
              :aria-pressed="selected === b.label"
              :aria-label="b.label + '，缓存命中 ' + cachedText(b) + '，输入 ' + format(otherInput(b)) + '，输出 ' + format(b.output)"
              @focus="selected = b.label"
              @click="selected = b.label"
              @mouseenter="selected = b.label"
            >
              <i v-if="b.output" class="seg-output" :style="{ height: (100 * b.output) / peak + '%' }" />
              <i v-if="otherInput(b)" class="seg-input" :style="{ height: (100 * otherInput(b)) / peak + '%' }" />
              <i v-if="b.cached" class="seg-cached" :style="{ height: (100 * b.cached) / peak + '%' }" />
            </button>
          </div>
        </div>
        <div class="usage-axis">
          <span>{{ series.bins[0]?.label }}</span>
          <span v-if="series.bins.length > 1">{{ series.bins.at(-1)?.label }}</span>
        </div>
        <div class="usage-inspect">
          <template v-if="inspection">
            <b>{{ inspection.label }}</b>
            · 缓存命中 {{ cachedText(inspection) }}
            · 输入 {{ format(otherInput(inspection)) }}
            · 输出 {{ format(inspection.output) }}
          </template>
          <template v-else>选择图中日期查看用量</template>
        </div>
      </VCard>
      <VCard tag="section" class="panel usage-breakdown">
        <header>
          <h2>用量分布</h2>
          <VTabs v-model="mode" aria-label="用量分组">
            <VTab value="model">按模型</VTab>
            <VTab value="day">按日期</VTab>
          </VTabs>
        </header>
        <VTable class="tablewrap">
          <thead>
            <tr>
              <th>{{ mode === 'model' ? '模型' : '日期' }}</th>
              <th>总 Token · 占比</th>
              <th>输入</th>
              <th>输出</th>
              <th>缓存命中率</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="[label, c] in breakdown.slice(0, limit)" :key="label">
              <td>{{ label }}</td>
              <td>
                <b>{{ format(tokens(c)) }}</b>
                · {{ share(tokens(c)).toFixed(1) }}%
                <VProgressLinear
                  :model-value="share(tokens(c))"
                  :height="4"
                  aria-label="用量占比"
                  class="mt-1"
                />
              </td>
              <td>{{ format(c.input) }}</td>
              <td>{{ format(c.output) }}</td>
              <td>{{ hitRate(c) }}</td>
            </tr>
          </tbody>
        </VTable>
        <VBtn
          v-if="limit < breakdown.length"
          color="primary"
          variant="text"
          size="small"
          @click="limit += 10"
        >
          显示更多
        </VBtn>
      </VCard>
      <p class="page-note">趋势图的输入量已扣除已知的缓存命中量。</p>
    </template>
  </template>
</template>
<style scoped>
.usage-filters,
.usage-legend,
.usage-legend span {
  display: flex;
  align-items: center;
  gap: 12px;
}
.usage-filters {
  justify-content: space-between;
  flex-wrap: wrap;
  margin-bottom: 18px;
}
.usage-model {
  flex: 0 1 220px;
}
.usage-cards {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 12px;
  margin-bottom: 16px;
}
.usage-cards article {
  background: var(--wash);
  border-radius: 10px;
  padding: 16px;
  color: var(--muted);
}
.usage-cards article:first-child {
  background: var(--soft);
  color: var(--accent);
}
.usage-cards strong {
  display: block;
  font-weight: 550;
  color: var(--fg);
  font-size: clamp(1.55rem, 3vw, 2.25rem);
  font-variant-numeric: tabular-nums;
}
.usage-cards small,
.usage-axis,
.usage-scale,
.usage-inspect,
.usage-legend {
  font-size: 0.82rem;
  color: var(--muted);
}
.usage-legend {
  flex-wrap: wrap;
}
.seg-cached {
  --segment: rgb(var(--v-theme-success));
}
.seg-input {
  --segment: var(--accent);
}
.seg-output {
  --segment: rgb(var(--v-theme-secondary));
}
.usage-legend span {
  gap: 5px;
}
.usage-legend span:before {
  content: '';
  width: 10px;
  height: 10px;
  border-radius: 2px;
  background: var(--segment);
}
.usage-plot {
  display: flex;
  gap: 9px;
  height: 170px;
  margin-top: 20px;
}
.usage-scale {
  min-width: 42px;
  display: flex;
  flex-direction: column;
  justify-content: space-between;
  text-align: right;
}
.usage-bars {
  flex: 1;
  display: flex;
  align-items: stretch;
  border-block: 1px solid var(--line);
  min-width: 0;
  background: linear-gradient(
    transparent calc(50% - 0.5px),
    var(--line) 50%,
    transparent calc(50% + 0.5px)
  );
}
.usage-bars button {
  flex: 1;
  min-width: 0;
  border: 0;
  border-radius: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: flex-end;
  gap: 0;
  background: transparent;
}
.usage-bars button[aria-pressed='true'] {
  background: var(--wash);
}
.usage-bars i {
  width: 74%;
  max-width: 60px;
  background: var(--segment);
}
.usage-axis {
  display: flex;
  justify-content: space-between;
  margin: 5px 0 9px 51px;
}
.usage-inspect {
  min-height: 1.5em;
}
.usage-breakdown .v-progress-linear {
  width: 100%;
  max-width: 100px;
}
.usage-breakdown td {
  font-variant-numeric: tabular-nums;
}
@media (max-width: 700px) {
  .usage-cards {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
  .usage-cards article {
    padding: 12px;
  }
  .usage-filters .v-tab {
    min-width: auto;
    padding-inline: 7px;
  }
  .usage-breakdown header {
    flex-wrap: wrap;
  }
  .usage-plot {
    height: 135px;
  }
  .usage-scale {
    min-width: 30px;
  }
  .usage-axis {
    margin-left: 39px;
  }
}
</style>
