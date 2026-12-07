<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import { Download, UserRound } from 'lucide-vue-next'
import portrait from '../../assets/muika-icon.webp'
import type { ApiModel } from '../api/client'
type LiveStatus = ApiModel<'CoreStatusView'>
type SessionContext = ApiModel<'SessionPage'>
import Modal from './Modal.vue'
import { tokenCount } from './store'
import { markdown } from './markdown'

const props = defineProps<{ session: SessionContext; status: LiveStatus; loadingEarlier: boolean; earlierError: string }>()
defineEmits<{ earlier: [] }>()
const showSummary = ref(false)
const thread = ref<HTMLElement>()
const roles = { user: '玩家', muika: 'Muika' }
const attachmentTypes = { image: '图片', audio: '音频', video: '视频', file: '文件' }
const date = new Intl.DateTimeFormat('zh-CN', { dateStyle: 'medium' })
const time = new Intl.DateTimeFormat('zh-CN', { timeStyle: 'short' })
const start = computed(() => new Date(props.session.startedAt ?? props.status.sessionStart))
const startFormat = new Intl.DateTimeFormat('zh-CN', {
  month: 'numeric',
  day: 'numeric',
  hour: '2-digit',
  minute: '2-digit',
})
const messages = computed(() =>
  props.session.messages.map((item) => ({
    ...item,
    date: date.format(new Date(item.time)),
    clock: time.format(new Date(item.time)),
    html: item.role === 'user' ? '' : markdown.render(item.content),
  })),
)
function attachmentUrl(turn: number, index: number) {
  return (
    `/api/v1/session/attachments/${turn}/${index}?` +
    new URLSearchParams({
      scope: props.session.scope,
    })
  )
}
watch(() => props.session.scope, () => {
  showSummary.value = false
})
watch(
  [() => props.session.scope, () => props.session.messages.length, () => props.session.messages[0]?.id],
  async ([scope, , first], previous) => {
    const element = thread.value
    const previousFirst = previous?.[2]
    if (
      element &&
      previous?.[0] === scope &&
      first !== undefined &&
      previousFirst !== undefined &&
      first < previousFirst
    ) {
      const before = element.scrollHeight
      await nextTick()
      element.scrollTop += element.scrollHeight - before
      return
    }
    if (
      !previous ||
      previous[0] !== scope ||
      (element && element.scrollHeight - element.scrollTop - element.clientHeight < 64)
    ) {
      await nextTick()
      if (element) element.scrollTop = element.scrollHeight
      else if (thread.value) thread.value.scrollTop = thread.value.scrollHeight
    }
  },
  { immediate: true },
)
</script>

<template>
  <VCard tag="section" class="panel chat-panel">
    <div v-if="session.before !== null" class="earlier-messages">
      <VBtn variant="text" size="small" :loading="loadingEarlier" @click="$emit('earlier')"
        >加载较早消息</VBtn
      >
      <VAlert v-if="earlierError" type="error">{{ earlierError }}</VAlert>
    </div>
    <div v-if="messages.length" ref="thread" class="chat-thread" tabindex="0" aria-label="会话消息">
      <ol class="chat-messages">
        <li v-for="(message, index) in messages" :key="message.id" class="chat-record">
          <div v-if="message.date !== messages[index - 1]?.date" class="chat-date">
            <time :datetime="message.time">{{ message.date }}</time>
          </div>
          <article :class="['chat-message', 'chat-' + message.role]">
            <VAvatar v-if="message.role === 'muika'" :image="portrait" size="32" />
            <VAvatar v-else-if="message.role === 'user'" size="32" color="primary" variant="tonal"
              ><UserRound
            /></VAvatar>
            <div class="chat-content">
              <header>
                <strong>{{ roles[message.role] }}</strong><time :datetime="message.time">{{
                  message.clock
                }}</time>
              </header>
              <div class="chat-bubble">
                <p v-if="message.role === 'user' && message.content" class="chat-plain">
                  {{ message.content }}
                </p>
                <div v-else-if="message.content" class="prose" v-html="message.html" />
                <p v-else-if="!message.attachments.length" class="muted">无可见正文</p>
                <div v-if="message.attachments.length" class="chat-files">
                  <VBtn
                    v-for="(file, fileIndex) in message.attachments"
                    :key="fileIndex"
                    :href="attachmentUrl(message.id, fileIndex)"
                    :title="file.mime || undefined"
                    download
                    size="small"
                    ><Download /> {{ attachmentTypes[file.type] }} {{ fileIndex + 1 }}</VBtn
                  >
                </div>
              </div>
            </div>
          </article>
        </li>
      </ol>
    </div>
    <p v-else class="empty">当前会话暂无消息。</p>
    <footer class="session-footer">
      <p>
        <time :datetime="session.startedAt ?? status.sessionStart" :title="start.toLocaleString('zh-CN')">
          {{ startFormat.format(start) }}
        </time>
        · {{ status.turns }} 条 
        · 窗口 {{ tokenCount(status.window) }} Token
      </p>
      <VBtn v-if="session.summary" variant="text" size="small" @click="showSummary = true">摘要</VBtn>
    </footer>
    <Modal v-if="showSummary" title="会话摘要" @close="showSummary = false">
      <div class="prose" v-html="markdown.render(session.summary)" />
    </Modal>
  </VCard>
