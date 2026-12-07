<script setup lang="ts">
import { ref, shallowRef, watch } from 'vue'
import PageHeader from './PageHeader.vue'
import { BookOpen, RefreshCw } from 'lucide-vue-next'
import ChatTranscript from './ChatTranscript.vue'
import { markdown } from './markdown'
import type { ApiModel } from '../api/client'
type Diary = ApiModel<'DiaryView'>
type DiaryEntry = ApiModel<'DiaryEntry'>
type SessionContext = ApiModel<'SessionPage'>
import { connections, errorText, liveCore, coreApi } from './store'

const tab = ref<'session' | 'diary'>('session')
const session = shallowRef<SessionContext | null>(null)
const sessionError = ref('')
const olderError = ref('')
const olderBusy = ref(false)
const refreshSession = ref(0)
const diaryEntries = shallowRef<DiaryEntry[] | null>(null)
const diaryId = ref<number | null>(null)
const diary = shallowRef<Diary | null>(null)
const entriesError = ref('')
const diaryError = ref('')
const refreshDiaries = ref(0)
const refreshDiary = ref(0)

function localTime(time: string) {
  return new Date(time).toLocaleString('zh-CN', { dateStyle: 'medium', timeStyle: 'short' })
}

function reloadDiaries() {
  refreshDiaries.value++
  refreshDiary.value++
}

async function loadEarlier() {
  const selected = session.value
  if (!selected || selected.before === null || olderBusy.value) return
  olderBusy.value = true
  olderError.value = ''
  try {
    const query = { before: selected.before, scope: selected.scope }
    const earlier = (await coreApi('get','/api/v1/session', { query })).data
    const latest = session.value
    if (latest?.scope === earlier.scope && latest.before === selected.before) {
      session.value = {
        ...latest,
        before: earlier.before,
        messages: [...earlier.messages, ...latest.messages],
      }
    }
  } catch (error) {
    if (session.value?.scope === selected.scope) olderError.value = errorText(error)
  } finally {
    olderBusy.value = false
  }
}

watch(
  [() => (tab.value === 'session' ? liveCore.value : null), refreshSession, () => connections.value?.epoch],
  async ([status, , epoch], previous, onCleanup) => {
    let current = true
    onCleanup(() => (current = false))
    sessionError.value = ''
    if (epoch !== previous?.[2]) {
      session.value = null
      olderError.value = ''
    }
    if (!status) {
      if (tab.value === 'session') session.value = null
      return
    }
    try {
      const data = (await coreApi('get','/api/v1/session')).data
      if (!current) return
      const cached = session.value
      const first = data.messages[0]?.id
      if (
        cached?.scope === data.scope &&
        first !== undefined &&
        cached.messages.some((item) => item.id >= first)
      ) {
        const earlier = cached.messages.filter((item) => item.id < first)
        session.value = earlier.length
          ? {
              ...data,
              before: cached.before,
              messages: [...earlier, ...data.messages],
            }
          : data
      } else {
        session.value = data
        olderError.value = ''
      }
    } catch (error) {
      if (current) {
        session.value = null
        sessionError.value = errorText(error)
      }
    }
  },
  { immediate: true },
)

watch(
  () => connections.value?.activeNode,
  () => {
    diaryEntries.value = null
    diaryId.value = null
    diary.value = null
    refreshDiaries.value++
  },
)

watch([tab, refreshDiaries], async ([active], _, onCleanup) => {
  if (active !== 'diary') return
  let current = true
  onCleanup(() => (current = false))
  entriesError.value = ''
  try {
    const data = (await coreApi('get','/api/v1/diaries')).data.items
    if (!current) return
    diaryEntries.value = data
    if (!data.some((entry) => entry.id === diaryId.value)) diaryId.value = data[0]?.id ?? null
  } catch (error) {
    if (current) entriesError.value = errorText(error)
  }
})

watch([tab, diaryId, refreshDiary], async ([active, id], _, onCleanup) => {
  diary.value = null
  diaryError.value = ''
  if (active !== 'diary' || id === null) return
  let current = true
  onCleanup(() => (current = false))
  try {
    const data = (await coreApi('get','/api/v1/diaries/{id}', {path: {id}})).data
    if (current) diary.value = data
  } catch (error) {
    if (current) diaryError.value = errorText(error)
  }
})
</script>
<template>
  <PageHeader title="会话与日记" description="查看当前会话的可见消息，或按篇阅读日记。" />
  <VTabs v-model="tab" class="tabs" aria-label="活动类型">
    <VTab value="session">当前会话</VTab>
    <VTab value="diary">日记</VTab>
  </VTabs>
  <template v-if="tab === 'session'">
    <VAlert v-if="sessionError" type="error">
      {{ sessionError }}
      <VBtn variant="text" @click="refreshSession++">重试</VBtn>
    </VAlert>
    <p v-else-if="!liveCore" class="muted">当前没有可读取会话的 Core。</p>
    <VProgressLinear v-else-if="!session" indeterminate aria-label="正在读取会话" />
    <ChatTranscript
      v-if="session && liveCore"
      :session="session"
      :status="liveCore"
      :loading-earlier="olderBusy"
      :earlier-error="olderError"
      @earlier="loadEarlier"
    />
  </template>
  <VCard v-else tag="section" class="panel">
    <header>
      <h2>
        <BookOpen />
        日记
      </h2>
      <VBtn size="small" variant="text" @click="reloadDiaries">
        <RefreshCw />
        刷新日记
      </VBtn>
    </header>
    <VAlert v-if="entriesError" type="error">{{ entriesError }}</VAlert>
    <VProgressLinear v-else-if="diaryEntries === null" indeterminate aria-label="正在读取日记列表" />
    <p v-else-if="!diaryEntries.length" class="muted">暂无日记。</p>
    <template v-else>
      <VSelect
        v-model="diaryId"
        label="选择日记"
        class="diary-picker"
        :items="
          diaryEntries.map((entry) => ({
            title: entry.day + ' · 写于 ' + localTime(entry.createdAt),
            value: entry.id,
          }))
        "
      />
      <VAlert v-if="diaryError" type="error" class="mt-4">{{ diaryError }}</VAlert>
      <VProgressLinear v-else-if="!diary" indeterminate class="mt-4" aria-label="正在读取日记正文" />
      <article v-else class="diary-body">
        <h3>{{ diary.day }}</h3>
        <div v-if="diary.content" class="prose" v-html="markdown.render(diary.content)" />
        <p v-else class="muted">这篇日记没有正文。</p>
      </article>
    </template>
  </VCard>
</template>
<style scoped>
.diary-picker {
  max-width: 28rem;
}
.diary-body {
  margin-block-start: 18px;
  padding-block-start: 18px;
  border-top: 1px solid var(--line);
}
.diary-body h3 {
  margin-block-end: 8px;
}
</style>
