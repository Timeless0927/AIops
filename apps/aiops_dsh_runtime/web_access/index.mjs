// Host plugin assembly. Only an isolated runtime-owned bridge supplies grants.
import {readFileSync, appendFileSync} from 'node:fs'
import {ExternalAdmission} from './admission.mjs'
import {createViewer} from './projection.mjs'
export const name = 'aiops-web-access'
export const inject = ['connection', 'remoteAccess', 'sessionController']
export function apply(ctx, config) {
  const key = readFileSync(config.keyFile)
  let grants = {}
  const access = new ExternalAdmission({key, clock: () => Date.now()/1000,
    grants: actor => grants[actor], createPeer: options => ctx.connection.createPeer(options),
    invalidate: principal => ctx.remoteAccess.invalidate(principal),
    observe: event => {
      if (config.auditFile) appendFileSync(config.auditFile, JSON.stringify({time: Date.now(), pid: process.pid, ...event})+'\n')
    }})
  ctx.connection.setExternalAdmission(request => { refresh(); return access.admit(request) })
  ctx.remoteAccess.registerPolicy('aiops-user', {bindings: p => access.bindings(p)})
  ctx.sessionController.setViewerProjector((principal, helpers) => createViewer(access.current(principal), helpers))
  const refresh = () => {
    try { grants = JSON.parse(readFileSync(config.grantsFile, 'utf8')) } catch { grants = {} }
    access.sweep()
  }
  refresh()
  const timer = setInterval(refresh, 100)
  ctx.effect(() => async () => {
    clearInterval(timer)
    ctx.connection.setExternalAdmission(undefined)
    ctx.sessionController.setViewerProjector(undefined)
    await access.close()
  })
}
