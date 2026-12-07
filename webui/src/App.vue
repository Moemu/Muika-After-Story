<script setup lang="ts">
import { computed, defineAsyncComponent, onMounted, onUnmounted, ref } from 'vue'
import { useDisplay } from 'vuetify'
import portrait from '../../assets/muika-icon.webp'
import {
  Activity,
  Bot,
  Boxes,
  BookOpen,
  Github,
  ChartColumn,
  Cpu,
  Store,
  Layers3,
  ListChecks,
  Menu,
  PanelLeft,
  Puzzle,
  ScrollText,
  Settings2,
  Heart,
  LogOut,
  Network,
  Sun,
  Moon,
  X,
} from 'lucide-vue-next'
import {
  auth,
  setAuth,
  connections,
  runtime,
  fault,
  errorText,
  notice,
  request,
  coreApi,
  reloadModels,
  loadCapabilities,
  clearCore,
  dirty,
  liveCore,
  tell,
} from './store'
import type { AuthStatus } from '../shared'
import { requestApi, RequestError as ApiRequestError } from '../api/client.ts'
import Login from './Login.vue'
import Overview from './Overview.vue'
const ConfigEditor = defineAsyncComponent(() => import('./ConfigEditor.vue'))
const SettingsPage = defineAsyncComponent(() => import('./SettingsPage.vue'))
const BotsPage = defineAsyncComponent(() => import('./BotsPage.vue'))
const InnerStatePage = defineAsyncComponent(() => import('./InnerStatePage.vue'))
const Operations = defineAsyncComponent(() => import('./Operations.vue'))
const UsagePage = defineAsyncComponent(() => import('./UsagePage.vue'))
const ActivityPage = defineAsyncComponent(() => import('./ActivityPage.vue'))
const DevicesPage = defineAsyncComponent(() => import('./DevicesPage.vue'))
const PersonaPage = defineAsyncComponent(() => import('./PersonaPage.vue'))
const HostPage = defineAsyncComponent(() => import('./HostPage.vue'))
const Extensions = defineAsyncComponent(() => import('./Extensions.vue'))
const PluginMarket = defineAsyncComponent(() => import('./PluginMarket.vue'))
const pages = [
  { id: 'overview', name: 'MAS 状态', icon: Activity },
  { id: 'host', name: '本机资源', icon: Cpu },
  { id: 'inner', name: '内心状态', icon: Heart },
  { id: 'journal', name: '会话与日记', icon: BookOpen },
  { id: 'personas', name: '人格模板', icon: Layers3 },
  { id: 'usage', name: '模型用量', icon: ChartColumn },
  { id: 'bots', name: '机器人', icon: Bot },
  { id: 'models', name: '模型服务', icon: Boxes },
  { id: 'extensions', name: '扩展', icon: Puzzle },
  { id: 'market', name: '插件市场', icon: Store },
  { id: 'tasks', name: '任务与审查', icon: ListChecks },
  { id: 'logs', name: '面板日志', icon: ScrollText },
  { id: 'nodes', name: '设备', icon: Network },
  { id: 'settings', name: '设置', icon: Settings2 },
] as const
type Page = (typeof pages)[number]['id']
const page = ref<Page>('overview'),
  rail = ref(localStorage.getItem('muika-rail') === 'true'),
  drawer = ref(false)
const dark = ref(localStorage.getItem('muika-dark') === 'true')
const { mobile } = useDisplay()
const compact = computed(() => rail.value && !mobile.value)
function navigate(id: Page) {
  if (id === page.value) {
    drawer.value = false
    return
  }
  dirty.value = false
  drawer.value = false
  page.value = id
  history.pushState(null, '', '#' + id)
}
function restore() {
  const found = pages.find((p) => p.id === location.hash.slice(1))?.id ?? 'overview'
  dirty.value = false
  page.value = found
  drawer.value = false
}
function leave(e: BeforeUnloadEvent) {
  if (dirty.value) {
    e.preventDefault()
    e.returnValue = ''
  }
}
function theme() {
  dark.value = !dark.value
  localStorage.setItem('muika-dark', String(dark.value))
}
function fold() {
  if (mobile.value) {
    drawer.value = false
    return
  }
  rail.value = !rail.value
  localStorage.setItem('muika-rail', String(rail.value))
}
const resourceError = ref('')
const topologyError = ref('')
const coreView = ref(0)
const corePages: Page[] = ['overview', 'inner', 'journal', 'personas', 'usage', 'models', 'extensions', 'market', 'tasks', 'settings']
const pageKey = computed(() => corePages.includes(page.value) ? page.value + coreView.value : page.value)
const pageDependency = computed(() => {
  if (page.value === 'host' || page.value === 'logs') return { ready: !!runtime.value, error: resourceError.value }
  if (page.value === 'bots' || page.value === 'nodes') return { ready: !!connections.value, error: topologyError.value }
  return { ready: true, error: '' }
})
let nextCorePoll = 0
let timer: ReturnType<typeof setTimeout>,
  gone = false
