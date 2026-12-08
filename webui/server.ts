import http from 'node:http'
import { isIP } from 'node:net'
import { existsSync, readFileSync, statSync } from 'node:fs'
import { basename, dirname, extname, join, resolve, sep } from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'
import { Readable } from 'node:stream'
import { pipeline } from 'node:stream/promises'
import { createAuth } from './auth.ts'
import { z } from 'zod'
import { openBackend, RequestError, type PanelBackend } from './backend.ts'
import { instanceHeader } from './api/client.ts'
import { ApiFailure, decodeBody, decodeParameters, decodeResponse, errorCodeForStatus, matchOperation } from './api/router.ts'
import { boundedJson, requestHeaders, responseHeaders } from './api/proxy.ts'

const root = dirname(fileURLToPath(import.meta.url))

async function json(req: http.IncomingMessage, origin: string, writeOrigins: string[]) {
  if (
    (req.headers.origin !== origin && !writeOrigins.includes(req.headers.origin ?? '')) ||
    req.headers['content-type']?.split(';')[0] !== 'application/json'
  )
    throw new RequestError(403, '此操作需要来自面板的同源请求')
  let size = 0
  const chunks: Buffer[] = []
  for await (const chunk of req) {
    size += chunk.length
    if (size > 65536) throw new RequestError(413, '提交内容过长')
    chunks.push(chunk)
  }
  try {
    return JSON.parse(Buffer.concat(chunks).toString()) as unknown
  } catch {
    throw new RequestError(400, '无法读取请求')
  }
}
export async function startServer(backend: PanelBackend, port: number, writeOrigins: string[] = []) {
  const publicOrigin = process.env.MUIKA_WEBUI_PUBLIC_ORIGIN
    ? new URL(process.env.MUIKA_WEBUI_PUBLIC_ORIGIN)
    : undefined
  if (publicOrigin && !['http:', 'https:'].includes(publicOrigin.protocol))
    throw new Error('WebUI 的外部访问地址须使用 HTTP 或 HTTPS')
  const bind = process.env.MUIKA_WEBUI_BIND || '127.0.0.1'
  const localHosts = new Set([`127.0.0.1:${port}`, `localhost:${port}`, `[::1]:${port}`])
  const allowExternalIp = !['127.0.0.1', 'localhost', '::1'].includes(bind)
  const auth = await createAuth(port, publicOrigin?.host)

  function requestOrigin(host: string) {
    if (host && host === publicOrigin?.host) return publicOrigin.origin
    if (localHosts.has(host)) return new URL('http://' + host).origin
    if (allowExternalIp && /^(?:[\d.]+|\[[a-f0-9:]+\])(?::\d+)?$/i.test(host)) {
      const direct = URL.parse('http://' + host)
      if (direct && isIP(direct.hostname.replace(/^\[|\]$/g, ''))) return direct.origin
    }
    throw new RequestError(403, '面板访问地址无效')
  }

  const server = http.createServer(async (req, res) => {
    const versioned = req.url?.startsWith('/api/v1/') === true
    const expected = req.headers[instanceHeader.toLowerCase()]
    const instance = typeof expected === 'string' && /^[0-9a-f]{32}$/.test(expected) ? expected : undefined
    const reply = (status: number, data: unknown) => {
      res.writeHead(status, {
        'Content-Type': 'application/json; charset=utf-8',
        'Cache-Control': 'no-store',
        'X-Content-Type-Options': 'nosniff',
      })
      res.end(JSON.stringify(data))
    }
    try {
      const origin = requestOrigin(req.headers.host?.toLowerCase() ?? '')
      const secure = origin.startsWith('https:')
      const url = new URL(req.url || '/', origin)
      const { pathname: path, searchParams } = url
      if (req.method === 'GET' && path === '/api/auth/session') return reply(200, auth.status(req))
      if (req.method === 'POST' && path === '/api/auth/login') {
        const { password } = z
          .object({ password: z.string().min(1).max(1024) })
          .parse(await json(req, origin, writeOrigins))
        const session = await auth.login(req, password, secure)
        res.setHeader('Set-Cookie', session.cookie)
        return reply(200, session.status)
      }
      if (req.method === 'POST' && path === '/api/auth/logout') {
        await json(req, origin, writeOrigins)
        res.setHeader('Set-Cookie', auth.logout(req, secure))
        return reply(200, { status: 'signed-out' })
      }
      if (path.startsWith('/api/')) {
        const { status } = auth.status(req)
        if (status === 'signed-out') throw new RequestError(401, '请登录 WebUI')
        if (req.method === 'POST' && path === '/api/auth/password') {
          const { password, currentPassword } = z
            .object({ password: z.string().max(1024), currentPassword: z.string().max(1024).default('') })
            .parse(await json(req, origin, writeOrigins))
          const session = await auth.changePassword(req, password, currentPassword, secure)
          res.setHeader('Set-Cookie', session.cookie)
          return reply(200, session.status)
        }
        if (status === 'change-password') throw new RequestError(403, '请先设置管理员密码')
      }
      if (versioned) {
        const method = req.method ?? 'GET'
        const route = matchOperation(method, path)
        if (method !== 'GET' && req.headers.origin !== origin && !writeOrigins.includes(req.headers.origin ?? ''))
          throw new ApiFailure(403, 'forbidden', '此操作需要来自面板的同源请求')
        const parameters = decodeParameters(route, searchParams)
        if (!route.requestBody && (req.headers['transfer-encoding'] || Number(req.headers['content-length']) > 0))
          throw new ApiFailure(400, 'invalid_request', '此操作不接收请求正文')
        if (route.requestBody && req.headers['content-type']?.split(';')[0] !== 'application/json')
          throw new ApiFailure(400, 'invalid_request', '请求需使用 JSON')
        const body = route.requestBody ? decodeBody(route, await json(req, origin, writeOrigins)) : undefined
        const headers = new Headers()
        for (const name of requestHeaders) {
          const value = req.headers[name.toLowerCase()]
          if (typeof value === 'string') headers.set(name, value)
        }
        if (backend.proxy) {
          const binary = route.responses['200']?.content?.['application/octet-stream'] !== undefined
          const upstream = await backend.proxy(url, method, headers, body, binary)
          for (const name of responseHeaders) {
            const value = upstream.headers.get(name)
            if (value !== null) res.setHeader(name, value)
          }
          if (upstream.status === 204 && route.responses['204']) {
            res.writeHead(204)
            return res.end()
          }
          if (binary && upstream.status === 200 && upstream.body) {
            res.writeHead(200, {
              'Content-Type': 'application/octet-stream', 'X-Content-Type-Options': 'nosniff',
              'Content-Disposition': upstream.headers.get('Content-Disposition') ?? 'attachment', 'Cache-Control': 'no-store',
            })
            await pipeline(Readable.fromWeb(upstream.body as import('node:stream/web').ReadableStream), res)
            return
          }
          const payload = await boundedJson(upstream)
          return reply(upstream.status, decodeResponse(route, upstream.status, payload))
        }
        const mock = await backend.mock!(route.operationId, parameters.path, parameters.query, body, headers)
        const response = new Headers(mock.headers)
        response.forEach((value, name) => res.setHeader(name, value))
        if (instance) res.setHeader(instanceHeader, instance)
        const status = mock.status ?? 200
        if (status === 204) {
          res.writeHead(204)
          return res.end()
        }
        if (mock.stream?.body) {
          res.writeHead(200, {'Content-Type': 'application/octet-stream',
            'Content-Disposition': mock.stream.headers.get('Content-Disposition') ?? 'attachment',
            'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'})
          await pipeline(Readable.fromWeb(mock.stream.body as import('node:stream/web').ReadableStream), res)
          return
        }
        return reply(status, decodeResponse(route, status, mock.data))
      }
      if (req.method !== 'GET' || path.startsWith('/api/')) throw new RequestError(404, '接口不存在')
      const dist = join(root, 'dist')
      const target = resolve(dist, '.' + decodeURIComponent(path === '/' ? '/index.html' : path))
      if (!target.startsWith(dist + sep) || !existsSync(target) || !statSync(target).isFile())
        throw new RequestError(404, '页面不存在，请先构建前端')
      const types: Record<string, string> = {
        '.html': 'text/html; charset=utf-8',
        '.js': 'text/javascript',
        '.css': 'text/css',
        '.woff2': 'font/woff2',
        '.webp': 'image/webp',
        '.svg': 'image/svg+xml',
      }
      res.writeHead(200, {
        'Content-Type': types[extname(target)] || 'application/octet-stream',
        'X-Content-Type-Options': 'nosniff',
        'Content-Security-Policy':
          "default-src 'self'; style-src 'self' 'unsafe-inline'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'",
        'Cache-Control':
          basename(target) === 'index.html' ? 'no-cache' : 'public, max-age=31536000, immutable',
      })
      res.end(readFileSync(target))
    } catch (error) {
      if (res.headersSent) {
        res.destroy()
        return
      }
      if (error instanceof ApiFailure) {
        error.headers.forEach((value, name) => res.setHeader(name, value))
        return reply(error.status, error.body)
      }
      if (versioned) {
        const status = error instanceof RequestError ? error.status : error instanceof z.ZodError ? 422 : 500
        const message = error instanceof RequestError ? error.message : '暂时无法执行操作'
        return reply(status, { code: errorCodeForStatus(status), message })
      }
      reply(error instanceof RequestError ? error.status : error instanceof z.ZodError ? 400 : 500, {
        message:
          error instanceof z.ZodError
            ? error.issues.map((i) => i.path.slice(1).join('.') + ' ' + i.message).join('，')
            : error instanceof RequestError
              ? error.message
              : '保存或读取失败，请查看面板终端',
      })
      if (!(error instanceof RequestError || error instanceof z.ZodError)) console.error(error)
    }
  })

  try {
    await new Promise<void>((resolve, reject) => {
      server.once('error', reject)
      server.listen(port, bind, () => {
        server.off('error', reject)
        resolve()
      })
    })
  } catch (error) {
    await backend.close()
    throw error
  }
  return async () => {
    const closed = new Promise<void>((resolve, reject) => {
      server.close((error) => (error ? reject(error) : resolve()))
    })
    await Promise.all([closed, backend.close()])
  }
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  const mode = process.argv[2] ?? process.env.MUIKA_WEBUI_BACKEND ?? 'prod'
  const port = Number(process.env.MUIKA_WEBUI_PORT || 4197)
  const close = await startServer(await openBackend(mode), port)
  console.log(`Muika WebUI (${mode}) · http://127.0.0.1:${port}`)
  let closing = false
  function shutdown() {
    if (closing) return
    closing = true
    close().finally(() => process.exit(0))
  }
  for (const signal of ['SIGINT', 'SIGTERM']) process.once(signal, shutdown)
  if (process.env.MUIKA_WEBUI_MANAGED === '1') {
    process.stdin.once('end', shutdown)
    process.stdin.resume()
  }
}
