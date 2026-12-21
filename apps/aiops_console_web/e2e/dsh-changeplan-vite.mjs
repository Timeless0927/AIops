import { appendFile, mkdir, writeFile } from "node:fs/promises"
import { fileURLToPath } from "node:url"
import { createServer, loadConfigFromFile } from "vite"

const runId = process.env.AIOPS_DSH_CHANGEPLAN_RUN
if (!runId || !/^[a-zA-Z0-9_-]+$/.test(runId)) throw new Error("ChangePlan fixture run name is required")
const directory = fileURLToPath(new URL(`../../../.scratch/dsh-changeplan/.state/${runId}/`, import.meta.url))
await mkdir(directory, {recursive: true})
const processFile = `${directory}/vite-${process.pid}.json`
const loaded = await loadConfigFromFile(
  {command: "serve", mode: "development"},
  fileURLToPath(new URL("../vite.config.ts", import.meta.url)),
)
if (!loaded) throw new Error("Console Vite configuration is unavailable")
const record = {
  owner: "dsh-changeplan-console-fixture", pid: process.pid, port: 4321,
  cwd: process.cwd(), upstreamProxy: false, startedAt: new Date().toISOString(),
}
const save = () => writeFile(processFile, JSON.stringify(record, null, 2) + "\n")
const server = await createServer({
  ...loaded.config,
  configFile: false,
  cacheDir: fileURLToPath(new URL("../../../.scratch/dsh-changeplan/.state/cache/vite/", import.meta.url)),
  server: {...loaded.config.server, host: "0.0.0.0", port: 4321, strictPort: true, proxy: {}, hmr: false},
  plugins: [...(loaded.config.plugins ?? []), {
    name: "dsh-changeplan-fixture-boundary",
    configureServer(vite) {
      vite.middlewares.use((request, response, next) => {
        const path = (request.url ?? "").split("?")[0]
        if (!/^\/(api|auth)(\/|$)/.test(path)) return next()
        void appendFile(`${directory}/unhandled-api.ndjson`, JSON.stringify({method: request.method, path}) + "\n")
        response.writeHead(501, {"Content-Type": "application/json"})
        response.end(JSON.stringify({error: {code: "fixture_route_missing", message: "The isolated fixture must intercept every API request"}}))
      })
    },
  }],
})
for (const signal of ["SIGINT", "SIGTERM"]) process.once(signal, async () => {
  await server.close()
  Object.assign(record, {stoppedAt: new Date().toISOString(), signal})
  await save()
  process.exit(0)
})
await save()
try {
  await server.listen()
  server.printUrls()
} catch (error) {
  Object.assign(record, {stoppedAt: new Date().toISOString(), failed: String(error)})
  await save()
  await server.close()
  throw error
}
