/** Emit only the five approved files with the normal TypeScript compiler. */
import fs from 'node:fs'
import path from 'node:path'
import { createRequire } from 'node:module'
const [source, tooling] = process.argv.slice(2).map(p => path.resolve(p))
const ts = createRequire(path.join(tooling, 'package.json'))('typescript')
const targets = [
  ['packages/api/session-controller', ['client/contract/sessions.ts', 'client/index.ts', 'client/sessions/service.ts', 'client/sessions/manager.ts']],
  ['packages/client/ui-session', ['client/index.ts']],
]
const config = ts.readConfigFile(path.join(source, 'tsconfig.base.json'), ts.sys.readFile)
const parsed = ts.parseJsonConfigFileContent(config.config, ts.sys, source)
const options = { ...parsed.options, noCheck: true, declaration: true, declarationMap: false,
  sourceMap: false, composite: false, incremental: false, noEmit: false,
  allowImportingTsExtensions: true, rewriteRelativeImportExtensions: true }
const files = targets.flatMap(([dir, names]) => names.map(name => path.join(source, dir, 'src', name)))
const program = ts.createProgram(files, options)
let emitted = 0
for (const filename of files) {
  const file = program.getSourceFile(filename)
  if (!file) throw new Error(`missing source ${filename}`)
  const result = program.emit(file, (name, text) => {
    const relative = filename.slice(filename.indexOf('/src/') + 5).slice(0, -3)
    const base = filename.slice(0, filename.indexOf('/src/'))
    const output = path.join(base, 'lib/types', relative + (name.endsWith('.d.ts') ? '.d.ts' : '.js'))
    fs.mkdirSync(path.dirname(output), { recursive: true })
    fs.writeFileSync(output, text); emitted++
  })
  if (result.emitSkipped || result.diagnostics.length) throw new Error(ts.formatDiagnostics(result.diagnostics, {
    getCurrentDirectory: () => source, getCanonicalFileName: x => x, getNewLine: () => String.fromCharCode(10),
  }))
}
console.log(JSON.stringify({ compiler: ts.version, sourceFiles: files.length, emitted, semanticTypecheck: false }))
