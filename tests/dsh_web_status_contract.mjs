// Direct consumer of the real fixed Host public Gateway/Peer interfaces.
import assert from 'node:assert/strict'
export async function verifyStatusBoundary(ctx,{actor,native}) {
 const peer=ctx.connection.createPeer({principal:{kind:'aiops-user',actor,gsid:'controlled-contract',grantsRev:1},interactions:'none'})
 const denied=[]
 try {
  for(const [method,request] of [['prompt',{sessionId:native,requestId:'must-not-write',mode:'queue',content:[{type:'text',text:'MUST_NOT_APPEAR'}]}],['cancel',{sessionId:native}]]) {
   try {
    await ctx.typertGateway.invoke({namespace:'session',method,args:{request},peer})
    assert.fail('nonowner native write was accepted')
   } catch(error) {
    assert.equal(ctx.typertGateway.wireStream.failure(error).code,'remote-access/denied')
    denied.push(method)
   }
  }
  return {interactions:'none',native_denied:denied}
 } finally {await peer.dispose()}
}
