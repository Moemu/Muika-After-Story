import { createHmac, randomBytes, scrypt, timingSafeEqual } from 'node:crypto'
import { linkSync, mkdirSync, readFileSync, renameSync, rmSync, writeFileSync } from 'node:fs'
import type { IncomingMessage } from 'node:http'
import { isIP } from 'node:net'
import { dirname } from 'node:path'
import { promisify } from 'node:util'
import { fileURLToPath } from 'node:url'
import { RequestError } from './backend.ts'
import type { AuthStatus } from './shared.ts'

const derive = promisify(scrypt) as (
  password: string,
  salt: Buffer,
  length: number,
  options: { N: number; r: number; p: number; maxmem: number },
) => Promise<Buffer>
const passwordFile = fileURLToPath(new URL('../data/webui/webui-admin.hash', import.meta.url))
const lifetime = 3600_000
const loginWindow = 60_000
const loginLimit = 5
const hash = (password: string, salt: Buffer) =>
  derive(password, salt, 64, { N: 2 ** 17, r: 8, p: 1, maxmem: 160 * 1024 ** 2 })

type Credential = { record: string; temporary: boolean }
type Session = { id: string; credential: Credential; expires: number }
type Attempt = { count: number; until: number; busy: boolean }

function readPasswordFile() {
  try {
    const record = readFileSync(passwordFile, 'utf8').trim()
    if (!/^[0-9a-f]{32}:[0-9a-f]{128}$/.test(record)) throw new Error('WebUI 密码文件格式无效')
    return record
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === 'ENOENT') return undefined
    throw error
  }
}

async function makeRecord(password: string) {
  const salt = randomBytes(16)
  return salt.toString('hex') + ':' + (await hash(password, salt)).toString('hex')
}
async function matchesPassword(record: string, password: string) {
  const [salt, digest] = record.split(':')
  const actual = await hash(password, Buffer.from(salt, 'hex'))
  return timingSafeEqual(actual, Buffer.from(digest, 'hex'))
}

function savePassword(record: string, initialize: boolean) {
  mkdirSync(dirname(passwordFile), { recursive: true, mode: 0o700 })
  const temporary = passwordFile + '.' + randomBytes(8).toString('hex')
  writeFileSync(temporary, record + '\n', { mode: 0o600, flag: 'wx' })
  try {
    // Publish the initial record only if another WebUI process has not set a password.
    if (initialize) linkSync(temporary, passwordFile)
    else renameSync(temporary, passwordFile)
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === 'EEXIST')
      throw new RequestError(409, '密码已更新，请重新登录')
    throw error
  } finally {
    rmSync(temporary, { force: true })
  }
}

