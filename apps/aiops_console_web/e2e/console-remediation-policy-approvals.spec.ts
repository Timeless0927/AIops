import {test, expect, type Page, type TestInfo} from "@playwright/test"
import {writeFile} from "node:fs/promises"
import type {components} from "../src/api/schema"

type Read = components["schemas"]["RemediationPolicyReadResponse"]
type Approval = components["schemas"]["RemediationPolicyApproval"]
const api = "/api/v1/remediation-policies", path = "/governance/remediation-policies/policy-approval"
const stamp = "2026-11-05T00:00:00Z", expiry = "2026-11-06T00:00:00Z"
const constraints: Read["registered_actions"][number]["constraints"] = {risk:"mutate", reversible:false, rollback:"none", post_check:"annotation_and_rollout"}
const content: Read["remediation_policy"]["revisions"][number]["content_json"] = {
  action:{tool_revision:"k8s_deployment_restart@1",arguments:{}},
  target_selector:{resource_type:"k8s.deployment@1",environment:"test",match:{cluster_id:"cluster-test",namespace:"bounded-namespace",workload_kind:"Deployment",workload_name:null}},
  trigger:{alert_sources:[{source_id:"source-test",auth_revision:1}],alertnames:["Unavailable"]},
  conditions:[{evidence:{tool_revision:"k8s_deployment_status@1",arguments:{}},path:"data.ready_replicas",op:"lt",value:1}],
  evidence_max_age_seconds:60,limits:{per_resource:{max:1,window_seconds:1800},per_policy:{max:3,window_seconds:3600},failure_budget:1},valid_from:stamp,expires_at:expiry,
}
const policy: Read["remediation_policy"] = {id:"policy-approval",created_by:"drafter",created_at:stamp,state:"draft",seq:2,revision:2,
  revisions:[1,2].map(revision=>({policy_id:"policy-approval",revision,content_json:content,content_hash:String(revision).repeat(64),created_by:"drafter",fresh_auth_ref:`draft-${revision}`,reason:`draft revision ${revision}`,created_at:stamp})),
  events:[{policy_id:"policy-approval",seq:2,state:"draft",revision:2,actor_type:"user",actor_id:"drafter",fresh_auth_ref:"draft-2",reason:"draft",created_at:stamp}],approvals:[]}
const approval: Approval = {id:"approval-real-projection",policy_id:policy.id,revision:2,content_hash:"2".repeat(64),approver_id:"reader",authority_ids_json:["historical-only"],fresh_auth_ref:"independent-auth",idempotency_key:"fixture-initial",reason:"review",approved_at:stamp,valid_from:stamp,expires_at:expiry,revoked_at:null,revoked_by:null,revoke_reason:null}
const registration = (revision: number): Read["registered_actions"][number] => ({policy_id:policy.id,revision,tool_revision:"k8s_deployment_restart@1",constraints,action_display:{label:"已登记重启动作",description:"Bounded action <script>unsafe</script>",argument_fields:[],impact_template:"Restart {{target.name}}",post_check:"Observe annotation and rollout"}})
const defer = () => {let resolve!:()=>void;const promise=new Promise<void>(r=>resolve=r);return {promise,resolve}}
type Scenario = "race-csrf"|"success"|"password"|"csrf"|"authority"|"revision"|"conflict"|"missing"|"unknown"|"race-auth"|"race-write"|"missing-projection"|"long"

