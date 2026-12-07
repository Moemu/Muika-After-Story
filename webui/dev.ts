import { createServer } from 'vite'
import { openBackend } from './backend.ts'
import { startServer } from './server.ts'

const host = '127.0.0.1'
const port = Number(process.env.MUIKA_WEBUI_DEV_PORT || 5173)
const mode = process.argv[2] ?? 'prod'
const apiPort = Number(process.env.MUIKA_MOCK_PORT || 4198)
const closeApi = await startServer(await openBackend(mode), apiPort, [
  `http://${host}:${port}`,
  `http://localhost:${port}`,
])

try {
  const vite = await createServer({
    server: {
      host,
      port,
      strictPort: true,
      proxy: { '^/api/(auth|v1)(/|$)': { target: `http://${host}:${apiPort}`, changeOrigin: true } },
    },
  })
  await vite.listen()
  vite.printUrls()
  console.log(`WebUI API (${mode}) · http://${host}:${apiPort}`)
  for (const signal of ['SIGINT', 'SIGTERM']) {
    process.once(signal, async () => {
      await Promise.all([vite.close(), closeApi()])
      process.exit(0)
    })
  }
} catch (error) {
  await closeApi()
  throw error
}