export async function createAuth(port: number, trustedProxyHost?: string) {
  const signingKey = randomBytes(32)
  const cookieName = 'muika_session_' + port
  const sign = (id: string) => createHmac('sha256', signingKey).update(id).digest()
  const sessions = new Map<string, Session>()
  const attempts = new Map<string, Attempt>()
  let temporaryRecord: string | undefined
  if (!readPasswordFile()) {
    const password = randomBytes(12).toString('hex') + 'a1'
    temporaryRecord = await makeRecord(password)
    console.log('[WebUI] 首次登录临时密码：' + password)
  }

  function credential() {
    const record = readPasswordFile()
    if (record) {
      temporaryRecord = undefined
      return { record, temporary: false }
    }
    if (temporaryRecord) return { record: temporaryRecord, temporary: true }
    throw new RequestError(503, 'WebUI 密码文件已移除，请重启面板')
  }

  function currentSession(req: IncomingMessage) {
    const token = req.headers.cookie?.split(';').map((part) => part.trim())
      .find((part) => part.startsWith(cookieName + '='))?.slice(cookieName.length + 1) ?? ''
    const verified = /^([0-9a-f]{64})\.([0-9a-f]{64})$/.exec(token)
    if (!verified || !timingSafeEqual(sign(verified[1]), Buffer.from(verified[2], 'hex'))) return undefined
    const session = sessions.get(verified[1])
    if (!session) return undefined
    if (session.expires <= Date.now() || session.credential.record !== credential().record) {
      sessions.delete(session.id)
      return undefined
    }
    return session
  }

  function clientIp(req: IncomingMessage) {
    const peer = req.socket.remoteAddress?.replace(/^::ffff:/, '') ?? ''
    const forwarded = req.headers['x-forwarded-for']
    if (trustedProxyHost && req.headers.host === trustedProxyHost && (peer === '127.0.0.1' || peer === '::1')) {
      const address = (Array.isArray(forwarded) ? forwarded.at(-1) : forwarded)?.split(',').at(-1)?.trim()
      if (address && isIP(address)) return address.replace(/^::ffff:/, '')
    }
    return peer
  }

  async function verifyPassword(req: IncomingMessage, expected: Credential, password: string) {
    const now = Date.now()
    for (const [ip, attempt] of attempts) if (!attempt.busy && attempt.until <= now) attempts.delete(ip)
    const ip = clientIp(req)
    const attempt = attempts.get(ip) ?? { count: 0, until: now + loginWindow, busy: false }
    if (attempt.busy || attempt.count >= loginLimit) throw new RequestError(429, '登录尝试过于频繁，请稍后重试')
    attempt.count++
    attempt.busy = true
    attempts.set(ip, attempt)
    try {
      if (!(await matchesPassword(expected.record, password)))
        throw new RequestError(401, '管理员密码不正确')
      if (expected.record !== credential().record)
        throw new RequestError(409, '密码已更新，请重新登录')
      attempts.delete(ip)
    } finally {
      attempt.busy = false
    }
  }

  function cookie(token: string, maxAge: number, secure: boolean) {
    return `${cookieName}=${token}; HttpOnly; SameSite=Strict; Path=/; Max-Age=${maxAge}${secure ? '; Secure' : ''}`
  }

  function issue(value: Credential, secure: boolean) {
    const now = Date.now()
    for (const [id, session] of sessions) if (session.expires <= now) sessions.delete(id)
    const id = randomBytes(32).toString('hex')
    sessions.set(id, { id, credential: value, expires: now + lifetime })
    const status: AuthStatus = { status: value.temporary ? 'change-password' : 'authenticated' }
    return { status, cookie: cookie(id + '.' + sign(id).toString('hex'), lifetime / 1000, secure) }
  }

  return {
    status(req: IncomingMessage): AuthStatus {
      const session = currentSession(req)
      return { status: !session ? 'signed-out' : session.credential.temporary ? 'change-password' : 'authenticated' }
    },
    async login(req: IncomingMessage, password: string, secure: boolean) {
      const expected = credential()
      await verifyPassword(req, expected, password)
      const previous = currentSession(req)
      if (previous) sessions.delete(previous.id)
      return issue(expected, secure)
    },
    async changePassword(req: IncomingMessage, password: string, currentPassword: string, secure: boolean) {
      const session = currentSession(req)
      if (!session) throw new RequestError(401, '请登录 WebUI')
      if ([...password].length < 8 || !/[a-z]/i.test(password) || !/[0-9]/.test(password))
        throw new RequestError(400, '密码至少需要 8 个字符，并包含字母和数字')
      if (session.credential.temporary) {
        if (await matchesPassword(session.credential.record, password))
          throw new RequestError(400, '请设置与临时密码不同的密码')
      } else {
        try {
          await verifyPassword(req, session.credential, currentPassword)
        } catch (error) {
          if (error instanceof RequestError && error.status === 401)
            throw new RequestError(400, '当前密码不正确')
          throw error
        }
      }
      const record = await makeRecord(password)
      if (currentSession(req) !== session) throw new RequestError(409, '密码已更新或会话已过期，请重新登录')
      savePassword(record, session.credential.temporary)
      temporaryRecord = undefined
      sessions.clear()
      return issue({ record, temporary: false }, secure)
    },
    logout(req: IncomingMessage, secure: boolean) {
      const session = currentSession(req)
      if (session) sessions.delete(session.id)
      return cookie('', 0, secure)
    },
  }
}
