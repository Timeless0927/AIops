/** Build the published served page using the unchanged upstream Vite configuration. */
import path from 'node:path'
import fs from 'node:fs'
import crypto from 'node:crypto'
import { pathToFileURL } from 'node:url'

const [sourceArg, toolingArg] = process.argv.slice(2)
if (!sourceArg || !toolingArg) throw new Error('usage: node --import tsx build-frontend.mjs SOURCE TOOLING')
const source = fs.realpathSync(sourceArg)
const tooling = fs.realpathSync(toolingArg)
const inputs = JSON.parse(fs.readFileSync(path.join(import.meta.dirname, 'frontend-inputs.json'), 'utf8'))
const digest = file => crypto.createHash('sha256').update(fs.readFileSync(file)).digest('hex')
for (const [file, sha] of Object.entries(inputs.source_files)) {
  if (digest(path.join(source, file)) !== sha) throw new Error(`unexpected frontend source: ${file}`)
}
if (digest(path.join(tooling, 'package-lock.json')) !== inputs.frontend_lock_sha256) {
  throw new Error('unexpected frontend dependency lock')
}
for (const [file, sha] of Object.entries(inputs.web_output_files)) {
  if (digest(path.join(tooling, 'node_modules/@deepseek-ai/dsh-client-web', file)) !== sha) {
    throw new Error(`unexpected compiled Web input: ${file}`)
  }
}
const web = path.join(source, 'apps/web')
const { default: upstream } = await import(pathToFileURL(path.join(web, 'vite.config.ts')).href)
const { build } = await import(pathToFileURL(path.join(tooling, 'node_modules/vite/dist/node/index.js')).href)
// Official npm files exclude preview.html and preview/. Do not build the unpublished
// worker product; retain the original page, CSS, chunks, isolation and title plugins.
const plugins = upstream.plugins.filter(plugin => plugin.name !== 'dsh-emit-preview-page')
process.chdir(web)
await build({ ...upstream, configFile: false, root: web, plugins,
  build: { ...upstream.build, rollupOptions: { ...upstream.build.rollupOptions,
    input: { index: path.join(web, 'index.html') } } } })
