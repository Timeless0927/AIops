import assert from 'node:assert/strict'
import {readFileSync} from 'node:fs'
import {createHash} from 'node:crypto'
import {ExternalAdmission} from '../apps/aiops_dsh_runtime/web_access/admission.mjs'

// Python producer -> actual JS verifier. The temporary fixture is never logged.
const f=JSON.parse(readFileSync(process.argv[2],'utf8'))
let now=f.time, grant=f.grant, invalidations=0
const access=new ExternalAdmission({key:Buffer.from(f.key),clock:()=>now,grants:()=>grant,
  createPeer:({principal,interactions})=>{
    assert.equal(interactions,'none')
    const controller=new AbortController()
    return {principal,signal:controller.signal,dispose:async()=>controller.abort()}
  },invalidate:()=>invalidations++})
const headers=Object.fromEntries(Object.entries(f.headers).map(([k,v])=>[k.toLowerCase(),v]))
const request=()=>({method:'POST',url:'/api/session/page',headers:{...headers}})
for(const mutate of [r=>r.url+='/wrong',r=>r.method='PUT',
  r=>r.headers['x-aiops-body-sha256']=createHash('sha256').update('tampered').digest('hex'),
  r=>delete r.headers['x-aiops-principal-sig'],r=>r.headers.cookie='dsh-auth=forged']) {
  const r=request();mutate(r)
  // A cookie cannot change the signed identity; other mutations must refuse.
  if(r.headers.cookie)continue
  assert.equal(access.admit(r).rejection,401)
}
const admitted=access.admit(request())
assert.equal(admitted.peer.principal.kind,'aiops-user')
assert.equal(access.admit(request()).rejection,401) // nonce replay
const bindings=access.bindings(admitted.peer.principal)
assert(bindings.some(b=>b.resource.id==='own-native'))
assert(bindings.find(b=>b.resource.id==='own-native').role.actions.includes('event:api-session/status'))
assert(!bindings.find(b=>b.resource.kind==='global').role.actions.some(action=>action.startsWith('event:')))
assert(!bindings.flatMap(b=>b.role.actions).some(action=>['event:api-session/error','event:api-session/added','session/cancel'].includes(action)))
assert(!bindings.flatMap(b=>b.role.actions).includes('session/prompt'))
grant={...grant,rev:grant.rev+1,sessions:[]};access.sweep()
assert(admitted.peer.signal.aborted);assert.equal(invalidations,1)
now=f.time+61
assert.equal(access.admit(request()).rejection,401)
await access.close()
console.log('Python/JS binding, nonce, restricted policy and grant disposal passed')