</template>

<style scoped>
.agent-note > summary {
  cursor: pointer;
}
.session-footer {
  flex-wrap: nowrap;
  justify-content: space-between;
  gap: 6px;
  margin-block-start: 12px;
  padding-block-start: 8px;
  color: var(--muted);
  font-size: 0.8rem;
}
.session-footer p {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.session-footer .v-btn {
  flex: none;
  min-width: auto;
  padding-inline: 8px;
}
.chat-thread {
  max-height: min(67dvh, 850px);
  overflow: auto;
  padding: 4px 5px;
  scrollbar-gutter: stable;
  overflow-anchor: none;
}
.earlier-messages {
  margin-top: 6px;
  text-align: center;
}
.earlier-messages .v-alert {
  margin-block: 8px;
}
.chat-messages {
  list-style: none;
  padding: 0;
  margin: 0 auto;
  max-width: 50rem;
}
.chat-record {
  margin-block: 14px;
}
.chat-date {
  display: flex;
  gap: 12px;
  align-items: center;
  margin-block: 18px 24px;
  color: var(--muted);
  font-size: 0.8rem;
}
.chat-date::before,
.chat-date::after {
  content: '';
  flex: 1;
  border-top: 1px solid var(--line);
}
.chat-message {
  display: flex;
  align-items: flex-start;
  gap: 10px;
}
.chat-user {
  flex-direction: row-reverse;
}
.chat-content {
  min-width: 0;
  max-width: min(84%, 42rem);
}
.chat-content header,
.agent-note summary {
  display: flex;
  align-items: center;
  gap: 10px;
  font-size: 0.82rem;
}
.chat-content header {
  margin-bottom: 4px;
}
.chat-user header {
  justify-content: flex-end;
}
.chat-content time {
  color: var(--muted);
  font-size: 0.75rem;
}
.chat-plain {
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}
.chat-bubble {
  padding: 11px 15px;
  border-radius: 4px 14px 14px;
  background: var(--wash);
  line-height: 1.65;
}
.chat-user .chat-bubble {
  border-radius: 14px 4px 14px 14px;
  background: rgba(var(--v-theme-primary), 0.11);
}
.chat-agent {
  margin-inline-start: 42px;
}
.agent-note {
  padding: 7px 10px;
  border: 1px dashed var(--line);
  border-radius: 8px;
}
.agent-note summary::after {
  content: '+';
  color: var(--muted);
}
.agent-note[open] summary::after {
  content: '−';
}
.agent-note[open] .prose {
  margin-block-start: 8px;
}
.chat-files {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-block-start: 6px;
}
@media (max-width: 600px) {
  .chat-thread {
    max-height: 72dvh;
    padding-inline: 1px;
  }
  .chat-content {
    max-width: calc(100% - 42px);
  }
  .chat-agent .chat-content {
    max-width: 100%;
  }
  .chat-bubble {
    padding: 9px 11px;
  }
}
</style>
