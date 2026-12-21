import { defineConfig, devices } from "@playwright/test"
import { fileURLToPath } from "node:url"

// Dedicated acceptance entry point (from the Console workspace):
// node node_modules/@playwright/test/cli.js test --config=e2e/legacy-chat-consumers.config.ts
// Default: isolated production build + preview. LEGACY_CHAT_CONSUMERS_DEV=1 reproduces
// the dev StrictMode effect replay failures; it is not the acceptance mode.
const run = process.env.LEGACY_CHAT_CONSUMERS_RUN ?? new Date().toISOString().replace(/[:.]/g, "-")
const output = `../test-results/legacy-chat-consumers/${run}`
const quote = (value: string) => `'${value.replaceAll("'", "'\"'\"'")}'`
const vite = `
  import {build, createServer, loadConfigFromFile, preview} from 'vite';
  const dev = process.env.LEGACY_CHAT_CONSUMERS_DEV === '1';
  const mode = dev ? 'development' : 'production';
  const outDir = ${JSON.stringify(`test-results/legacy-chat-consumers/${run}/build`)};
  const loaded = await loadConfigFromFile({command: dev ? 'serve' : 'build', mode}, 'vite.config.ts');
  if (!loaded) throw new Error('Console Vite configuration is unavailable');
  const boundary = (vite) => {
    vite.middlewares.use((request, response, next) => {
      if (!/^\\/(api|auth)(\\/|$)/.test((request.url ?? '').split('?')[0])) return next();
      response.writeHead(599, {'Content-Type': 'application/json'});
      response.end(JSON.stringify({error: {code: 'fixture_route_missing', message: 'Every API request must be mocked'}}));
    });
  };
  const config = {
    ...loaded.config, configFile: false, cacheDir: 'node_modules/.vite-legacy-chat-consumers',
    mode, build: {...loaded.config.build, outDir, emptyOutDir: true},
    server: {...loaded.config.server, host: '0.0.0.0', port: 4527, strictPort: true, proxy: {}, hmr: false},
    preview: {host: '0.0.0.0', port: 4527, strictPort: true, proxy: {}},
    plugins: [...(loaded.config.plugins ?? []), {
      name: 'legacy-chat-consumers-http-boundary',
      configureServer: boundary, configurePreviewServer: boundary,
    }],
  };
  if (!dev) await build(config);
  const server = dev ? await createServer(config) : await preview(config);
  for (const signal of ['SIGINT', 'SIGTERM']) process.once(signal, async () => {
    if (dev) await server.close();
    else await new Promise((resolve) => server.httpServer.close(resolve));
    process.exit(0);
  });
  if (dev) await server.listen();
  server.printUrls();
`

export default defineConfig({
  testDir: ".",
  testMatch: ["console-chat-management.spec.ts"],
  fullyParallel: false, workers: 1, retries: 0, forbidOnly: true, timeout: 60_000,
  outputDir: `${output}/artifacts`,
  reporter: [["line"], ["json", {outputFile: `${output}/results.json`}]],
  use: {baseURL: "http://127.0.0.1:4527", serviceWorkers: "block", trace: "retain-on-failure", screenshot: "only-on-failure"},
  projects: [
    {name: "desktop-chromium", use: {...devices["Desktop Chrome"], viewport: {width: 1440, height: 900}}},
    {name: "mobile-390-chromium", use: {...devices["Desktop Chrome"], viewport: {width: 390, height: 844}}},
  ],
  webServer: {
    command: `${quote(process.execPath)} --input-type=module -e ${quote(vite)}`,
    cwd: fileURLToPath(new URL("../", import.meta.url)),
    url: "http://127.0.0.1:4527", reuseExistingServer: false, timeout: 60_000,
  },
})
