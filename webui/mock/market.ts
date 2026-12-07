import { RequestError } from '../backend.ts'
import type { MarketAction, MarketCatalog, MarketState, PluginMeta } from '../shared.ts'

export function createMockMarket() {
  const target = 'demo-workstation'
  const catalog: MarketCatalog = {
    target,
    entries: [
      {
        id: 'demo/activity-report',
        repository: 'demo/activity-report',
        kind: 'plugin',
        description: '生成当日活动和用量摘要。',
        source: 'release',
        branch: null,
        entry: null,
        withdrawn: null,
      },
      {
        id: 'demo/reading-notes',
        repository: 'demo/reading-notes',
        kind: 'plugin',
        description: '整理会话中的阅读笔记。',
        source: 'branch',
        branch: 'main',
        entry: 'reading_notes.py',
        withdrawn: null,
      },
      {
        id: 'demo/persona',
        repository: 'demo/persona',
        kind: 'template',
        description: '适合日常阅读讨论的人格模板。',
        source: 'branch',
        branch: 'main',
        entry: 'reading.md.jinja2',
        withdrawn: null,
      },
      {
        id: 'demo/legacy-report',
        repository: 'demo/legacy-report',
        kind: 'plugin',
        description: '旧版活动报告插件。',
        source: 'release',
        branch: null,
        entry: null,
        withdrawn: '请使用活动报告插件。',
      },
    ],
  }
  const state: MarketState = {
    target,
    operation: null,
    installed: [
      {
        id: 'demo/activity-report',
        repository: 'demo/activity-report',
        ref: 'v1.0.0',
        sha: 'a'.repeat(40),
        filename: 'demo__activity-report',
        status: 'loaded',
        withdrawn: null,
      },
    ],
  }
  let timer: ReturnType<typeof setTimeout> | undefined

  return {
    marketPlugins(): PluginMeta[] {
      return state.installed.filter((item) => item.status !== 'missing').map((item) => ({
        id: item.id,
        name: item.id.split('/')[1],
        description: catalog.entries.find((entry) => entry.id === item.id)?.description ?? '',
        usage: '',
        homepage: 'https://github.com/' + item.repository,
        builtin: false,
        enabledByDefault: item.status === 'loaded',
        fields: [],
      }))
    },
    async marketCatalog() {
      return catalog
    },
    async marketState() {
      return state
    },
    async marketAction({ id, action, target: selected }: MarketAction): Promise<MarketState> {
      if (selected !== target) throw new RequestError(409, '活动 Core 已切换，请刷新插件市场。')
      if (state.operation?.status === 'running')
        throw new RequestError(409, 'Core 正在处理插件操作，请等待完成。')
      const previous = state.installed.find((item) => item.id === id)
      if (action === 'install' && previous) throw new RequestError(409, '此插件已安装。')
      state.operation = { id, action, status: 'running', message: '' }
      timer = setTimeout(() => {
        const entry = catalog.entries.find((item) => item.id === id)
        if (action !== 'install' && !previous) {
          state.operation = { id, action, status: 'failed', message: '此插件尚未安装。' }
          return
        }
        const remaining = state.installed.filter((item) => item.id !== id)
        if (action === 'remove') {
          state.installed = remaining
          state.operation = { id, action, status: 'succeeded', message: id + ' 已卸载。配置和数据已保留。' }
          return
        }
        if (!entry || entry.kind !== 'plugin' || entry.withdrawn) {
          state.operation = { id, action, status: 'failed', message: '该条目当前不可安装。' }
          return
        }
        state.installed = [
          ...remaining,
          {
            id,
            repository: entry.repository,
            ref: entry.branch ?? (action === 'update' ? 'v1.1.0' : 'v1.0.0'),
            sha: (action === 'update' ? 'b' : 'a').repeat(40),
            filename: id.replace('/', '__'),
            status: 'loaded',
            withdrawn: null,
          },
        ]
        state.operation = { id, action, status: 'succeeded', message: id + ' 已加载。' }
      }, 650).unref()
      return state
    },
    closeMarket() {
      clearTimeout(timer)
    },
  }
}
