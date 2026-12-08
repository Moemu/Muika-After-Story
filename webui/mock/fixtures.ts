import { activityDays, localDay, type ActivityPeriod } from '../backend.ts'
import {
  initialConfig,
  newModel,
  type ActivityReport,
  type Diary,
  type SessionContext,
  type PersonaTemplate,
  type PluginMeta,
  type UsageRow,
} from '../shared.ts'

const models = [
  { id: 'demo-chat', name: '通用对话', model_name: 'gpt-4.1-mini', provider: 'openai', multimodal: true },
  {
    id: 'demo-agent',
    name: '任务助手',
    model_name: 'claude-sonnet-4-6',
    provider: 'anthropic',
    multimodal: true,
  },
  { id: 'demo-local', name: '本地轻量', model_name: 'qwen3:4b', provider: 'ollama', multimodal: false },
] as const

export function seedConfig(now: number) {
  const config = initialConfig()
  config.models = models.map((model) => ({
    ...newModel(),
    ...model,
    enable_thinking: model.provider === 'anthropic' ? true : null,
    stream: true,
    hasSecret: model.provider !== 'ollama',
  }))
  config.current = config.defaultModel = 'demo-chat'
  Object.assign(config.settings, {
    agent_model: 'demo-agent',
    action_permission: 'self_modify',
    code_review_mode: 'manual',
  })
  config.extensions = [
    { id: 'mas_plugin_status', enabled: true, values: { nickname: 'Muika' }, secretFields: [] },
  ]
  config.tasks = [
    {
      id: 'review-demo',
      name: '更新日记索引规则',
      status: 'pending',
      kind: '工作区审查',
      time: new Date(now - 900_000).toISOString(),
    },
    {
      id: 'review-backup-demo',
      name: '调整备份保留天数',
      status: 'pending',
      kind: '工作区审查',
      time: new Date(now - 3_600_000).toISOString(),
    },
    {
      id: 'journal-demo',
      name: '整理近期会话摘要',
      status: 'completed',
      kind: '日记整理',
      time: new Date(now - 86_400_000).toISOString(),
    },
  ]
  return config
}

export const plugins: PluginMeta[] = [
  {
    id: 'commands',
    name: 'muika_builtin_commands',
    description: '查询会话、模型与任务状态。',
    usage: '在聊天中使用 .help 查看指令。',
    homepage: '',
    builtin: true,
    fields: [],
  },
  {
    id: 'web_search',
    name: 'web_search',
    description: '配置助手使用的搜索服务。',
    usage: '供 Agent 查询网页信息。',
    homepage: '',
    builtin: true,
    fields: [
      { key: 'provider', kind: 'select', value: '', options: ['tavily', 'perplexity', 'deepseek'] },
      { key: 'api_key', kind: 'password', value: '' },
    ],
  },
  {
    id: 'mas_plugin_daily',
    name: 'Muika 日报',
    description: '生成当日活动和用量摘要。',
    usage: '.daily',
    homepage: '',
    builtin: false,
    fields: [
      { key: 'avatar_url', kind: 'text', value: 'https://assets.example.invalid/avatar.webp' },
      { key: 'background_url', kind: 'text', value: 'https://assets.example.invalid/background.webp' },
      { key: 'nickname', kind: 'text', value: 'Muika' },
      { key: 'hitokoto_categories', kind: 'text', value: 'a,b' },
      { key: 'priority', kind: 'number', value: 5 },
      { key: 'wakatime_api_key', kind: 'password', value: '' },
      { key: 'wakatime_timezone', kind: 'text', value: '' },
      { key: 'wakatime_top_items', kind: 'number', value: 3 },
      { key: 'wakatime_api_base', kind: 'text', value: 'https://wakatime.example.invalid/api/v1' },
    ],
  },
  {
    id: 'mas_plugin_status',
    name: 'Muika 状态',
    description: '在聊天中查看模型和会话状态。',
    usage: '.status',
    homepage: '',
    builtin: false,
    fields: [
      { key: 'avatar_url', kind: 'text', value: 'https://assets.example.invalid/avatar.webp' },
      { key: 'background_url', kind: 'text', value: 'https://assets.example.invalid/background.webp' },
      { key: 'nickname', kind: 'text', value: 'Muika' },
      { key: 'priority', kind: 'number', value: 5 },
    ],
  },
]

