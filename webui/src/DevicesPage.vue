<script setup lang="ts">
import { ref, watchPostEffect } from 'vue'
import PageHeader from './PageHeader.vue'
import { Bot, CircleDot, Network, Server } from 'lucide-vue-next'
import { connections, runtime } from './store'

const statuses = { active: '活动', standby: '待命', syncing: '同步中', stale: '心跳超时' }
const time = (value: number | null) => (value === null ? '未知' : new Date(value).toLocaleString('zh-CN'))
const diagram = ref<HTMLElement>()
const links = ref<{ path: string; status?: string }[]>([])

watchPostEffect((onCleanup) => {
  const root = diagram.value
  const bots = connections.value?.bots.map((bot) => bot.name) ?? []
  const nodes = connections.value?.nodes.map((node) => node.status) ?? []
  const entry = root?.querySelector('.topology-entry')
  if (!root || !entry) return
  const botCards = Array.from(root.querySelectorAll('.topology-bots .topology-node')).slice(0, bots.length)
  const coreCards = Array.from(root.querySelectorAll('.topology-cores .topology-node')).slice(0, nodes.length)
  function draw() {
    if (!root || !entry) return
    const bounds = root.getBoundingClientRect()
    const gateway = entry.getBoundingClientRect()
    const x = gateway.left + gateway.width / 2 - bounds.left
    const yTop = gateway.top - bounds.top
    const yBottom = gateway.bottom - bounds.top
    const mobile = window.matchMedia('(max-width: 600px)').matches
    function path(card: Element, above: boolean) {
      const rect = card.getBoundingClientRect()
      const start = above ? yTop : yBottom
      if (mobile) {
        const endY = rect.top + rect.height / 2 - bounds.top
        const endX = rect.left - bounds.left
        const lane = start + (above ? -12 : 12)
        return 'M' + x + ',' + start + ' V' + lane + ' H' + (endX - 10) + ' V' + endY + ' H' + endX
      }
      const endY = (above ? rect.bottom : rect.top) - bounds.top
      const endX = rect.left + rect.width / 2 - bounds.left
      const lane = (start + endY) / 2
      return 'M' + x + ',' + start + ' V' + lane + ' H' + endX + ' V' + endY
    }
    links.value = [
      ...botCards.map((card) => ({ path: path(card, true) })),
      ...coreCards.map((card, index) => ({ path: path(card, false), status: nodes[index] })),
    ]
  }
  draw()
  const observer = new ResizeObserver(draw)
  for (const element of [root, entry, ...botCards, ...coreCards]) observer.observe(element)
  onCleanup(() => observer.disconnect())
})
</script>

<template>
  <PageHeader title="设备" description="查看 Core、Gateway 和机器人连接。" />
  <VAlert v-if="!connections" type="warning">当前连接入口不可用。</VAlert>
  <VCard v-else tag="section" class="panel">
    <header>
      <h2><Network /> 连接拓扑</h2>
      <VChip v-if="connections.role === 'gateway'" :color="connections.activeNode ? 'success' : 'warning'">
        {{ connections.activeNode ? '活动 Core · ' + connections.activeNode : '等待活动 Core' }}
      </VChip>
    </header>
    <div ref="diagram" class="topology">
      <svg class="topology-links" width="100%" height="100%" aria-hidden="true">
        <path v-for="(link, index) in links" :key="index" :d="link.path" :data-state="link.status" />
      </svg>
      <div v-if="connections.bots.length" class="topology-tier topology-bots" aria-label="机器人">
        <div v-for="bot in connections.bots" :key="bot.name" class="topology-node">
          <div class="node-heading">
            <Bot /><b>{{ bot.name }}</b>
          </div>
        </div>
      </div>
      <p v-else class="muted topology-empty">暂无机器人连接</p>
      <div class="topology-entry">
        <div class="node-heading">
          <component :is="connections.role === 'gateway' ? Network : Server" />
          <b>{{ connections.role === 'gateway' ? 'Gateway' : '单机 Core' }}</b>
        </div>
        <span class="muted small">{{ runtime?.host }}</span>
        <span v-if="connections.epoch !== null" class="muted small">租约代次 {{ connections.epoch }}</span>
      </div>
      <template v-if="connections.role === 'gateway'">
        <div v-if="connections.nodes.length" class="topology-tier topology-cores" aria-label="Core 设备">
          <article
            v-for="node in connections.nodes"
            :key="node.name"
            class="topology-node"
            :data-state="node.status"
          >
            <div class="node-heading">
              <Server />
              <h3>{{ node.name }}</h3>
            </div>
            <VChip
              size="small"
              :color="
                node.status === 'active' ? 'success' : node.status === 'standby' ? undefined : 'warning'
              "
            >
              <CircleDot /> {{ statuses[node.status] }}
            </VChip>
            <dl>
              <div>
                <dt>节点 ID</dt>
                <dd>{{ node.origin }}</dd>
              </div>
              <div>
                <dt>选举优先级</dt>
                <dd>{{ node.priority }}</dd>
              </div>
              <div>
                <dt>最近心跳</dt>
                <dd>{{ time(node.lastSeenAt) }}</dd>
              </div>
            </dl>
          </article>
        </div>
        <p v-else class="muted topology-empty">暂无 Core 连接</p>
      </template>
    </div>
  </VCard>
</template>

<style scoped>
.topology {
  --edge: rgba(var(--v-theme-on-surface), 0.32);
  display: grid;
  gap: 24px;
  justify-items: center;
  padding: 8px 0 4px;
  position: relative;
}
.topology-links {
  position: absolute;
  inset: 0;
  pointer-events: none;
  fill: none;
  stroke: var(--edge);
  stroke-width: 1.5;
}
.topology-links [data-state='active'] {
  stroke: rgb(var(--v-theme-success));
  stroke-width: 2;
}
.topology-links [data-state='stale'] {
  stroke-dasharray: 4 3;
}
.topology-tier {
  width: 100%;
  display: flex;
  justify-content: center;
  flex-wrap: wrap;
  gap: 20px;
}
.topology-node,
.topology-entry {
  min-width: 0;
  position: relative;
  padding: 14px 16px;
  border: 1px solid var(--line);
  border-radius: 12px;
  overflow-wrap: anywhere;
  background: var(--wash);
}
.topology-entry {
  min-width: min(100%, 172px);
  text-align: center;
  background: rgba(var(--v-theme-primary), 0.1);
  border-color: var(--accent);
}
.topology-entry span {
  display: block;
}
.topology-cores .topology-node {
  flex: 0 1 min(100%, 290px);
}
.topology-cores .topology-node[data-state='active'] {
  border-color: rgb(var(--v-theme-success));
}
.topology-cores dl {
  margin-top: 10px;
}
.node-heading {
  display: flex;
  gap: 8px;
  align-items: center;
  margin-bottom: 4px;
}
.node-heading h3 {
  font-size: 1rem;
}
.topology-entry .node-heading {
  justify-content: center;
}
@media (max-width: 600px) {
  .topology-tier {
    flex-direction: column;
    padding-inline-start: 14px;
    gap: 8px;
  }
  .topology-cores .topology-node {
    flex: auto;
  }
}
</style>
