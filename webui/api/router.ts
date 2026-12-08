import { z } from 'zod'
import specification from './openapi.json' with { type: 'json' }
import type { components, operations } from './schema.d.ts'

type Parameter = { name: string; in: 'path' | 'query' | 'header'; required: boolean; schema: { type?: string; format?: string; anyOf?: { type?: string }[] } }
type Content = Record<string, { schema: object }>
type Metadata = {
  operationId: keyof operations
  parameters: Parameter[]
  requestBody?: { content: Content }
  responses: Record<string, { content?: Content }>
}

const schemas = specification.components.schemas
type ErrorView = components['schemas']['ErrorView']
const errorCodes = specification['x-error-codes'] as Partial<Record<number, ErrorView['code']>>

export function errorCodeForStatus(status: number) {
  return errorCodes[status] ?? 'internal_error'
}
const matches = Object.entries(specification.paths).flatMap(([path, methods]) => {
  const pattern = path.replace(/[.*+?^$()|[\]\\]/g, '\\$&').replace(/\{(\w+)\}/g, '(?<$1>[^/]+)')
  const matcher = new RegExp('^' + pattern + '$')
  return Object.entries(methods).map(([method, operation]) => ({
    method: method.toUpperCase(), matcher, operation: operation as Metadata,
  }))
})

const validators = new WeakMap<object, z.ZodType>()
function validator(schema: object) {
  const existing = validators.get(schema)
  if (existing) return existing
  const root = JSON.parse(JSON.stringify({ ...schema, $defs: schemas })
    .replaceAll('#/components/schemas/', '#/$defs/')) as Parameters<typeof z.fromJSONSchema>[0]
  const compiled = z.fromJSONSchema(root)
  validators.set(schema, compiled)
  return compiled
}

export class ApiFailure extends Error {
  readonly status: number
  readonly body: ErrorView
  readonly headers: Headers
  constructor(status: number, code: ErrorView['code'], message: string, headers = new Headers(),
              detail?: Partial<Pick<ErrorView, 'fieldErrors' | 'receiptId'>>) {
    super(message)
    this.status = status
    this.body = { code, message, ...detail }
    this.headers = headers
  }
}

export function matchOperation(method: string, path: string) {
  const allowed = new Set<string>()
  for (const route of matches) {
    const match = route.matcher.exec(path)
    if (!match) continue
    if (method !== route.method) {
      allowed.add(route.method)
      continue
    }
    return { ...route.operation, path: match.groups ?? {} }
  }
  if (allowed.size) throw new ApiFailure(405, 'method_not_allowed', '此资源不支持该方法',
    new Headers({ Allow: [...allowed].sort().join(', ') }))
  throw new ApiFailure(404, 'not_found', '接口不存在')
}

export function decodeParameters(route: Metadata & { path: Record<string, string> }, search: URLSearchParams) {
  const rawQuery = Object.fromEntries(search)
  const parameters = { path: {} as Record<string, string | number>, query: {} as Record<string, string | number> }
  if (Object.keys(rawQuery).length !== search.size) throw new ApiFailure(400, 'invalid_request', '查询参数重复')
  const known = new Set(route.parameters.filter(parameter => parameter.in === 'query').map(parameter => parameter.name))
  if (Object.keys(rawQuery).some(key => !known.has(key)))
    throw new ApiFailure(422, 'invalid_fields', '请求包含未知查询参数')
  for (const parameter of route.parameters) {
    if (parameter.in === 'header') continue
    let value: string | undefined
    try {
      value = parameter.in === 'path' ? decodeURIComponent(route.path[parameter.name]) : rawQuery[parameter.name]
    } catch {
      throw new ApiFailure(400, 'invalid_request', '路径参数编码无效')
    }
    if (value === undefined && !parameter.required) continue
    const types = parameter.schema.anyOf ?? [parameter.schema]
    const numeric = types.some(schema => schema.type === 'integer' || schema.type === 'number')
    const converted = numeric && value && /^-?\d+(?:\.\d+)?$/.test(value) ? Number(value) : value
    const parsed = validator(parameter.schema).safeParse(converted)
    if (!parsed.success) throw new ApiFailure(422, 'invalid_fields', '请求字段无效', undefined, {
      fieldErrors: [{ path: '/' + parameter.name, message: parsed.error.issues[0].message }],
    })
    if (converted !== undefined) parameters[parameter.in][parameter.name] = converted
  }
  return parameters
}

export function decodeBody(route: Metadata, body: unknown) {
  const schema = route.requestBody?.content['application/json']?.schema
  if (!schema) return undefined
  const parsed = validator(schema).safeParse(body)
  if (parsed.success) return body
  throw new ApiFailure(422, 'invalid_fields', '请求字段无效', undefined, {
    fieldErrors: parsed.error.issues.map(issue => ({
      path: '/' + issue.path.map(part => String(part).replaceAll('~', '~0').replaceAll('/', '~1')).join('/'),
      message: issue.message,
    })),
  })
}

export function decodeResponse(route: Metadata, status: number, body: unknown) {
  const schema = route.responses[String(status)]?.content?.['application/json']?.schema
  if (!schema) throw new ApiFailure(502, 'invalid_upstream', '返回的响应状态不符合契约')
  const result = validator(schema).safeParse(body)
  if (!result.success) throw new ApiFailure(502, 'invalid_upstream', '返回的数据不符合契约')
  return result.data
}
