import { createProxy } from './api/proxy.ts'

import type { ApiModel } from './api/client.ts'
export type ActivityPeriod = NonNullable<ApiModel<'UsageQuery'>['period']>
export class RequestError extends Error {
  readonly status: number
  constructor(status: number, message: string) {
    super(message)
    this.status = status
  }
}

export async function openBackend(mode = 'prod') {
  if (mode === 'mock') {
    const { createMockBackend } = await import('./mock/backend.ts')
    const { createMockApi } = await import('./api/mock.ts')
    const data = createMockBackend()
    return { mock: createMockApi(data), close: data.close }
  }
  if (mode === 'prod') return { proxy: createProxy(), close: async () => {} }
  throw new Error('未知的 WebUI 后端：' + mode)
}

export type PanelBackend = Awaited<ReturnType<typeof openBackend>>

export function localDay(offset: number, now = new Date()) {
  const day = new Date(now)
  day.setDate(day.getDate() - offset)
  return [
    day.getFullYear(),
    String(day.getMonth() + 1).padStart(2, '0'),
    String(day.getDate()).padStart(2, '0'),
  ].join('.')
}

export const activityDays = { today: 1, week: 7, month: 30 } as const
