// Replay only byte-for-byte frames actually written by this live native child.
import {appendFileSync, existsSync, readFileSync, writeFileSync} from 'node:fs'
import {join} from 'node:path'

export const name = 'capacity-notification-probe'
export function apply(ctx, config) {
  const saved = new Map()
  const original = process.stdout.write
  const record = value => appendFileSync(join(config.directory, 'events.jsonl'),
    JSON.stringify({pid: process.pid, ...value}) + '\n')
  process.stdout.write = function (chunk, ...args) {
    let frame
    try { frame = JSON.parse(String(chunk)) } catch { /* ordinary SDK output */ }
    const kind = frame?.method === 'aiops.dsh.tool-proxy.request' ? 'request' :
      frame?.method === 'aiops.dsh.tool-proxy.registration' && frame.params.status === 'registered' ? 'ack' : null
    if (kind && !saved.has(kind)) {
      saved.set(kind, String(chunk))
      writeFileSync(join(config.directory, kind + '.json'), JSON.stringify(frame))
      record({event: 'captured', kind, frame})
    }
    return original.call(this, chunk, ...args)
  }
  let released = false
  ctx.effect(() => {
    const timer = setInterval(() => {
      const gate = join(config.directory, 'release.json')
      if (released || !existsSync(gate) || !saved.has('request') || !saved.has('ack')) return
      const command = JSON.parse(readFileSync(gate, 'utf8'))
      if (command.action !== 'release') throw new Error('invalid probe file gate')
      released = true
      for (const kind of ['request', 'ack']) {
        const raw = saved.get(kind)
        original.call(process.stdout, raw)
        record({event: 'released', kind, frame: JSON.parse(raw)})
      }
    }, 10)
    return () => { clearInterval(timer); process.stdout.write = original }
  })
}
