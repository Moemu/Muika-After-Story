import { instanceHeader, requestApi, RequestError as ApiRequestError, type ApiModel, type ApiOptions, type Method, type Target } from '../api/client.ts'
import { ref, shallowRef } from 'vue'
import {
  type AuthStatus,
  type LiveStatus,
  type Runtime,
} from '../shared'
export const modelError = ref('')
export const marketReceipt = shallowRef<{ id: string; nodeId: string }>()
export const modelCatalog = shallowRef<ApiModel<'ModelCatalog'>>()
export const capabilities = shallowRef<ApiModel<'CapabilitiesView'>>()
let capabilityStamp = 0
let capabilityLoad: Promise<void> | undefined

export async function coreApi<M extends Method, P extends Target<M>>(method: M, route: P, options: ApiOptions<M,P> = {}) {
  const session = auth.value
  const current = connections.value?.coreInstance ?? undefined
  const generation = coreGeneration
  try {
    const result = await requestApi(method, route, { ...options, instance: current })
    if (session !== auth.value || generation !== coreGeneration || (current && result.instance !== current))
      throw method === 'get'
        ? new ApiRequestError(409, 'Core 已切换，请刷新后重试', { code: 'core_changed' })
        : new ApiRequestError(504, 'Core 已切换，请核对原节点的操作结果。', { code: 'outcome_unknown' })
    return result
  } catch (error) {
    if (error instanceof ApiRequestError && session === auth.value) {
      if (error.status === 401) setAuth({ status: 'signed-out' })
      if (error.status === 403) invalidateCapabilities()
    }
    throw error
  }
}

export function loadCapabilities() {
  if (!connections.value?.coreInstance || Date.now() < capabilityStamp) return
  if (!capabilityLoad) capabilityLoad = coreApi('get','/api/v1/capabilities').then(result => {
    if (result.data.coreInstance !== connections.value?.coreInstance) return
    capabilities.value = result.data
    capabilityStamp = Date.now() + 10_000
  }).finally(() => { capabilityLoad = undefined })
  return capabilityLoad
}
export function invalidateCapabilities() {
  capabilityStamp = 0
  capabilities.value = undefined
  void loadCapabilities()?.catch(() => undefined)
}
export function capabilityReason(name: string, path: string) {
  const availability = capabilities.value?.fields[name]?.[path]
  if (availability?.available !== false) return ''
  const reasons: Record<string, string> = {
    env_managed: '由进程环境管理，请在部署配置中修改。',
    unsupported: '当前 Core 不支持此操作。',
    builtin_protected: '内置扩展受保护。',
    review_expired: '此审查已失效。',
  }
  return availability?.reason ? reasons[availability.reason] ?? availability.reason : '当前 Core 的操作能力暂不可用。'
}
export function writable(operationId?: string) {
  const core = Boolean(connections.value?.coreInstance)
  const operation = operationId ? capabilities.value?.operations[operationId] : undefined
  return operation ? operation.available : core
}
export async function reloadModels() {
  try {
    const { data } = await coreApi('get', '/api/v1/models')
    modelCatalog.value = data
    modelError.value = ''
  } catch (error) {
    modelError.value = errorText(error)
    throw error
  }
}

export const runtime = shallowRef<Runtime>()
export const connections = shallowRef<ApiModel<'ConnectionsView'>>()
export const auth = shallowRef<AuthStatus>()
export const fault = ref(''),
  notice = ref(''),
  pending = ref(false),
  dirty = ref(false)
let noticeTimer: ReturnType<typeof setTimeout>
let coreGeneration = 0
export function tell(message: string) {
  notice.value = message
  clearTimeout(noticeTimer)
  noticeTimer = setTimeout(() => (notice.value = ''), 5400)
}
async function fetchApi<T>(path: string, data: unknown, timeout: number, instance?: string) {
  const session = auth.value
  const headers = new Headers(data === undefined ? {} : { 'Content-Type': 'application/json' })
  if (instance) headers.set(instanceHeader, instance)
  const res = await fetch('/api/' + path, {
    method: data === undefined ? 'GET' : 'POST',
    headers,
    body: data === undefined ? undefined : JSON.stringify(data),
    signal: AbortSignal.timeout(timeout),
  })
  const result = await res.json()
  if (res.status === 401 && path !== 'auth/login' && session === auth.value) setAuth({ status: 'signed-out' })
  if (!res.ok) throw new ApiRequestError(res.status, result.message || '请求失败')
  return { data: result as T, instance: res.headers.get(instanceHeader) }
}
export async function request<T>(path: string, data?: unknown, timeout = 12000): Promise<T> {
  return (await fetchApi<T>(path, data, timeout)).data
}
export function clearCore() {
  coreGeneration++
  modelCatalog.value = undefined
  modelError.value = ''
  capabilities.value = undefined
  capabilityStamp = 0
  liveCore.value = null
  dirty.value = false
}
export function setAuth(status: AuthStatus) {
  auth.value = status
  if (status.status !== 'authenticated') {
    clearCore()
    marketReceipt.value = undefined
    runtime.value = undefined
    connections.value = undefined
    notice.value = ''
  }
}
export function errorText(e: unknown) {
  if (e instanceof ApiRequestError && e.fields?.length)
    return e.message + '。' + e.fields.map(field => field.path + ' ' + field.message).join('；')
  return e instanceof Error ? e.message : String(e)
}
export const gib = (n: number) => (n / 1024 ** 3).toFixed(1)
export function duration(start: number) {
  const secs = Math.max(0, Math.floor((Date.now() - start) / 1000))
  return secs >= 3600
    ? Math.floor(secs / 3600) + ' 小时 ' + Math.floor((secs % 3600) / 60) + ' 分钟'
    : secs >= 60
      ? Math.floor(secs / 60) + ' 分钟'
      : secs + ' 秒'
}

export const liveCore = shallowRef<LiveStatus | null>(null)
export const tokenCount = (n: number) =>
  new Intl.NumberFormat('en-US', { notation: 'compact', maximumFractionDigits: 2 }).format(n)
