// Run against the pinned server's public handleRequest, with controlled Agent I/O.
import assert from 'node:assert/strict'
export async function verify(Server){
 const registry=new Map(),events=[],inbox={nextTurn:[],nextStep:[]},cancelled=[];let creates=0,resumes=0
 const agent={id:'unit',status:'idle',inbox,session:{id:'unit',seq:0,snapshotEvents:()=>events},
  followup(message){inbox.nextTurn.push(message);events.push({type:"agent/inbox/spliced",seq:events.length,data:{inserted:[message]}})},cancel(...args){cancelled.push(args)}}
 const ctx={on:()=>()=>{},get:name=>name==='llm'?{listProviders:()=>[{id:'fixture'}],resolveCallConfig:async()=>({})}:undefined,
  agents:{get:id=>registry.get(id),create:async()=>{creates++;registry.set('unit',agent);return {agent,dispose(){}}},
   resume:async()=>{resumes++;registry.set('unit',agent);return {agent,dispose(){}}}}}
 const make=async()=>{const server=new Server(ctx,{notify(){}});await server.handleRequest('initialize',{cwd:'/tmp',provider:'fixture',model:'fake'});return server}
 let server=await make()
 const prompt={sessionId:'unit',contentBlocks:[{type:'text',text:'safe question'}],requestId:'R1'}
 const results=await Promise.all(Array.from({length:8},()=>server.handleRequest('session/prompt',prompt)))
 assert.equal(new Set(results.map(x=>x.messageId)).size,1);assert.equal(inbox.nextTurn.length,1)
 assert.equal(inbox.nextTurn[0].source.rpcId,'R1')
 const message=inbox.nextTurn.shift()
 // The native driver claims inbox work before it appends user/message.
 assert.deepEqual(await server.handleRequest('session/prompt',prompt),results[0]);assert.equal(inbox.nextTurn.length,0)
 events.push({type:'user/message',seq:1,data:message})
 server=await make();await server.handleRequest('session/resume',{sessionId:'unit'})
 assert.deepEqual(await server.handleRequest('session/prompt',prompt),results[0]);assert.equal(inbox.nextTurn.length,0)
 assert.equal(creates,1);assert.equal(resumes,1)
 const epoch=process.env.AIOPS_DSH_RUNTIME_EPOCH
 assert.ok(epoch)
 const cancel={sessionId:'unit',runtime_epoch:epoch,turn:2}
 assert.deepEqual(await server.handleRequest('session/cancel',{...cancel,sessionId:'cold'}),{cancelled:false,reason:'idle'})
 assert.equal(creates,1);assert.equal(resumes,1)
 agent.status='running';events.push({type:'turn/start',seq:2,data:{turn:1}})
 assert.deepEqual(await server.handleRequest('session/cancel',{...cancel,runtime_epoch:'previous'}),{cancelled:false,reason:'stale'})
 assert.deepEqual(await server.handleRequest('session/cancel',cancel),{cancelled:true})
 assert.deepEqual(cancelled,[[{kind:'user'},{keepInbox:true}]])
 events.push({type:'turn/end',seq:3,data:{turn:1}},{type:'turn/start',seq:4,data:{turn:2}})
 assert.deepEqual(await server.handleRequest('session/cancel',cancel),{cancelled:false,reason:'stale'})
 assert.equal(cancelled.length,1)
 for(const turn of [-1,1.5,Number.MAX_SAFE_INTEGER+1])
  await assert.rejects(server.handleRequest('session/cancel',{...cancel,turn}),/invalid/)
 await assert.rejects(server.handleRequest('session/prompt',{...prompt,requestId:''}),/invalid/)
 return {parallel:8,messages:events.filter(e=>e.type==='user/message').length,creates,resumes,cancels:cancelled.length}
}
