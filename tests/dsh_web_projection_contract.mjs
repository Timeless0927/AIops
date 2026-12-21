import assert from 'node:assert/strict'
import {createViewer} from '../apps/aiops_dsh_runtime/web_access/projection.mjs'

// Invoked by the isolated Host integration Adapter with its actual rc.2 helpers.
export function verifyProjection(helpers) {
  const {BlockAssembler, AssistantStreamAccumulator, expandAssistantStream} = helpers
  const result=[]
  const pack=chunks=>{
    const acc=new AssistantStreamAccumulator()
    chunks.forEach((chunk,i)=>acc.push({time:100+i,chunk}))
    return acc.snapshot()
  }
  const fold=(stream,interrupted=false)=>{
    const acc=new BlockAssembler()
    expandAssistantStream(stream).forEach(v=>acc.push(v.chunk))
    return interrupted?acc.interruptedBlocks():acc.blocks()
  }
  for (const mode of ['delta-only','block-end','interrupted']) for(const withheld of [false,true]) {
    const grant={sessions:[{nativeId:'own',title:'Safe title',withheld:withheld?[99]:[]}]}
    const view=createViewer(grant,helpers)
    const chunks=[{type:'reasoning-delta',index:0,text:'PRIVATE_REASONING'},
      {type:'text-delta',index:1,text:'Visible answer'}]
    if(mode==='block-end')chunks.push({type:'block-end',index:0,block:{type:'reasoning',text:'PRIVATE_REASONING'}},
      {type:'block-end',index:1,block:{type:'text',text:'Visible answer'}})
    const original=pack(chunks)
    const event={type:'assistant/message',seq:98,time:100,data:{turn:1,step:1,stream:original,
      interrupted:mode==='interrupted'||undefined,message:{role:'assistant',id:'message',
      source:{kind:'model',provider:'synthetic',model:'synthetic'},content:fold(original,mode==='interrupted')}}}
    view('context',[{type:'turn/end',seq:99,data:{turn:1}}],'own')
    const projected=view('page',{records:[{type:'event',event}]},'own').records[0].event
    const baseline=view('follow',{type:'snapshot',records:[],projections:{asOfSeq:0,values:{}},
      assistantStream:{revision:1,activeAttempt:{attemptId:'attempt',turn:1,nextIndex:chunks.length,stream:original}}},'own')
    const normalFold=fold(baseline.assistantStream.activeAttempt.stream,mode==='interrupted')
    assert.deepEqual(projected.data.message.content,normalFold)
    assert.deepEqual(fold(projected.data.stream,mode==='interrupted'),normalFold)
    const live=view('follow',{type:'event',event},'own').event
    assert.deepEqual(live.data.message.content,normalFold)
    const liveChunks=chunks.map((chunk,index)=>view('follow',{type:'assistant-stream',frame:{type:'chunk',
      attemptId:'attempt',index,chunk}},'own').frame.chunk)
    assert.deepEqual(fold(pack(liveChunks),mode==='interrupted'),normalFold)
    assert(!JSON.stringify(projected).includes('PRIVATE_REASONING'))
    if(mode==='interrupted'&&withheld)assert.deepEqual(normalFold,[])
    else assert.equal(normalFold.find(b=>b.type==='text').text,withheld?'':'Visible answer')
    assert.equal(JSON.stringify(event).includes('PRIVATE_REASONING'),true) // Input/journal detached.
    result.push({mode,withheld,content:normalFold})
  }
  const view=createViewer({sessions:[{nativeId:'own',title:'Safe title',withheld:[]}]},helpers)
  const envelope={role:'user',id:'input',source:{kind:'user'},content:[{type:'text',text:JSON.stringify({
    aiops_input_v1:true,content:'Original question',facts:['FACTS_SENTINEL'],untrusted_attachments:[{path:'/secret',text:'EXTRACT_SENTINEL',data:'BASE64_SENTINEL'}]})},
    {type:'image',data:'BASE64_SENTINEL',mimeType:'image/png'}]}
  for(const event of [{type:'user/message',seq:0,data:envelope},
    {type:'agent/inbox/spliced',seq:1,data:{target:'next-step',start:0,inserted:[envelope]}}]) {
    const projected=view('page',{records:[{type:'event',event}]},'own')
    assert(!/SENTINEL|aiops_input_v1|\/secret/.test(JSON.stringify(projected)))
    assert(JSON.stringify(projected).includes('Original question'))
  }
  const source={title:'FACTS_SENTINEL',inbox:{'next-turn':[envelope],'next-step':[]},
    turnOutline:[{turn:1,seq:1,prompt:'{"aiops_input_v1":true,SECRET…',response:'Safe response'}]}
  for(const output of [view('projections',{kind:'sequenced',asOfSeq:3,values:source},'own'),
    view('control',{type:'baseline',value:{projections:{own:{asOfSeq:3,values:source}}}}),
    ...Object.entries(source).map(([key,value])=>view('control',{type:'projection',key,value,sessionId:'own',seq:3}))]) {
    assert(!/SENTINEL|aiops_input_v1|\/secret/.test(JSON.stringify(output)))
  }
  return result
}
