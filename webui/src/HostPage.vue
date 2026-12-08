<script setup lang="ts">
import { computed } from 'vue'
import { Cpu, HardDrive, MemoryStick } from 'lucide-vue-next'
import { runtime, gib } from './store'
import PageHeader from './PageHeader.vue'
const resources = computed(() => {
  const current = runtime.value!
  const latest = current.samples.at(-1)
  return [
    {
      icon: Cpu,
      label: 'CPU 使用率',
      value: latest ? latest.cpu.toFixed(1) + '%' : '—',
      note: `${current.cores} 个逻辑处理器`,
    },
    {
      icon: MemoryStick,
      label: '内存',
      value: gib(current.usedMem) + ' GiB',
      note: `共 ${gib(current.totalMem)} GiB · 已用 ${((100 * current.usedMem) / current.totalMem).toFixed(1)}%`,
    },
    ...(current.disk
      ? [
          {
            icon: HardDrive,
            label: '磁盘',
            value: gib(current.disk.used) + ' GiB',
            note: `共 ${gib(current.disk.total)} GiB · 已用 ${((100 * current.disk.used) / current.disk.total).toFixed(1)}%`,
          },
        ]
      : []),
  ]
})
</script>
<template>
  <PageHeader title="本机资源" description="查看处理器、内存和磁盘占用。" />
  <div class="catalog-grid">
    <VCard v-for="item in resources" :key="item.label" tag="section" class="panel resource-metric">
      <header><h2><component :is="item.icon" />{{ item.label }}</h2></header>
      <strong>{{ item.value }}</strong>
      <p class="muted small">{{ item.note }}</p>
    </VCard>
  </div>
  <VCard tag="section" class="panel mt-5">
    <header>
      <h2>主机</h2>
    </header>
    <dl>
      <div>
        <dt>主机名</dt>
        <dd>{{ runtime!.host }}</dd>
      </div>
      <div>
        <dt>平台</dt>
        <dd>{{ runtime!.platform }}</dd>
      </div>
      <div>
        <dt>处理器</dt>
        <dd>{{ runtime!.cpuName }}</dd>
      </div>
    </dl>
  </VCard>
</template>

<style scoped>
.resource-metric.panel {
  margin-block: 0;
}
.resource-metric strong {
  display: block;
  margin-block-end: 4px;
  font-size: 1.4rem;
  font-variant-numeric: tabular-nums;
}
</style>
