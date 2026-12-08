<script setup lang="ts">
import { Bot } from 'lucide-vue-next'
import PageHeader from './PageHeader.vue'
import { connections } from './store'
import CatalogCard from './CatalogCard.vue'
const time = (value: string) => new Date(value).toLocaleString('zh-CN')
const nonebotGuide = 'https://mas.snowy.moe/guide/bot-deployment'
</script>

<template>
  <PageHeader title="机器人">
    查看已连接的机器人。接入说明见<a :href="nonebotGuide" target="_blank" rel="noopener noreferrer">部署指南</a>。
    <template #actions>
      <VChip v-if="connections" color="success">{{ connections.bots.length }} 个在线</VChip>
    </template>
  </PageHeader>
  <div v-if="connections?.bots.length" class="catalog-grid">
    <CatalogCard
      v-for="bot in connections.bots"
      :key="bot.name"
      :title="bot.name"
    >
      <template #icon><Bot /></template>
      <template #labels>
        <VChip>{{ bot.bootstrapped ? '已启动会话' : '等待会话启动' }}</VChip>
      </template>
      <dl>
        <div>
          <dt>连接时间</dt>
          <dd>
            <time :datetime="bot.connectedAt">{{ time(bot.connectedAt) }}</time>
          </dd>
        </div>
        <div>
          <dt>最近活动</dt>
          <dd>
            <time :datetime="bot.lastActiveAt">{{ time(bot.lastActiveAt) }}</time>
          </dd>
        </div>
      </dl>
    </CatalogCard>
  </div>
  <p v-else class="empty">{{ connections ? '暂无机器人连接。' : '当前入口暂不可用。' }}</p>
</template>
