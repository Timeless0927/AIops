/** Compile only the accepted Web shell with its upstream TypeScript/tsdown path. */
import fs from 'node:fs'
import path from 'node:path'
import crypto from 'node:crypto'
import { createRequire } from 'node:module'
import { execFileSync } from 'node:child_process'

const [sourceArg, toolingArg] = process.argv.slice(2)
if (!sourceArg || !toolingArg) throw new Error('usage: node build-web.mjs NEW_SOURCE_COPY TOOLING')
const source = fs.realpathSync(sourceArg)
const tooling = fs.realpathSync(toolingArg)
const owner = import.meta.dirname
const expected = JSON.parse(fs.readFileSync(path.join(owner, 'build-inputs.json'), 'utf8'))
const digest = file => crypto.createHash('sha256').update(fs.readFileSync(file)).digest('hex')
for (const [name, sha] of Object.entries(expected.source_files)) {
  if (digest(path.join(source, name)) !== sha) throw new Error(`unexpected build source: ${name}`)
}
const requireTool = createRequire(path.join(tooling, 'package.json'))
const ts = requireTool('typescript')
if (ts.version !== expected.typescript) throw new Error('unexpected TypeScript version')
const tsdownPackage = JSON.parse(fs.readFileSync(path.join(tooling, 'node_modules/tsdown/package.json')))
if (tsdownPackage.version !== expected.tsdown) throw new Error('unexpected tsdown version')
const packageRoot = path.join(source, 'packages/client/web')
const configFile = path.join(packageRoot, 'tsconfig.json')
const config = ts.readConfigFile(configFile, ts.sys.readFile)
if (config.error) throw new Error(ts.flattenDiagnosticMessageText(config.error.messageText, '\n'))
const parsed = ts.parseJsonConfigFileContent(config.config, ts.sys, packageRoot)
if (parsed.errors.length) throw new Error('invalid upstream Web TypeScript config')
const options = { ...parsed.options, noCheck: true, declaration: true, declarationMap: false,
  sourceMap: true, inlineSources: true, composite: false, incremental: false, noEmit: false,
  allowImportingTsExtensions: true, rewriteRelativeImportExtensions: true }
const files = parsed.fileNames.filter(file => !file.endsWith('.d.ts'))
const program = ts.createProgram(files, options)
let emitted = 0
for (const filename of files) {
  const unit = program.getSourceFile(filename)
  if (!unit) throw new Error(`missing Web source: ${filename}`)
  const result = program.emit(unit, (name, text) => {
    if (!path.resolve(name).startsWith(path.join(packageRoot, 'lib') + path.sep)) {
      throw new Error(`emit outside Web package: ${name}`)
    }
    fs.mkdirSync(path.dirname(name), { recursive: true })
    fs.writeFileSync(name, text)
    emitted++
  })
  if (result.emitSkipped || result.diagnostics.length) throw new Error(`Web emit failed: ${filename}`)
}
console.log(JSON.stringify({ compiler: ts.version, sourceFiles: files.length, emitted, semanticTypecheck: false }))
execFileSync(path.join(tooling, 'node_modules/.bin/tsdown'), [
  '--config-loader', 'native', '--config', 'tsdown.config.ts', '--env.DSH_BUILD_FACE', 'client',
], { cwd: packageRoot, stdio: 'inherit', timeout: 60000,
  env: { ...process.env, NODE_ENV: 'production', DSH_CLIENT_COMMIT_HASH: '332895e' } })
