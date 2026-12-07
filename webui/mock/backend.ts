import { randomUUID } from 'node:crypto'
import { RequestError, type ActivityPeriod } from '../backend.ts'
import type { ApiModel } from '../api/client.ts'
import type { Config, ConfigAction, LiveStatus, Connections, InnerState, PersonaCatalog, PluginMeta, PluginValue, Runtime, TemplateSelection } from '../shared.ts'
import { mockActivity, plugins, seedConfig, seedDiaries, seedSession, templateSources } from './fixtures.ts'
import nunjucks from 'nunjucks'
import { createMockMarket } from './market.ts'

const gib = 1024 ** 3
type Secrets = Record<string, string>

const referenceFields = {
  agent: 'agent_model',
  summary: 'session_summarize_model',
  review: 'code_review_model',
} as const
const referenceKinds = ['agent', 'summary', 'review'] as const

export function modelReferences(config: Config): ApiModel<'ModelReference'>[] {
  const refs: ApiModel<'ModelReference'>[] = [
    { kind: 'preferred', id: config.current },
    { kind: 'default', id: config.defaultModel },
  ]
  for (const kind of referenceKinds) {
    const field = referenceFields[kind]
    for (const id of new Set([config.settings[field], config.pendingSettings[field]])) {
      if (id) refs.push({ kind, id })
    }
  }
  return refs
}

function update(
  next: Config,
  action: ConfigAction,
  credentials: Secrets,
  plugins: PluginMeta[],
): string {
  switch (action.type) {
    case 'model': {
      if (next.models.some((model) => model.name === action.value.name && model.id !== action.id))
        throw new RequestError(409, '名称已存在')
      const id = action.id || randomUUID()
      if (action.id && !next.models.some((model) => model.id === id))
        throw new RequestError(404, '配置已被移除')
      const key = 'model:' + id
      if (action.clearSecret) delete credentials[key]
      if (action.secret) credentials[key] = action.secret
      if (!next.models.length) next.current = next.defaultModel = id
      next.models = next.models
        .filter((model) => model.id !== id)
        .concat({ ...action.value, id, hasSecret: !!credentials[key] })
      return '已保存模型配置'
    }
    case 'current':
    case 'default':
    case 'delete-model': {
      if (!next.models.some((m) => m.id === action.id)) throw new RequestError(404, '模型配置不存在')
      if (action.type === 'current') {
        next.current = action.id
        return '已设置本地首选模型'
      }
      if (action.type === 'default') {
        next.defaultModel = action.id
        return '已设置启动默认模型'
      }
      if (modelReferences(next).some(ref => ref.id === action.id))
        throw new RequestError(409, '此模型仍被引用，请先更换引用')
      delete credentials['model:' + action.id]
      next.models = next.models.filter((x) => x.id !== action.id)
      return '已移除模型配置'
    }
    case 'settings': {
      const pending = { ...next.pendingSettings, ...action.value }
      for (const field of Object.values(referenceFields)) {
        const id = pending[field] ?? next.settings[field]
        if (id && !next.models.some(model => model.id === id)) throw new RequestError(422, '引用的模型不存在')
      }
      for (const field of Object.keys(pending) as Array<keyof typeof pending>) {
        if (JSON.stringify(pending[field]) === JSON.stringify(next.settings[field])) delete pending[field]
      }
      next.pendingSettings = pending
      return '已保存实例配置'
    }
    case 'extension': {
      const meta = plugins.find((p) => p.id === action.id)
      if (!meta) throw new RequestError(404, '插件已移除')
      if (meta.builtin && !action.enabled) throw new RequestError(400, '内置插件不能停用')
      const values: Record<string, PluginValue> = {},
        secretFields: string[] = []
      for (const field of meta.fields) {
        const key = 'plugin:' + meta.id + ':' + field.key
        if (field.kind === 'password') {
          const secret = action.secrets?.[field.key]
          if (secret) credentials[key] = secret
          else if (secret === '') delete credentials[key]
          if (credentials[key]) secretFields.push(field.key)
          continue
        }
        const value = action.values[field.key] ?? field.value
        if (
          typeof value !== typeof field.value ||
          (field.options && value !== '' && !field.options.includes(String(value)))
        )
          throw new RequestError(400, '配置值无效')
        values[field.key] = value
      }
      const extension = { id: meta.id, enabled: action.enabled, values, secretFields }
      const index = next.extensions.findIndex((e) => e.id === action.id)
      if (index === -1) next.extensions.push(extension)
      else next.extensions[index] = extension
      return '已保存扩展设置'
    }
    case 'review': {
      const task = next.tasks?.find((t) => t.id === action.id)
      if (task?.status !== 'pending') throw new RequestError(409, '请求已处理或不存在')
      task.status = action.decision
      return task.status === 'approved' ? '已批准本地审查' : '已拒绝本地审查'
    }
  }
}

