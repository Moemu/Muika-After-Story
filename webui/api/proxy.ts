import { readFile } from 'node:fs/promises'
import { isAbsolute } from 'node:path'
import { z } from 'zod'
import { instanceHeader } from './client.ts'
import { ApiFailure } from './router.ts'

const port = z.number().int().min(1).max(65535)
const ready = z.object({ dashboard_port: port, nonce: z.string().regex(/^[0-9a-f]{32}$/) })
const limit = 1024 * 1024
export const requestHeaders = [instanceHeader, 'If-Match', 'Idempotency-Key'] as const
export const responseHeaders = [instanceHeader, 'ETag', 'Allow', 'Retry-After'] as const

export async function boundedJson(response: Response): Promise<unknown> {
  if (!response.body) throw new ApiFailure(502, 'invalid_upstream', 'Core 没有返回响应正文')
  const reader = response.body.getReader()
  const decoder = new TextDecoder('utf-8', { fatal: true })
  let result = ''
  let size = 0
  try {
    for (;;) {
      const part = await reader.read()
      if (part.done) break
      size += part.value.byteLength
      if (size > limit) {
        await reader.cancel()
        throw new ApiFailure(413, 'payload_too_large', 'Core 返回数据超过上限')
      }
      result += decoder.decode(part.value, { stream: true })
    }
    return JSON.parse(result + decoder.decode())
  } catch (error) {
    if (error instanceof ApiFailure) throw error
    if (error instanceof Error && (error.name === 'AbortError' || error.name === 'TimeoutError'))
      throw new ApiFailure(504, 'timeout', 'Core 响应超时')
    throw new ApiFailure(502, 'invalid_upstream', 'Core 返回了无效 JSON')
  } finally {
    reader.releaseLock()
  }
}

export function createProxy(env = process.env) {
  async function endpoint() {
    if (env.MUIKA_WEBUI_READY_FILE && isAbsolute(env.MUIKA_WEBUI_READY_FILE)) {
      try {
        return ready.parse(JSON.parse(await readFile(env.MUIKA_WEBUI_READY_FILE, 'utf8'))).dashboard_port
      } catch {
        throw new ApiFailure(503, 'unavailable', 'Core 面板正在启动或暂不可用')
      }
    }
    const fixed = port.safeParse(Number(env.MUIKA_WEBUI_IPC_PORT))
    if (!fixed.success) throw new ApiFailure(503, 'unavailable', '尚未配置生产面板端点')
    return fixed.data
  }

  return async (url: URL, method: string, headers: Headers, body: unknown, binary: boolean) => {
    const token = env.MUIKA_WEBUI_IPC_TOKEN
    if (!token) throw new ApiFailure(503, 'unavailable', '尚未配置生产面板凭证')
    const upstream = new URL('http://127.0.0.1:' + await endpoint())
    upstream.pathname = url.pathname
    upstream.search = url.search
    headers.set('Authorization', 'Bearer ' + token)
    if (body !== undefined) headers.set('Content-Type', 'application/json')
    const controller = binary ? new AbortController() : undefined
    const timer = controller && setTimeout(() => controller.abort(), 3000)
    const signal = controller?.signal ?? AbortSignal.timeout(method === 'GET' ? 3000 : 6000)
    try {
      const response = await fetch(upstream, {
        method, headers, body: body === undefined ? undefined : JSON.stringify(body), signal, redirect: 'error',
      })
      if (response.status === 401) {
        await response.body?.cancel()
        throw new ApiFailure(503, 'unavailable', '生产面板内部凭证无效')
      }
      return response
    } catch (error) {
      if (error instanceof ApiFailure) throw error
      if (method !== 'GET') throw new ApiFailure(504, 'outcome_unknown', '结果待核对，请查看原 Core', undefined,
        { receiptId: headers.get('Idempotency-Key') ?? undefined })
      if (signal.aborted) throw new ApiFailure(504, 'timeout', 'Core 查询超时')
      throw new ApiFailure(503, 'unavailable', '生产面板暂不可用')
    } finally {
      clearTimeout(timer)
    }
  }
}
