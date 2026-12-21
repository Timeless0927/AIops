// Test-only late emitter: replay a notification captured from the real tool.
import {promises as fs} from 'node:fs'
import {writeFileSync} from 'node:fs'
import path from 'node:path'

export const name = 's1-test-tool-replay'
export function apply(ctx, config) {
  const captured = new Map()
  const original = process.stdout.write
  const write = function (chunk, ...args) {
    try {
      const frame = JSON.parse(String(chunk))
      if (frame.method === 'aiops.dsh.tool-proxy.request') {
        captured.set(frame.params.sessionId, frame)
        writeFileSync(path.join(config.directory, `capture-${frame.params.requestId}.json`), JSON.stringify(frame))
      }
    } catch { /* ordinary SDK output */ }
    return original.call(this, chunk, ...args)
  }
  process.stdout.write = write
  let running = false
  ctx.effect(() => {
    const timer = setInterval(async () => {
      if (running) return
      running = true
      try {
        for (const file of await fs.readdir(config.directory)) {
          if (!/^replay-[a-f0-9]{32}\.json$/.test(file)) continue
          const command = JSON.parse(await fs.readFile(path.join(config.directory, file), 'utf8'))
          let frame = captured.get(command.sessionId)
          if (!frame) for (const saved of await fs.readdir(config.directory)) {
            if (!/^capture-[a-f0-9]{32}\.json$/.test(saved)) continue
            const previous = JSON.parse(await fs.readFile(path.join(config.directory, saved), 'utf8'))
            if (previous.params.sessionId === command.sessionId) { frame = previous; break }
          }
          if (!frame) continue
          await fs.unlink(path.join(config.directory, file))
          original.call(process.stdout, JSON.stringify({...frame, params: {...frame.params, requestId: command.requestId}}) + '\n')
        }
      } finally { running = false }
    }, 10)
    return () => { clearInterval(timer); process.stdout.write = original }
  })
}
