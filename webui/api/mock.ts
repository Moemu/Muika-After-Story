import { createHash } from 'node:crypto'
import type { createMockBackend } from '../mock/backend.ts'
import { modelReferences } from '../mock/backend.ts'
import type { ConfigAction, PluginMeta, Settings } from '../shared.ts'
import { newModel } from '../shared.ts'
import { instanceHeader } from './client.ts'
import type { ApiModel } from './client.ts'
import type { operations } from './schema.d.ts'
import { ApiFailure } from './router.ts'

type Id = keyof operations
type Inputs<K extends Id> = operations[K] extends { requestBody: { content: { 'application/json': infer B } } } ? B : never
type Path<K extends Id> = NonNullable<operations[K]['parameters']['path']>
type Query<K extends Id> = NonNullable<operations[K]['parameters']['query']>
type Data<R> = R extends { content: { 'application/json': infer B } } ? B : undefined
type Output<K extends Id> = Data<operations[K]['responses'][Extract<keyof operations[K]['responses'], 200 | 201 | 202 | 204>]>
type Result<K extends Id> = { status?: number; headers?: HeadersInit; data?: Output<K>; stream?: Response }
type Args<K extends Id> = { path: Path<K>; query: Query<K>; body: Inputs<K>; headers: Headers }
type Handlers = { [K in Id]: (input: Args<K>) => Promise<Result<K>> }

const allow = { available: true, reason: null } as const
const deny = { available: false, reason: 'unsupported' } as const
const labels = { preferred: 'current', default: 'default', review: 'review' } as const

