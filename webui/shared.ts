import { z } from 'zod'
import type { ApiModel } from './api/client.ts'

export type AuthStatus = { status: 'signed-out' | 'change-password' | 'authenticated' }
export type PersonaTemplate = ApiModel<'PersonaTemplate'>
export type PersonaCatalog = ApiModel<'TemplateCatalog'>
export type TemplateSelection = { target: string; slot: 'persona' | 'agent'; name: string }
export type MarketAction = ApiModel<'MarketOperationRequest'> & { target: string }
export type MarketCatalog = Omit<ApiModel<'MarketCatalog'>, 'installed'>
export type MarketState = Pick<ApiModel<'MarketCatalog'>, 'target' | 'installed'> & {
  operation: ApiModel<'MarketOperationRequest'> & { status: 'running' | 'succeeded' | 'failed'; message: string } | null
}
export type Settings = ApiModel<'SettingsView'>['effective']
export type Model = Omit<ApiModel<'ModelView'>, 'id' | 'hasSecret'>
export type DiaryEntry = ApiModel<'DiaryEntry'>
export type Diary = ApiModel<'DiaryView'>
export type UsageRow = ApiModel<'UsageRow'>
export type ActivityReport = ApiModel<'UsageReport'>
export type LiveStatus = ApiModel<'CoreStatusView'>
export type SessionContext = ApiModel<'SessionPage'>
export type Connections = ApiModel<'ConnectionsView'>
export type InnerState = ApiModel<'InnerStateView'>
export type Runtime = ApiModel<'RuntimeView'>

export const providers = ['openai', 'anthropic', 'ollama', 'gemini', 'dashscope'] as const

export const newModel = (): Model => ({
  name: '',
  provider: 'openai',
  model_name: '',
  api_host: '',
  max_tokens: 4096,
  context_window: 131072,
  temperature: 0.75,
  top_p: 0.95,
  top_k: 3,
  frequency_penalty: null,
  presence_penalty: null,
  repetition_penalty: null,
  stream: false,
  multimodal: false,
  online_search: false,
  retry_attempts: 3,
  congestion_retry_attempts: 10,
  stream_fallback_on_timeout: true,
  content_security: false,
  request_timeout_seconds: 90,
  input_price: null,
  output_price: null,
  cached_price: null,
  enable_thinking: null,
})
export type PluginValue = string | number | boolean
export interface PluginField {
  key: string
  kind: 'text' | 'password' | 'number' | 'select' | 'check'
  value: PluginValue
  options?: string[]
}
export interface PluginMeta {
  id: string
  name: string
  description: string
  usage: string
  homepage: string
  builtin: boolean
  enabledByDefault?: boolean
  fields: PluginField[]
}
export type ConfigAction =
  | { type: 'model'; id: string; value: Model; secret?: string; clearSecret?: boolean }
  | { type: 'current' | 'default' | 'delete-model'; id: string }
  | { type: 'settings'; value: Partial<Settings> }
  | { type: 'extension'; id: string; enabled: boolean; values: Record<string, PluginValue>; secrets?: Record<string, string> }
  | { type: 'review'; id: string; decision: 'approved' | 'denied' }

export const defaults: Settings = {
  player_timezone: 'Asia/Shanghai',
  enable_agent: true,
  agent_model: '',
  session_summarize_model: '',
  heartbeat_intensity: 'off',
  enable_auto_reflection: true,
  action_permission: 'write',
  code_review_mode: 'auto',
  code_review_model: '',
  fs_allowed_paths: [],
  plugin_import_blacklist: ['subprocess', 'socket', 'ctypes', 'multiprocessing', 'shutil'],
  load_user_skills: false,
  enable_plugin_hot_reload: false,
  proxy: '',
  log_level: 'INFO',
  mas_log_only: false,
  data_dir: './data',
  plugins_dir: 'plugins',
  scratch_retention_days: 3,
  self_mod_backup_dir: './data/self_modifications',
  self_change_awareness_enabled: true,
  self_change_settle_seconds: 60,
  self_change_min_interval_seconds: 300,
  self_change_max_defer_seconds: 86400,
}
export type Entry<T> = T & { id: string; hasSecret: boolean }
export type Extension = {
  id: string
  enabled: boolean
  values: Record<string, PluginValue>
  secretFields: string[]
}
export type Task = {
  id: string
  name: string
  status: 'completed' | 'pending' | 'approved' | 'denied'
  kind: '工作区审查' | '日记整理'
  time: string
}
export interface Config {
  models: Entry<Model>[]
  current: string
  defaultModel: string
  settings: Settings
  pendingSettings: Partial<Settings>
  extensions: Extension[]
  tasks: Task[] | null
}
export function initialConfig(): Config {
  return {
    models: [],
    current: '',
    defaultModel: '',
    settings: { ...defaults },
    pendingSettings: {},
    extensions: [],
    tasks: [],
  }
}