async function logout() {
  const session = auth.value
  try {
    setAuth(await request<AuthStatus>('auth/logout', {}))
  } catch (error) {
    if (session === auth.value) tell(errorText(error))
  }
}

async function load() {
  try {
    if (!auth.value) setAuth(await request<AuthStatus>('auth/session'))
    const session = auth.value
    if (session?.status !== 'authenticated') {
      fault.value = ''
      return
    }
    const [resources, topology] = await Promise.allSettled([
      requestApi('get', '/api/v1/runtime').then(result => result.data),
      requestApi('get', '/api/v1/connections').then(result => result.data),
    ])
    if (auth.value !== session || gone) return
    if ([resources, topology].some(result => result.status === 'rejected' &&
      result.reason instanceof ApiRequestError && result.reason.status === 401)) {
      setAuth({ status: 'signed-out' })
      return
    }
    runtime.value = resources.status === 'fulfilled' ? resources.value : undefined
    resourceError.value = resources.status === 'rejected' ? errorText(resources.reason) : ''
    topologyError.value = topology.status === 'rejected' ? errorText(topology.reason) : ''
    const next = topology.status === 'fulfilled' ? topology.value : undefined
    const changed = connections.value?.coreInstance !== next?.coreInstance
    connections.value = next
    if (changed) {
      clearCore()
      coreView.value++
      nextCorePoll = 0
    }
    fault.value = resources.status === 'rejected' && topology.status === 'rejected' ? topologyError.value : ''
    if (Date.now() < nextCorePoll) return
    const [status] = await Promise.allSettled([coreApi('get', '/api/v1/core-status').then(result => result.data)])
    if (auth.value !== session || gone) return
    if (status.status === 'rejected' && status.reason instanceof ApiRequestError && status.reason.status === 409 && next?.coreInstance) {
      clearCore()
      coreView.value++
      connections.value = { ...next, coreInstance: null }
      return
    }
    liveCore.value = status.status === 'fulfilled' ? status.value : null
    await Promise.allSettled([loadCapabilities(), reloadModels()])
    nextCorePoll = Date.now() + (liveCore.value ? 10000 : 2000)
  } catch (error) {
    liveCore.value = null
    fault.value = auth.value && auth.value.status !== 'authenticated' ? '' : errorText(error)
  } finally {
    if (!gone) timer = setTimeout(load, 2000)
  }
}
onMounted(() => {
  restore()
  load()
  window.addEventListener('popstate', restore)
  window.addEventListener('beforeunload', leave)
})
onUnmounted(() => {
  gone = true
  clearTimeout(timer)
  window.removeEventListener('popstate', restore)
  window.removeEventListener('beforeunload', leave)
})
</script>
<template>
  <VApp :theme="dark ? 'muikaDark' : 'muikaLight'" class="dashboard" @keydown.esc="drawer = false">
    <Login v-if="auth?.status !== 'authenticated'" />
    <template v-else>
      <VNavigationDrawer
        :model-value="mobile ? drawer : true"
        :permanent="!mobile"
        :temporary="mobile"
        :capture-focus="mobile"
        :rail="compact"
        :mobile-breakpoint="0"
        :width="218"
        :rail-width="60"
        color="background"
        floating
        class="sidebar"
        aria-label="主导航"
        @update:model-value="mobile && (drawer = $event)"
      >
        <template #prepend>
          <div class="brand" :class="{ compact }">
            <div v-if="!compact" class="wordmark">
              <VAvatar :image="portrait" :size="30" rounded="lg" />
              <span>Muika</span>
            </div>
            <VBtn
              icon
              variant="text"
              size="small"
              :aria-label="mobile ? '关闭导航' : compact ? '展开侧栏' : '收起侧栏'"
              :title="mobile ? '关闭导航' : compact ? '展开侧栏' : '收起侧栏'"
              @click="fold"
            >
              <PanelLeft />
            </VBtn>
          </div>
        </template>

        <VList nav class="navigation">
          <template v-for="p in pages" :key="p.id">
            <VListSubheader v-if="!compact && (p.id === 'overview' || p.id === 'bots')">
              {{ p.id === 'overview' ? '日常' : '管理' }}
            </VListSubheader>
            <VListItem
              v-if="p.id !== 'settings'"
              :href="'#' + p.id"
              :title="compact ? undefined : p.name"
              :active="page === p.id"
              :aria-current="page === p.id ? 'page' : undefined"
              :aria-label="p.name"
              :class="{ 'rail-item': compact }"
              color="primary"
              rounded="lg"
              @click.prevent="navigate(p.id)"
            >
              <template #prepend><component :is="p.icon" /></template>
              <VTooltip v-if="compact" activator="parent" location="end" :text="p.name" />
            </VListItem>
          </template>
        </VList>

        <template #append>
          <VList nav class="navigation navigation-footer">
            <VListItem
              href="#settings"
              :title="compact ? undefined : '设置'"
              :active="page === 'settings'"
              :aria-current="page === 'settings' ? 'page' : undefined"
              :class="{ 'rail-item': compact }"
              aria-label="设置"
              color="primary"
              rounded="lg"
              @click.prevent="navigate('settings')"
            >
              <template #prepend><Settings2 /></template>
              <VTooltip v-if="compact" activator="parent" location="end" text="设置" />
            </VListItem>
          </VList>
        </template>
      </VNavigationDrawer>

      <VAppBar color="background" elevation="0" :height="48">
        <div class="top">
          <VBtn v-if="mobile" icon variant="text" size="small" aria-label="打开导航" @click="drawer = true">
            <Menu />
          </VBtn>
          <VSpacer />
          <VBtn
            class="project-link"
            variant="text"
            size="small"
            href="https://mas.snowy.moe/"
            target="_blank"
            rel="noopener noreferrer"
            aria-label="使用文档"
            title="使用文档"
          >
            <BookOpen />
            <span>使用文档</span>
          </VBtn>
          <VBtn
            class="project-link"
            variant="text"
            size="small"
            href="https://github.com/Moemu/Muika-After-Story"
            target="_blank"
            rel="noopener noreferrer"
            aria-label="GitHub 仓库"
            title="GitHub 仓库"
          >
            <Github />
            <span>GitHub</span>
          </VBtn>
          <VBtn icon variant="text" size="small" aria-label="切换外观" title="切换外观" @click="theme">
            <Sun v-if="dark" />
            <Moon v-else />
          </VBtn>
        </div>
        <template #append>
          <VBtn icon variant="text" size="small" aria-label="退出登录" title="退出登录" @click="logout">
            <LogOut />
          </VBtn>
        </template>
      </VAppBar>

      <VMain class="dashboard-main" scrollable>
        <div :key="page" class="page-frame">
          <VContainer fluid class="page-content">
            <VAlert v-if="fault" type="error" class="mb-4">面板连接中断，正在重试。{{ fault }}</VAlert>
            <template v-if="pageDependency.ready" :key="pageKey">
              <Overview v-if="page === 'overview'" @open="navigate" />
              <HostPage v-else-if="page === 'host'" />
              <Extensions v-else-if="page === 'extensions'" />
              <PluginMarket v-else-if="page === 'market'" />
              <UsagePage v-else-if="page === 'usage'" />
              <ActivityPage v-else-if="page === 'journal'" />
              <PersonaPage v-else-if="page === 'personas'" />
              <DevicesPage v-else-if="page === 'nodes'" />
              <InnerStatePage v-else-if="page === 'inner'" />
              <ConfigEditor v-else-if="page === 'models'" />
              <BotsPage v-else-if="page === 'bots'" />
              <SettingsPage v-else-if="page === 'settings'" />
              <Operations v-else :page="page" @open="navigate" />
            </template>
            <VAlert v-else-if="pageDependency.error && !fault" type="info" class="mb-4">{{ pageDependency.error }}</VAlert>
            <VProgressLinear v-else-if="!fault && !pageDependency.error" indeterminate aria-label="正在连接面板" />
          </VContainer>
        </div>
      </VMain>

      <VSnackbar :model-value="!!notice" :timeout="-1" @update:model-value="!$event && (notice = '')">
        {{ notice }}
        <template #actions>
          <VBtn icon variant="text" size="small" aria-label="关闭通知" @click="notice = ''"><X /></VBtn>
        </template>
      </VSnackbar>
    </template>
  </VApp>
</template>