export function createMockApi(backend: ReturnType<typeof createMockBackend>) {
  const marketReceipts = new Map<string, ApiModel<'MarketOperation'>>()
  const userTemplates = new Map<string, string>()
  const templateDataSchema: ApiModel<'TemplateDataSchema'> = {
    fields: [
      { path: 'event_type', type: 'string', default: 'user_message', description: '事件类型：user_message、session_bootstrap 等。', readonly: false },
      { path: 'is_chat', type: 'boolean', default: false, description: '是否为对话模式。', readonly: false },
      { path: 'enable_agent', type: 'boolean', default: true, description: '是否允许行动半身执行任务。', readonly: false },
      { path: 'action_permission', type: 'string', default: 'write', description: '行动权限：read_only、write、self_modify。', readonly: false },
      { path: 'is_first_session', type: 'boolean', default: false, description: '是否为本轮首次对话。', readonly: false },
      { path: 'is_expand_topic', type: 'boolean', default: false, description: '是否为主动展开话题。', readonly: false },
      { path: 'heartbeat_intensity', type: 'string', default: 'off', description: '内心独白强度：off、low、medium、high。', readonly: false },
      { path: 'memory_context', type: 'string | null', default: null, description: '记忆上下文，可能为空。', readonly: false },
      { path: 'recent_intentions', type: 'string | null', default: null, description: '最近的意图或持续状态。', readonly: false },
      { path: 'lonely_desc', type: 'string | null', default: null, description: '由 state.loneliness 派生的陪伴描述。', readonly: false },
      { path: 'focus_desc', type: 'string | null', default: null, description: '由 state.attention 派生的专注描述。', readonly: false },
      { path: 'boredom_desc', type: 'string | null', default: null, description: '由 state.boredom 派生的无聊描述。', readonly: false },
      { path: 'current_time', type: 'string', default: '2026-01-01 00:00:00', description: '当前时间，格式 YYYY-MM-DD HH:MM:SS。', readonly: false },
      { path: 'time_tone_hint', type: 'string | null', default: null, description: '时间语气提示。', readonly: false },
      { path: 'absence_bucket', type: 'string | null', default: null, description: '离开时长的分桶。', readonly: false },
      { path: 'last_user_message_time', type: 'string | null', default: null, description: '最近一条玩家消息的时间。', readonly: false },
      { path: 'adapters_info', type: 'string | null', default: null, description: '适配器信息。', readonly: false },
      { path: 'version', type: 'string', default: 'mock', description: 'MAS 版本。', readonly: false },
      { path: 'state.attention', type: 'number', default: 1, description: '专注度 0..1。', readonly: false },
      { path: 'state.loneliness', type: 'number', default: 0, description: '陪伴需求 0..1。', readonly: false },
      { path: 'state.curiosity', type: 'number', default: 0.5, description: '探索欲 0..1。', readonly: false },
      { path: 'state.boredom', type: 'number', default: 0, description: '无聊程度 0..1。', readonly: false },
      { path: 'state.mood', type: 'string', default: 'calm', description: '由孤独感和无聊感派生的情绪：calm、bored、lonely。', readonly: true },
      { path: 'state.last_interaction', type: 'string', default: '2026-01-01T00:00:00', description: '最近一次交流时间（ISO 8601）。', readonly: true },
      { path: 'state.last_proactive_at', type: 'string | null', default: null, description: '最近一次主动发言时间。', readonly: false },
      { path: 'state.active_topic', type: 'object | null', default: null, description: '当前活跃话题；含 topic_id、topic_seed、topic_type、started_at、user_engaged。', readonly: false },
    ],
    example: {
      event_type: 'user_message', is_chat: true, enable_agent: true, action_permission: 'write',
      is_first_session: false, is_expand_topic: false, heartbeat_intensity: 'off',
      memory_context: null, recent_intentions: null,
      current_time: '2026-01-01 00:00:00', time_tone_hint: null, absence_bucket: null,
      last_user_message_time: null, adapters_info: null, version: 'mock',
      state: { attention: 1, loneliness: 0, curiosity: 0.5, boredom: 0, mood: 'calm',
        last_interaction: '2026-01-01T00:00:00', last_proactive_at: null, active_topic: null },
    },
  }
  let activeMarket = ''
  const compatible = (headers: Headers, version: string) => {
    if (!headers.has('If-Match')) throw new ApiFailure(428, 'revision_required', '请先读取资源版本')
    if (headers.get('If-Match') !== version) throw new ApiFailure(412, 'revision_mismatch', '资源已更新，请刷新')
  }

  const configChange = async (action: ConfigAction) => (await backend.applyConfig(action)).config

  const applyModel = async (id: string, body: ApiModel<'ModelPatch'>) => {
    const current = await backend.getConfig()
    const previous = current.models.find(item => item.id === id)
    if (id && !previous) throw new ApiFailure(404, 'not_found', '模型不存在')
    const { secret, ...values } = body
    const { hasSecret: _secret, id: _id, ...base } = { ...newModel(), ...previous }
    return configChange({
      type: 'model', id, value: { ...base, ...values },
      secret: secret?.action === 'replace' ? secret.value : undefined,
      clearSecret: secret?.action === 'clear',
    })
  }

  async function selectModel(id: string, kind: 'preferred' | 'default') {
    const config = await configChange({ type: labels[kind], id })
    return { data: { preferred: config.current, default: config.defaultModel } }
  }

  async function plugins() {
    const set = await backend.plugins()
    const config = await backend.getConfig()
    return set.map(plugin => {
      const active = config.extensions.find(one => one.id === plugin.id)
      return { id: plugin.id, name: plugin.name, description: plugin.description, usage: plugin.usage,
        homepage: plugin.homepage, builtin: plugin.builtin, enabled: active?.enabled ?? plugin.enabledByDefault ?? true,
        loaded: active?.enabled ?? plugin.enabledByDefault ?? true,
        canConfigure: plugin.fields.length ? allow : deny, canSetEnabled: plugin.builtin ? {
          available: false, reason: 'builtin_protected' as const,
        } : allow }
    })
  }

  async function plugin(id: string): Promise<PluginMeta> {
    const list = await backend.plugins()
    const found = list.find(item => item.id === id)
    if (!found) throw new ApiFailure(404, 'not_found', '扩展未安装')
    return found
  }

  const reviewKey = (id: string) => createHash('sha256').update(id).digest('hex')
  const review = async (id: string) => {
    const task = (await backend.getConfig()).tasks?.find(task => reviewKey(task.id) === id)
    if (!task) throw new ApiFailure(404, 'not_found', '审查请求不存在')
    const status = task.status === 'completed' ? 'used' : task.status
    return { task, view: { id, kind: task.kind, status, reason: task.name, impact: '', files: {},
      canDecide: task.status === 'pending' ? allow : deny,
    } satisfies ApiModel<'ReviewView'> }
  }

  async function marketAction(headers: Headers, action: ApiModel<'MarketOperation'>['action'], entryId: string | null) {
    const key = headers.get('Idempotency-Key')
    if (!key || !/^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test(key)) throw new ApiFailure(400, 'invalid_request', '需要有效的幂等键')
    const id = key.toLowerCase()
    const old = marketReceipts.get(id)
    if (old && (old.action !== action || old.entryId !== entryId))
      throw new ApiFailure(409, 'conflict', '同一操作 ID 已用于不同请求')
    if (old) return old
    if (activeMarket) throw new ApiFailure(429, 'busy', '另一个市场操作正在进行')
    const market = await backend.marketState()
    const stamp = new Date().toISOString()
    const receipt: ApiModel<'MarketOperation'> = { id, nodeId: (await backend.connections()).nodes.find(node => node.name === market.target)?.origin ?? market.target, action, entryId,
      status: 'succeeded', message: '索引已刷新', createdAt: stamp, updatedAt: stamp }
    if (action !== 'refresh' && entryId) {
      await backend.marketAction({ action, id: entryId, target: market.target })
      receipt.status = 'running'
      receipt.message = ''
      activeMarket = id
    }
    marketReceipts.set(id, receipt)
    return receipt
  }

  const handlers: Handlers = {
    'runtime.get': async () => ({ data: await backend.runtime() }),
    'connections.get': async () => ({ data: await backend.connections() }),
    'core_status.get': async () => ({ data: (await backend.coreStatus())! }),
    'inner_state.get': async () => ({ data: await backend.innerState() }),
    'session.page': async ({ query }) => ({
      data: await backend.session(query.before == null ? undefined : { before: query.before, scope: query.scope ?? '' }),
    }),
    'session.download': async ({ path, query }) => ({
      stream: await backend.sessionAttachment(path.recordId, path.index, query.scope),
    }),
    'diaries.list': async () => ({ data: { items: await backend.diaries() } }),
    'diaries.get': async ({ path }) => {
      const data = await backend.diary(path.id)
      if (!data) throw new ApiFailure(404, 'not_found', '找不到这篇日记')
      return { data }
    },
    'usage.report': async ({ query }) => ({ data: await backend.activity(query.period ?? 'today') }),
    'models.list': async () => {
      const config = await backend.getConfig()
      return { data: {
        models: config.models,
        references: modelReferences(config),
      } }
    },
    'models.create': async ({ body }) => {
      const config = await applyModel('', body)
      return { status: 201, data: config.models.at(-1) }
    },
    'models.patch': async ({ path, body }) => {
      const config = await applyModel(path.id, body)
      return { data: config.models.find(item => item.id === path.id) }
    },
    'models.delete': async ({ path }) => {
      await configChange({ type: 'delete-model', id: path.id })
      return { status: 204 }
    },
    'models.set_preferred': async ({ body }) => selectModel(body.id, 'preferred'),
    'models.set_default': async ({ body }) => selectModel(body.id, 'default'),
    'settings.get': async () => {
      const config = await backend.getConfig()
      return { data: { effective: config.settings, pending: config.pendingSettings } }
    },
    'settings.patch': async ({ body }) => {
      const config = await configChange({ type: 'settings', value: body })
      const keys = Object.keys(body) as Array<keyof Settings>
      const changes = Object.fromEntries(keys.map(key =>
        [key, Object.hasOwn(config.pendingSettings, key) ? 'restart_required' as const : 'applied' as const]))
      return { data: { effective: config.settings, pending: config.pendingSettings, changes } }
    },
    'templates.list': async () => {
      const catalog = await backend.personas()
      const templates = catalog.templates.map(template => ({ ...template, editable: template.source === 'local' }))
      for (const [name, source] of userTemplates)
        if (!templates.some(template => template.name === name))
          templates.push({ name, source: 'local', editable: true })
      templates.sort((left, right) => left.name.localeCompare(right.name))
      return { data: { ...catalog, templates } }
    },
    'templates.data_schema': async () => ({ data: templateDataSchema }),
    'templates.source': async ({ query }) => ({
      data: userTemplates.has(query.name)
        ? { text: userTemplates.get(query.name)! }
        : await backend.templateSource(query.name),
    }),
    'templates.create': async ({ body }) => {
      if (userTemplates.has(body.name) || (await backend.personas()).templates.some(template => template.name === body.name))
        throw new ApiFailure(409, 'conflict', '模板已存在')
      userTemplates.set(body.name, body.source)
      return { status: 201, data: { text: body.source } }
    },
    'templates.update': async ({ body }) => {
      if (!userTemplates.has(body.name)) throw new ApiFailure(404, 'not_found', '用户模板不存在')
      userTemplates.set(body.name, body.source)
      return { data: { text: body.source } }
    },
    'templates.delete': async ({ path }) => {
      if (!userTemplates.delete(path.name)) throw new ApiFailure(404, 'not_found', '用户模板不存在')
      return { status: 204 }
    },
    'templates.assign': async ({ path, body }) => {
      const catalog = await backend.personas()
      const data = await backend.selectTemplate({ target: catalog.target, slot: path.slot, name: body.name })
      return { data: { ...data, templates: data.templates.map(template => ({ ...template, editable: template.source === 'local' })) } }
    },
    'extensions.list': async () => ({
      data: { items: await plugins() },
    }),
    'extensions.config': async ({ path }) => {
      const meta = await plugin(path.id)
      const config = await backend.getConfig()
      const record = config.extensions.find(entry => entry.id === path.id)
      return { data: {
        fields: meta.fields.map(field => ({ ...field, value: record?.values[field.key] ?? field.value, options: field.options ?? null })),
        hasSecret: record?.secretFields ?? [], capabilities: {},
      } }
    },
    'extensions.update_config': async ({ path, body }) => {
      const current = (await plugins()).find(item => item.id === path.id)
      if (!current) throw new ApiFailure(404, 'not_found', '扩展未安装')
      if (!current.canConfigure.available) throw new ApiFailure(403, 'forbidden', '此扩展尚未声明可编辑配置')
      const before = (await backend.getConfig()).extensions.find(item => item.id === path.id)
      const secrets = Object.fromEntries(Object.entries(body.secrets ?? {})
        .flatMap(([key, secret]) => secret.action === 'replace' ? [[key, secret.value]] : secret.action === 'clear' ? [[key, '']] : []))
      await configChange({ type: 'extension', id: path.id, enabled: current.enabled,
        values: { ...before?.values, ...body.values }, secrets })
      return { data: (await plugins()).find(entry => entry.id === path.id) }
    },
    'extensions.set_enabled': async ({ path, body }) => {
      const snapshot = await backend.getConfig()
      const old = snapshot.extensions.find(item => item.id === path.id)
      await configChange({ type: 'extension', id: path.id,
        enabled: body.enabled, values: old?.values ?? {} })
      return { data: (await plugins()).find(entry => entry.id === path.id) }
    },
    'market.catalog': async () => {
      const catalog = await backend.marketCatalog()
      return { data: { ...catalog, installed: (await backend.marketState()).installed } }
    },
    'market.refresh': async ({ headers }) => {
      const data = await marketAction(headers, 'refresh', null)
      return { status: 202, data }
    },
    'market.submit': async ({ headers, body }) => {
      const data = await marketAction(headers, body.action, body.id)
      return { status: 202, data }
    },
    'market.operation': async ({ path, query }) => {
      const data = marketReceipts.get(path.id.toLowerCase())
      if (!data || data.nodeId !== query.nodeId) throw new ApiFailure(404, 'not_found', '市场操作不存在')
      if (activeMarket === path.id) {
        const state = (await backend.marketState()).operation
        if (state && state.status !== 'running') {
          data.status = state.status
          data.message = state.message
          data.updatedAt = new Date().toISOString()
          activeMarket = ''
        }
      }
      return { data }
    },
    'tasks.list': async () => {
      const tasks = (await backend.getConfig()).tasks ?? []
      return { data: { items: tasks.map(task => ({
        id: task.id, title: task.name, createdAt: task.time, updatedAt: task.time,
        status: task.status === 'pending' ? 'blocked' : 'completed',
        reviewId: task.status !== 'completed' ? reviewKey(task.id) : null,
      })) } }
    },
    'reviews.get': async ({ path }) => {
      const { view } = await review(path.id)
      return { data: view, headers: { ETag: '"review-' + view.status + '"' } }
    },
    'reviews.decide': async ({ path, headers, body }) => {
      const { task, view } = await review(path.id)
      compatible(headers, '"review-' + view.status + '"')
      await backend.applyConfig({ type: 'review', id: task.id, decision: body.decision })
      return { data: { review: (await review(path.id)).view, taskWake: 'completed' } }
    },
    'capabilities.get': async () => {
      const coreInstance = (await backend.connections()).coreInstance ?? 'mock'
      const operations = Object.fromEntries(
        [
          'models.create', 'models.patch', 'models.delete', 'models.set_preferred', 'models.set_default',
          'settings.patch', 'templates.preview', 'templates.assign',
          'extensions.update_config', 'extensions.set_enabled',
          'market.refresh', 'market.submit', 'reviews.decide',
        ].map(id => [id, { available: true }]),
      )
      return { data: { coreInstance, operations, fields: {} } }
    },
  }

  return async function handle(operation: Id, path: Record<string, string | number>, query: Record<string, string | number>,
                               body: unknown, headers: Headers) {
    const instance = (await backend.connections()).coreInstance
    const expected = headers.get(instanceHeader)
    if (expected && expected !== instance) throw new ApiFailure(409, 'core_changed', 'Core 已切换')
    const handler = handlers[operation] as (input: {
      path: Record<string, string | number>; query: Record<string, string | number>; body: unknown; headers: Headers
    }) => Promise<Result<Id>>
    return handler({ path, query, body, headers })
  }
}
