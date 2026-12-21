import { createServer } from "vite"

const value = process.env.AIOPS_DSH_READINESS_GATEWAY
if (!value) throw new Error("AIOPS_DSH_READINESS_GATEWAY is required")
const gateway = new URL(value)
if (gateway.protocol !== "http:" || gateway.hostname !== "127.0.0.1"
  || gateway.username || gateway.password || gateway.pathname !== "/" || gateway.search || gateway.hash) {
  throw new Error("The readiness runner requires the explicit local Gateway origin")
}

const server = await createServer({
  configFile: "vite.config.ts",
  server: {
    host: "0.0.0.0",
    port: 4173,
    strictPort: true,
    proxy: {"/api": gateway.origin, "/auth": gateway.origin},
  },
})
for (const signal of ["SIGINT", "SIGTERM"]) {
  process.once(signal, () => { void server.close().then(() => process.exit(0)) })
}
await server.listen()
server.printUrls()