export const templateSources = new Map<string, { source: PersonaTemplate['source']; text: string }>([
  ['Muika.md.jinja2', { source: 'builtin', text: '# Muika\n\n你是 Muika。请用清楚、自然的语言回应。\n' }],
  [
    'Muice.md.jinja2',
    {
      source: 'builtin',
      text: `# Muice

你是 Muice。回复要简短、口语化，先回应玩家最在意的那一句。{% if memory_context %}

已知的上下文：{{ memory_context }}{% endif %}`,
    },
  ],
  [
    'Muika.agent.jinja2',
    { source: 'builtin', text: '# Muika Agent\n\n确认目标，逐步处理任务，并概括结果。\n' },
  ],
  [
    'demo-persona.md.jinja2',
    {
      source: 'local',
      text: '# Muika\n\n用简短的话说明今天的进展。{% if current_time %}\n当前时间：{{ current_time }}{% endif %}\n',
    },
  ],
  [
    'demo-agent.jinja2',
    {
      source: 'local',
      text: '# 任务助手\n\n整理待办事项并列出下一步。{% if task %}\n任务：{{ task }}{% endif %}\n',
    },
  ],
])

// Model mix, token scale and cache bands follow the local SQLite aggregates.
// All names, daily counts and calendar dates are generated for the demo.
const usageProfiles = [
  { input: 2_000_000, output: 60_000, cache: 0.8 },
  { input: 800_000, output: 40_000, cache: 0.4 },
  { input: 500_000, output: 30_000, cache: 0 },
]

export function mockActivity(period: ActivityPeriod): ActivityReport {
  const now = new Date()
  const count = period === 'all' ? 70 : activityDays[period]
  const rows: UsageRow[] = []
  for (let offset = count - 1; offset >= 0; offset--) {
    const day = localDay(offset, now)
    models.forEach((model, index) => {
      if (offset > 0 && (offset + index) % (index + 4) === 0) return
      const profile = usageProfiles[index]
      const input = Math.round(profile.input * (0.55 + ((offset * 17 + index * 11) % 31) / 25))
      const output = Math.round(profile.output * (0.65 + ((offset * 13 + index * 7) % 19) / 20))
      rows.push({ day, model: model.model_name, input, output, cached: Math.round(input * profile.cache) })
    })
  }
  return {
    since: localDay(count - 1, now),
    until: localDay(0, now),
    rows,
  }
}

export function seedDiaries(now: number): Diary[] {
  const entries = [
    '今天把阅读笔记按主题整理了一遍。\n\n最有用的是先记下原句，再写一句自己的理解。下次可以沿用这个顺序。',
    '傍晚讨论了怎样把一项大任务拆成可检查的小步骤。我们先列出了本周想完成的两件事。',
    '翻看了几天前写下的待办。有两项已经完成，剩下的一项适合排到周末。',
  ]
  return entries.map((content, index) => {
    const date = new Date(now)
    date.setDate(date.getDate() - index * 2)
    date.setHours(12, 0, 0, 0)
    return {
      id: entries.length - index,
      day: localDay(0, date).replaceAll('.', '-'),
      createdAt: date.toISOString(),
      content,
    }
  })
}

export function seedSession(now: number): SessionContext {
  const messages: Pick<SessionContext['messages'][number], 'role' | 'content' | 'attachments'>[] = [
    {
      role: 'user',
      content: '一起把周末的阅读笔记整理一下吧。',
      attachments: [{ type: 'file', mime: 'text/plain' }],
    },
    {
      role: 'muika',
      content: '好。我们先按主题分组，再给每组写一行摘要。\n\n你想从哪一篇开始？',
      attachments: [],
    },
    { role: 'user', content: '先从时间管理那篇开始。', attachments: [] },
    {
      role: 'muika',
      content: '这三条可以做成一张小卡片。先把最能立刻试用的一条放在最前面。',
      attachments: [],
    },
  ]
  return {
    scope: 'demo-session',
    startedAt: new Date(now - 1_800_000).toISOString(),
    before: null,
    summary: '先前约定将阅读资料按主题归档。当前目标是为每个主题留下简短、可回顾的摘要。',
    messages: messages.map((message, index) => ({
      ...message,
      id: index + 1,
      time: new Date(now - (messages.length - index) * 60_000).toISOString(),
    })),
  }
}
