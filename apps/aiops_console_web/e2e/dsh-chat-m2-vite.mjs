import { mkdir, writeFile } from "node:fs/promises"
import { fileURLToPath } from "node:url"
import { createServer, loadConfigFromFile } from "vite"

const output = fileURLToPath(new URL("../../../.scratch/dsh-m2/console-evidence/fixture-vite/", import.meta.url))
await mkdir(output, {recursive: true})
const loaded = await loadConfigFromFile({command: "serve", mode: "development"}, fileURLToPath(new URL("../vite.config.ts", import.meta.url)))
if (!loaded) throw new Error("Console Vite configuration is unavailable")
const record = {owner: "m2-console", pid: process.pid, port: 4189, command: "node e2e/dsh-chat-m2-vite.mjs", started_at: new Date().toISOString(), upstream_proxy: false, unexpected_api: []}
const save = () => writeFile(`${output}/process.json`, JSON.stringify(record, null, 2) + "\n")
const server = await createServer({
  ...loaded.config,
  configFile: false,
  server: {...loaded.config.server, host: "0.0.0.0", port: 4189, strictPort: true, proxy: {}},
  plugins: [...(loaded.config.plugins ?? []), {
    name: "m2-fixture-api-boundary",
    configureServer(vite) {
      vite.middlewares.use((request, response, next) => {
        const path = (request.url ?? "").split("?")[0]
        if (!/^\/(api|auth)(\/|$)/.test(path)) return next()
        record.unexpected_api.push({method: request.method, path, at: new Date().toISOString()})
        void save()
        response.writeHead(501, {"Content-Type": "application/json"})
        response.end(JSON.stringify({error: {code: "fixture_route_missing", message: "The browser fixture must intercept every API request"}}))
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
await server.listen()
server.printUrls()