type Exchange = {identity:string;method:string;url:string;path:string;request_id:string;requestBody:unknown;status:number;responseBody?:string}
async function scene(page: Page, info: TestInfo, label: string, scenario: Scenario) {
  let actor = scenario === "authority" ? "admin-without-authority" : "reader"
  let value = structuredClone(policy), writes=0, authed=false, serial=0
  if(scenario === "missing")value.approvals=[structuredClone(approval)]
  const hold=defer(), entered=defer(), csrfSettled=defer()
  const exchanges:Exchange[]=[], errors:{text:string;url:string}[]=[], failures:string[]=[], unexpected:string[]=[], pending:Promise<void>[]=[]
  const inflight=new Set<unknown>(), posts:unknown[]=[]
  page.on("request",r=>inflight.add(r));page.on("requestfinished",r=>inflight.delete(r))
  page.on("requestfailed",r=>{inflight.delete(r);failures.push(`${r.method()} ${r.url()} ${r.failure()?.errorText}`)})
  page.on("pageerror",e=>failures.push(e.message));page.on("console",m=>{if(m.type()==="error")errors.push({text:m.text(),url:m.location().url})})
  const origin=new URL(info.project.use.baseURL!).origin
  await page.route("**/*",async route=>{
    const requestActor=actor
    const req=route.request(),u=new URL(req.url()),method=req.method(),id=req.headers()["x-request-id"]
    if(u.origin!==origin){unexpected.push(req.url());return route.abort()}
    if(!u.pathname.startsWith("/api/")&&!u.pathname.startsWith("/auth/"))return route.continue()
    let body:any;let status=200
    const raw=req.postDataJSON();const requestBody=raw&&"password" in raw?{...raw,password:"<redacted>"}:raw
    const response=(payload:object,code=200)=>{status=code;body={request_id:id,...payload}}
    const reject=(code:string,http:number)=>response({service:"aiops-k8s-gateway",status:"failed",error:{code,message:"Expected identity-bound rejection"}},http)
    if(method==="GET"&&u.pathname==="/api/v1/actor")response({actor:{id:actor,username:actor,display_name:actor,roles:scenario==="authority"?["platform_administrator"]:["sre"],capabilities:[],is_platform_administrator:scenario==="authority"}})
    else if(method==="GET"&&u.pathname==="/auth/csrf"){if(scenario==="race-csrf"){entered.resolve();await hold.promise};response({service:"aiops-k8s-gateway",status:"ok",csrf_token:"fixture-csrf"})}
    else if(method==="GET"&&(u.pathname===api+"/"+policy.id||u.pathname===api+"/"+policy.id+"/revisions/1")){
      const historical=u.pathname.endsWith("/1"), p=structuredClone(value)
      if(historical){p.revision=1;p.revisions=p.revisions.filter(r=>r.revision===1);p.events=p.events.filter(r=>r.revision===1);p.approvals=p.approvals.filter(r=>r.revision===1)}
      const registered=p.revisions.map(r=>registration(r.revision))
      if(scenario==="long")registered.forEach(r=>{r.action_display.label="<script>unsafe()</script>"+"长".repeat(160);r.action_display.description="描述".repeat(240)})
      response({remediation_policy:p,registered_actions:scenario==="missing-projection"?[]:registered,automation:{execution_available:false,platform_limits:null,usage:null,reason:"automation_unavailable"}})
    }else if(method==="POST"&&u.pathname==="/auth/reauth"){
      posts.push({path:u.pathname,body:requestBody})
      expect(req.headers()["x-csrf-token"]).toBe("fixture-csrf")
      if(scenario==="race-auth"){entered.resolve();await hold.promise}
      if(scenario==="password")reject("invalid_credentials",401)
      else if(scenario==="csrf")reject("csrf_required",403)
      else {authed=true;response({status:"ok"})}
    }else if(method==="POST"&&[api+"/"+policy.id+"/revisions/2/approvals",api+"/approvals/"+approval.id+"/revoke"].includes(u.pathname)){
      expect(authed).toBe(true);expect(req.headers()["x-csrf-token"]).toBe("fixture-csrf")
      expect(Object.keys(raw).sort()).toEqual(u.pathname.endsWith("/revoke")?["idempotency_key","reason"]:["content_hash","idempotency_key","reason"])
      if("content_hash" in raw)expect(raw.content_hash).toBe("2".repeat(64))
      posts.push({path:u.pathname,body:requestBody});writes++
      if(scenario==="race-write"){entered.resolve();await hold.promise}
      if(scenario==="authority")reject("authority_required",403)
      else if(scenario==="revision")reject("policy_revision_changed",409)
      else if(scenario==="conflict")reject("idempotency_conflict",409)
      else if(scenario==="missing")reject("policy_approval_not_found",404)
      else if(scenario==="unknown"&&writes===1)reject("policy_write_failed",500)
      else{
        const record={...approval,approver_id:requestActor,idempotency_key:raw.idempotency_key,reason:raw.reason,...(u.pathname.endsWith("/revoke")?{revoked_at:stamp,revoked_by:requestActor,revoke_reason:raw.reason}:{})}
        value.approvals=[record];value.seq++
        response({remediation_policy_approval:record})
      }
    }else{unexpected.push(`${method} ${u.pathname}`);return route.abort()}
    const entry:Exchange={identity:requestActor,method,url:req.url(),path:u.pathname,request_id:id,requestBody,status}
    exchanges.push(entry);serial++
    ;(entry as Exchange & {fixtureResponseBody:unknown}).fixtureResponseBody=body
    await route.fulfill({status,contentType:"application/json",body:JSON.stringify(body)})
    if(scenario==="race-csrf"&&u.pathname==="/auth/csrf")csrfSettled.resolve()
  })
  page.on("response",r=>{
    if(!new URL(r.url()).pathname.match(/^\/(api|auth)\//))return
    pending.push((async()=>{const entry=exchanges.find(e=>e.request_id===r.request().headers()["x-request-id"]);if(entry)entry.responseBody=(await r.body()).toString()})())
  })
  return {
    posts,exchanges,entered,release:hold.resolve,
    async settleCsrf(){hold.resolve();await csrfSettled.promise;await expect.poll(()=>inflight.size).toBe(0);await page.evaluate(()=>new Promise<void>(resolve=>requestAnimationFrame(()=>requestAnimationFrame(()=>resolve()))))},
    async switchActor(){actor="reader-B";await page.evaluate(()=>window.dispatchEvent(new Event("visibilitychange")));await expect.poll(()=>exchanges.some(e=>e.path==="/api/v1/actor"&&e.identity==="reader-B")).toBe(true)},
    async shot(name:string){await page.screenshot({path:info.outputPath(`${label}-${name}.png`),fullPage:true})},
    async finish(){
      hold.resolve();await expect.poll(()=>inflight.size).toBe(0);await Promise.all(pending)
      await writeFile(info.outputPath(`${label}-http.json`),JSON.stringify({label,scenario,exchanges,errors,failures,unexpected,posts},null,2))
      const allowed=exchanges.filter(e=>e.status>=400).map(e=>({url:e.url,status:e.status}))
      for(const e of errors)expect(allowed.some(a=>e.url===a.url&&e.text===`Failed to load resource: the server responded with a status of ${a.status} (${({401:"Unauthorized",403:"Forbidden",404:"Not Found",409:"Conflict",500:"Internal Server Error"} as Record<number,string>)[a.status]})`)).toBe(true)
      if(scenario === "race-write") {
        expect(failures.every(f=>f===`POST ${origin}${api}/${policy.id}/revisions/2/approvals net::ERR_ABORTED`)).toBe(true)
      } else if(scenario === "race-csrf") {
        expect(failures.every(f=>f===`GET ${origin}/auth/csrf net::ERR_ABORTED`)).toBe(true)
      } else expect(failures).toEqual([])
      expect(unexpected).toEqual([])
      await writeFile(info.outputPath(`${label}-http.json`),JSON.stringify({label,scenario,exchanges,errors,failures,unexpected,posts},null,2))
    },
  }
}
async function open(page:Page,revoke=false){
  await page.getByRole("button",{name:revoke?`撤销批准记录 ${approval.id}`:"核阅并批准本 revision",exact:true}).click()
  const dialog=page.getByRole("dialog")
  await expect(dialog).toContainText("bounded-namespace");await expect(dialog).toContainText("2".repeat(64))
  await expect(dialog).toContainText("per_resource");await expect(dialog).toContainText(expiry)
  return dialog
}
async function fill(page:Page,reason="explicit bounded intent"){
  const d=page.getByRole("dialog");await d.getByRole("textbox",{name:"操作理由",exact:true}).fill(reason)
  await d.getByRole("textbox",{name:"本人密码",exact:true}).fill("fixture-password")
  return d
}
async function run(page:Page,info:TestInfo,label:string,scenario:Scenario,action:(s:Awaited<ReturnType<typeof scene>>)=>Promise<void>){
  const s=await scene(page,info,label,scenario)
  try{await page.goto(path);await expect(page.getByRole("heading",{name:policy.id,exact:true})).toBeVisible();await action(s)}
  finally{try{await s.finish()}finally{await page.context().close();await writeFile(info.outputPath(`${label}-close.json`),JSON.stringify({closed:true,unfinishedRequests:[],businessFixtureOnly:true}))}}
}

test("approval success and revocation keep Gateway receipts, fixed content and closed execution",async({page},info)=>{
  await run(page,info,"success","success",async s=>{
    await open(page);let d=await fill(page)
    await s.shot("confirmation")
    await d.getByRole("button",{name:"本人认证并确认提交",exact:true}).dblclick()
    await expect(page.getByText("Gateway 已返回批准记录；执行状态仍由服务端决定。",{exact:true})).toBeVisible()
    expect(s.posts.filter((p:any)=>p.path.endsWith("/approvals"))).toHaveLength(1)
    await expect(page.getByRole("button",{name:`撤销批准记录 ${approval.id}`,exact:true})).toBeVisible()
    await page.getByText("Gateway 批准记录回执",{exact:true}).click();await s.shot("approved")
    await open(page,true);d=await fill(page,"withdraw explicitly")
    const revoked=page.waitForResponse(r=>r.url().endsWith(`/approvals/${approval.id}/revoke`))
    const refreshed=page.waitForResponse(r=>r.url().endsWith(`/remediation-policies/${policy.id}`))
    await d.getByRole("button",{name:"本人认证并确认提交",exact:true}).click()
    await revoked;await refreshed
    await expect(page.getByRole("dialog")).toHaveCount(0)
    await expect(page.getByRole("button",{name:`撤销批准记录 ${approval.id}`,exact:true})).toHaveCount(0)
    await page.reload();await expect(page.getByText("自动执行关闭",{exact:true})).toBeVisible()
    await expect(page.getByRole("button",{name:/启用|执行|创建/})).toHaveCount(0)
    expect(s.posts).toHaveLength(4);await s.shot("revoked-reload")
  })
})

test("identified authentication, Authority, CAS and unknown failures remain explicit",async({browser},info)=>{
  for(const scenario of (info.project.name==="desktop-1440" ? ["password","csrf","authority","revision"] as const : ["conflict","missing","unknown"] as const)){
    const context=await browser.newContext({baseURL:info.project.use.baseURL,viewport:info.project.use.viewport})
    const page=await context.newPage()
    await run(page,info,scenario,scenario,async s=>{
      await open(page,scenario==="missing");const d=await fill(page)
      await d.getByRole("button",{name:"本人认证并确认提交",exact:true}).click()
      const code={password:"invalid_credentials",csrf:"csrf_required",authority:"authority_required",revision:"policy_revision_changed",conflict:"idempotency_conflict",missing:"policy_approval_not_found",unknown:"policy_write_failed"}[scenario]
      await expect(page.getByRole("alert").filter({hasText:code}).first()).toBeVisible();await s.shot("error")
      if(scenario==="unknown"){
        await expect(d.getByRole("button",{name:"使用同一意图重新认证并提交",exact:true})).toBeDisabled()
        await d.getByRole("button",{name:"重新读取记录",exact:true}).click()
        await d.getByRole("textbox",{name:"本人密码",exact:true}).fill("fixture-password")
        await d.getByRole("button",{name:"使用同一意图重新认证并提交",exact:true}).click()
        await expect(page.getByText("Gateway 已返回批准记录；执行状态仍由服务端决定。",{exact:true})).toBeVisible()
        const writes=s.posts.filter((p:any)=>p.path.endsWith("/approvals")) as any[]
        expect(writes).toHaveLength(2);expect(writes[0].body).toEqual(writes[1].body);await s.shot("explicit-same-intent-retry")
      }
      if(scenario==="revision")await expect(d.getByRole("button",{name:"使用同一意图重新认证并提交",exact:true})).toBeDisabled()
    })
  }
})

test("actor revalidation discards sensitive confirmation and delayed continuation",async({page},info)=>{
  const scenario=info.project.name==="desktop-1440"?"race-auth":"race-write"
  await run(page,info,scenario,scenario,async s=>{
    await open(page);const d=await fill(page)
    await d.getByRole("button",{name:"本人认证并确认提交",exact:true}).click()
    await s.entered.promise;await s.switchActor()
    await expect(page.getByRole("dialog")).toHaveCount(0)
    s.release();await page.waitForTimeout(100)
    await expect(page.getByText("Gateway 已返回批准记录；执行状态仍由服务端决定。",{exact:true})).toHaveCount(0)
    expect(s.posts.filter((p:any)=>p.path.endsWith("/approvals"))).toHaveLength(scenario==="race-auth"?0:1)
    await open(page);await expect(page.getByRole("textbox",{name:"本人密码",exact:true})).toHaveValue("")
    await expect(page.getByRole("textbox",{name:"操作理由",exact:true})).toHaveValue("")
    await s.shot("new-actor-clean-form")
  })
})

test("historical and incomplete projections stay readable; keyboard cancel never writes",async({browser},info)=>{
  for(const scenario of ["missing-projection","long"] as const){
    const context=await browser.newContext({baseURL:info.project.use.baseURL,viewport:info.project.use.viewport})
    const page=await context.newPage()
    await run(page,info,scenario,scenario,async s=>{
      if(scenario==="missing-projection")await expect(page.getByRole("button",{name:"核阅并批准本 revision",exact:true})).toHaveCount(0)
      else{
        await open(page);await expect(page.getByRole("button",{name:"本人认证并确认提交",exact:true})).toBeDisabled()
        await page.keyboard.press("Tab");expect(await page.evaluate(()=>document.activeElement?.tagName)).not.toBe("BODY")
        await s.shot("long-keyboard");await page.keyboard.press("Escape")
        await expect(page.getByRole("dialog")).toHaveCount(0)
      }
      await page.getByRole("link",{name:"revision 1",exact:true}).click()
      await expect(page.getByText("历史 revision 仅供核阅，请返回当前版本发起批准。",{exact:true})).toBeVisible()
      await expect(page.getByRole("button",{name:"核阅并批准本 revision",exact:true})).toHaveCount(0)
      expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true)
      expect(s.posts).toHaveLength(0);await s.shot("historical")
    })
  }
})

test("B1 old password must not POST after actor changes during reauth CSRF",async({page},info)=>{
 await run(page,info,"reauth-csrf","race-csrf",async s=>{
  await open(page);const d=await fill(page)
  await d.getByRole("button",{name:"本人认证并确认提交",exact:true}).click()
  await s.entered.promise;await s.switchActor();await expect(page.getByRole("dialog")).toHaveCount(0)
  await s.settleCsrf();await s.shot("old-reauth-after-actor-change")
  expect(s.posts.filter((p:any)=>p.path==="/auth/reauth")).toHaveLength(0)
 })
})
test("B2 unknown close read reopen must preserve explicit same intent key",async({page},info)=>{
 await run(page,info,"unknown-reopen","unknown",async s=>{
  await open(page);let d=await fill(page)
  await d.getByRole("button",{name:"本人认证并确认提交",exact:true}).click()
  await expect(d.getByRole("alert")).toContainText("policy_write_failed")
  await d.getByRole("button",{name:"取消",exact:true}).click();await expect(page.getByRole("dialog")).toHaveCount(0)
  await page.getByRole("button",{name:"重新读取记录",exact:true}).click()
  await expect(page.getByRole("button",{name:"核阅并批准本 revision",exact:true})).toBeEnabled()
  await open(page);await page.getByRole("dialog").getByRole("button",{name:"取消",exact:true}).click()
  await expect(page.getByRole("dialog")).toHaveCount(0)
  await open(page);d=await fill(page)
  await d.getByRole("button",{name:/^(本人认证并确认提交|使用同一意图重新认证并提交)$/}).click()
  await expect(page.getByText("Gateway 已返回批准记录；执行状态仍由服务端决定。",{exact:true})).toBeVisible()
  await s.shot("unknown-reopened-key")
  const writes=s.posts.filter((p:any)=>p.path.endsWith("/approvals")) as any[]
  expect(writes).toHaveLength(2);expect(writes[1].body).toEqual(writes[0].body)
 })
})
