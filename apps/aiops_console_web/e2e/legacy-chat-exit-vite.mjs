import { fileURLToPath } from "node:url"
import { createServer, loadConfigFromFile } from "vite"

const loaded = await loadConfigFromFile(
  {command: "serve", mode: "development"},
  fileURLToPath(new URL("../vite.config.ts", import.meta.url)),
)
if (!loaded) throw new Error("Console Vite configuration is unavailable")

const server = await createServer({
  ...loaded.config,
  configFile: false,
  server: {...loaded.config.server, host: "0.0.0.0", port: 4517, strictPort: true, proxy: {}, hmr: false},
  plugins: [...(loaded.config.plugins ?? []), {
    name: "legacy-chat-exit-fixture-boundary",
    configureServer(vite) {
      vite.middlewares.use((request, response, next) => {
        const path = (request.url ?? "").split("?")[0]
        if (!/^\/(api|auth)(\/|$)/.test(path)) return next()
        response.writeHead(599, {"Content-Type": "application/json"})
        response.end(JSON.stringify({error: {code: "fixture_route_missing", message: "The browser fixture must intercept every API request"}}))
      })
    },
  }],
})

for (const signal of ["SIGINT", "SIGTERM"]) process.once(signal, async () => {
  await server.close()
  process.exit(0)
})
await server.listen()
server.printUrls()
