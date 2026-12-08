import type { components, paths } from './schema.d.ts'

export type Method = 'get' | 'post' | 'put' | 'patch' | 'delete'
export type Target<M extends Method> = { [P in keyof paths]: paths[P][M] extends NonNullable<paths[P][M]> ? P : never }[keyof paths]
type Route<M extends Method, P extends Target<M>> = NonNullable<paths[P][M]>
type Json<T> = T extends { content: { 'application/json': infer Body } } ? Body : undefined
type ResponseBody<T> = T extends { responses: infer R } ? Json<R[Extract<keyof R, 200 | 201 | 202 | 204>]> : never
type Params<T, K extends 'path' | 'query'> = T extends { parameters: infer P } ? K extends keyof P ? P[K] : never : never
type Body<T> = T extends { requestBody: infer B } ? Json<B> : never
export type ApiModel<Name extends keyof components['schemas']> = components['schemas'][Name]
export const instanceHeader = 'X-Panel-Core-Instance'

export type ApiResult<T> = { data: T; etag: string | null; instance: string | null }

export class RequestError extends Error {
  readonly status: number
  readonly code: ApiModel<'ErrorView'>['code'] | undefined
  readonly receiptId: string | null
  readonly fields: ApiModel<'ErrorView'>['fieldErrors']
  constructor(status: number, message: string, details?: Partial<ApiModel<'ErrorView'>>) {
    super(message)
    this.status = status
    this.code = details?.code
    this.receiptId = details?.receiptId ?? null
    this.fields = details?.fieldErrors ?? null
  }
}

export type ApiOptions<M extends Method, P extends Target<M>> = {
    path?: Params<Route<M, P>, 'path'>
    query?: Params<Route<M, P>, 'query'>
    body?: Body<Route<M, P>>
    version?: string
    key?: string
    instance?: string
  }

export async function requestApi<M extends Method, P extends Target<M>>(
  method: M, route: P, options: ApiOptions<M, P> = {},
): Promise<ApiResult<ResponseBody<Route<M, P>>>> {
  const params = Object.entries(options.path ?? {})
  let path: string = route
  for (const [key, value] of params) path = path.replace('{' + key + '}', encodeURIComponent(String(value)))
  const search = new URLSearchParams()
  for (const [key, value] of Object.entries(options.query ?? {}))
    if (value !== undefined && value !== null) search.set(key, String(value))
  const headers = new Headers()
  if (options.body !== undefined) headers.set('Content-Type', 'application/json')
  if (options.instance) headers.set(instanceHeader, options.instance)
  if (options.version) headers.set('If-Match', options.version)
  if (options.key) headers.set('Idempotency-Key', options.key)
  const response = await fetch(path + (search.size ? '?' + search.toString() : ''), {
    method: method.toUpperCase(), headers,
    body: options.body === undefined ? undefined : JSON.stringify(options.body),
    signal: AbortSignal.timeout(12000),
  })
  const type = response.headers.get('Content-Type') ?? ''
  const data = type.includes('application/json') ? await response.json() : undefined
  if (!response.ok) throw new RequestError(response.status, data?.message ?? '请求失败', data)
  return {
    data, etag: response.headers.get('ETag'),
    instance: response.headers.get(instanceHeader),
  }
}
