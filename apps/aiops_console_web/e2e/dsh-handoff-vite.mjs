import { appendFile, mkdir, writeFile } from "node:fs/promises"
import { fileURLToPath } from "node:url"
import { createServer, loadConfigFromFile } from "vite"

const directory = fileURLToPath(new URL("../../../.scratch/dsh-handoff/.state/console-evidence/", import.meta.url))
await mkdir(directory, {recursive: true})
const runId = `${Date.now()}-${process.pid}`
const processFile = `${directory}/vite-${runId}.json`
const apiLog = `${directory}/vite-unhandled-api-${runId}.ndjson`
const loaded = await loadConfigFromFile(
  {command: "serve", mode: "development"},
  fileURLToPath(new URL("../vite.config.ts", import.meta.url)),
)
if (!loaded) throw new Error("Console Vite configuration is unavailable")

const record = {
  owner: "dsh-handoff-console-fixture", pid: process.pid, port: 4319,
  cwd: process.cwd(), command: "node e2e/dsh-handoff-vite.mjs",
  upstream_proxy: false, started_at: new Date().toISOString(),
}
const save = () => writeFile(processFile, JSON.stringify(record, null, 2) + "\n")
const server = await createServer({
  ...loaded.config,
  configFile: false,
  cacheDir: `${directory}/cache/vite`,
  server: {...loaded.config.server, host: "0.0.0.0", port: 4319, strictPort: true, proxy: {}, hmr: false},
  plugins: [...(loaded.config.plugins ?? []), {
    name: "dsh-handoff-fixture-boundary",
    configureServer(vite) {
      vite.middlewares.use((request, response, next) => {
        const path = (request.url ?? "").split("?")[0]
        if (!/^\/(api|auth)(\/|$)/.test(path)) return next()
        void appendFile(apiLog, JSON.stringify({method: request.method, path, at: new Date().toISOString()}) + "\n")
        response.writeHead(501, {"Content-Type": "application/json"})
        response.end(JSON.stringify({error: {code: "fixture_route_missing", message: "Every API request must be intercepted by the isolated browser fixture"}}))
      })
    },
  }],
})

for (const signal of ["SIGINT", "SIGTERM"]) process.once(signal, async () => {
  await server.close()
  Object.assign(record, {stopped_at: new Date().toISOString(), signal})
  await save()
  process.exit(0)
})
await save()
try {
  await server.listen()
  server.printUrls()
} catch (error) {
  Object.assign(record, {stopped_at: new Date().toISOString(), failed: String(error)})
  await save()
  await server.close()
  throw error
}