export function createMockBackend() {
  const { closeMarket, marketPlugins, ...market } = createMockMarket()
  const started = Date.now()
  const instance = randomUUID().replaceAll('-', '')
  let config = seedConfig(started)
  const context = seedSession(started)
  const diaries = seedDiaries(started)
  let secrets = { 'model:demo-chat': 'demo', 'model:demo-agent': 'demo' }
  const coreModel = config.models[0]
  const coreStatus: LiveStatus = {
    model: coreModel.model_name,
    provider: coreModel.provider,
    multimodal: coreModel.multimodal,
    window: coreModel.context_window,
    turns: context.messages.length,
    started: started - 5_400_000,
    sessionStart: new Date(started - 1_800_000).toISOString(),
  }
  const logs: string[] = []
  const templates: PersonaCatalog = {
    target: 'demo-workstation',
    persona: 'Muika.md.jinja2',
    agent: 'Muika.agent.jinja2',
    templates: [...templateSources].map(([name, { source }]) => ({ name, source, editable: source === 'local' })),
  }
  const templateEnvironment = new nunjucks.Environment(null, { autoescape: true })
  const at = (offset: number) => new Date(started - offset).toISOString()
  const currentTemplateData = {
    event_type: 'user_message',
    is_chat: true,
    is_first_session: false,
    enable_agent: true,
    heartbeat_intensity: 'low',
    action_permission: 'write',
    current_time: at(0),
    state: {
      attention: 0.78,
      loneliness: 0.31,
      curiosity: 0.62,
      boredom: 0.18,
      mood: 'calm',
      last_interaction: at(15_000),
      last_proactive_at: at(180_000),
      active_topic: null,
    },
    recent_intentions: '下次问问哪一条阅读笔记最有用。',
    memory_context: '玩家正在整理阅读笔记。',
    adapters_info: 'QQ 与 AstrBot 已连接。',
    lonely_desc: 'You feel at ease.',
    focus_desc: 'You are focused.',
    boredom_desc: 'You have plenty to do.',
    is_expand_topic: false,
    time_tone_hint: null,
    absence_bucket: null,
    last_user_message_time: null,
    version: 'demo',
  }

  function source(name: string) {
    const entry = templateSources.get(name)
    if (!entry) throw new RequestError(404, '模板不存在，请刷新列表。')
    return { text: entry.text }
  }
  function templateData({ target, slot }: Pick<TemplateSelection, 'target' | 'slot'>) {
    if (target !== templates.target) throw new RequestError(409, 'Core 已改变，请重新打开模板。')
    return slot === 'agent' ? {} : currentTemplateData
  }
  function render(selection: TemplateSelection) {
    const { text } = source(selection.name)
    const data = templateData(selection)
    try {
      return {
        text: templateEnvironment
          .renderString(text, data)
          .replace(/\n{3,}/g, '\n\n')
          .trim(),
      }
    } catch (error) {
      throw new RequestError(400, String(error))
    }
  }

  function log(source: string, message: string) {
    logs.push(new Date().toLocaleTimeString('en-GB') + '  INFO   [' + source + '] ' + message)
    if (logs.length > 500) logs.shift()
  }
  return {
    ...market,
    async getConfig() {
      return config
    },
    async applyConfig(action: ConfigAction) {
      const next = structuredClone(config)
      const credentials = { ...secrets }
      const message = update(next, action, credentials, [...plugins, ...marketPlugins()])
      config = next
      secrets = credentials
      log('Panel', message)
      return { config, message }
    },
    plugins() {
      return [...plugins, ...marketPlugins()]
    },
    async coreStatus() {
      return coreStatus
    },
    async connections(): Promise<Connections> {
      return {
        role: 'gateway',
        coreInstance: instance,
        bots: [
          {
            name: 'QQ',
            connectedAt: at(3_600_000),
            lastActiveAt: at(12_000),
            bootstrapped: true,
          },
          {
            name: 'astrbot',



            connectedAt: at(720_000),
            lastActiveAt: at(120_000),
            bootstrapped: false,
          },
        ],
        nodes: [
          {
            name: '笔记本',
            origin: 'demo-core-01',
            priority: 100,

            lastSeenAt: Date.now(),
            status: 'active',
          },
          {
            name: '服务器',
            origin: 'demo-core-02',
            priority: 50,

            lastSeenAt: Date.now() - 2300,
            status: 'standby',
          },
        ],
        activeNode: '笔记本',
        epoch: 2,
      }
    },
    async innerState(): Promise<InnerState> {
      return {
        mood: '平静，带着一点期待',
        reason: '刚整理完阅读笔记，期待下次继续讨论。',
        moodUpdatedAt: new Date(started - 120_000).toISOString(),
        dissonance: 0.25,
        lastConsideredAt: at(240_000),
        rhythm: {
          mood: 'calm',
          attention: 0.78,
          loneliness: 0.31,
          curiosity: 0.62,
          boredom: 0.18,
          lastInteraction: at(15_000),
          lastProactiveAt: at(180_000),
        },
        topic: {
          id: 'reading-notes',
          seed: '哪些阅读笔记值得进一步整理？',
          type: 'memory',
          startedAt: at(180_000),
          userEngaged: true,
        },
        node: { name: '笔记本', peers: ['笔记本', '服务器'], active: true, connected: true, syncError: null },
        intentions: [
          {
            id: 'note',
            description: '下次问问哪一条阅读笔记最有用。',
            status: 'awaiting_feedback',
            updatedAt: new Date(started - 90_000).toISOString(),
            sourceRefs: ['demo:reading-notes'],
            taskId: null,
          },
          {
            id: 'review',
            description: '把剩余的阅读资料按主题归档。',
            status: 'open',
            updatedAt: new Date(started - 180_000).toISOString(),
            sourceRefs: [],
            taskId: 'demo-task-archive',
          },
        ],
      }
    },
    async session(page?: { before: number; scope: string }) {
      if (page && page.scope !== context.scope) throw new RequestError(404, '会话已切换，请刷新')
      const records = page ? context.messages.filter((message) => message.id < page.before) : context.messages
      const messages = records.slice(-50)
      return { ...context, messages, before: records.length > messages.length ? messages[0].id : null }
    },
    async sessionAttachment(turn: number, index: number, scope: string) {
      if (turn !== 1 || index !== 0 || scope !== context.scope)
        throw new RequestError(404, '附件已不在当前会话中或文件已移除')
      return new Response('阅读笔记\n\n1. 排列任务优先级\n2. 留出休息时间\n3. 定期复盘\n', {
        headers: { 'Content-Disposition': 'attachment; filename="context-1-0.txt"' },
      })
    },
    runtime(): Runtime {
      const time = Date.now()
      const tick = Math.floor((time - started) / 2000)
      return {
        host: 'demo-workstation',
        platform: 'Windows_NT · x64',
        cpuName: 'AMD Ryzen 7 7840U',
        cores: 8,
        usedMem: 6 * gib,
        totalMem: 16 * gib,
        disk: { total: 256 * gib, used: 80 * gib },
        samples: [{ time, cpu: 13 + ((tick * 3) % 9), memory: 37.5 }],
        log: logs.join('\n'),
      }
    },
    async personas() {
      return templates
    },
    async templateSource(name: string) {
      return source(name)
    },
    async selectTemplate(selection: TemplateSelection) {
      render(selection)
      templates[selection.slot] = selection.name
      return templates
    },
    activity: async (period: ActivityPeriod) => mockActivity(period),
    diaries: async () => diaries.map(({ id, day, createdAt }) => ({ id, day, createdAt })),
    diary: async (id: number) => diaries.find((entry) => entry.id === id),
    async close() {
      closeMarket()
    },
  }
}
