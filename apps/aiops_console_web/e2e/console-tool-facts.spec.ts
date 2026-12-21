import { expect, test, type Locator, type Page, type Request, type Route, type TestInfo } from "@playwright/test"
import { writeFile } from "node:fs/promises"
import type { components } from "../src/api/schema"
type Accepted = components["schemas"]["DshFactsResponse"]["facts"][number]
type Context = components["schemas"]["DshFactContext"]
const now = "2026-11-05T01:00:00Z"
const target: components["schemas"]["DshResourceTarget"] = {target_id: "ui2-target", resource_type: "k8s.deployment@1", identity: {cluster_id: "ui2-cluster", namespace: "ui2", workload_kind: "Deployment", workload_name: "checkout"}, environment: "test", team_id: "ui2-team", service_id: "ui2-service", context: {cluster_name: "UI2", team_name: "UI2 team", service_name: "Checkout"}}
const types = [{type_revision: target.resource_type, location: "cluster", identity_key: ["cluster_id", "namespace", "workload_kind", "workload_name"], display: {label: "Deployment", icon: "server", category: "Kubernetes", title: "{cluster_name} / {identity.namespace} / {identity.workload_kind} / {identity.workload_name}", subtitle: "{team_name} / {service_name}", list_fields: [], detail_fields: []}}]
function generic(id = "generic", name = "checkout"): Accepted {
  return {tool_revision: "k8s_pods@3", fact: {fact_id: id, tool_revision: "k8s_pods@3", resource_type: target.resource_type, target_id: target.target_id, binding_fingerprint: "frozen", observed_at: now, source: {provider_kind: "builtin", ref: "k8s_pods@3"}, gaps: ["owner_unresolved"], data: {name, ready: false, count: 2, note: "<img src=x onerror=window.ui2Unsafe=true> https://untrusted.invalid/ " + "原始文本".repeat(100), pods: [{name: "checkout-0", ready: false}, {name: "checkout-1", ready: true}], samples: [{time: now, value: 1}, {time: "2026-11-05T01:01:00Z", value: 3}]}}, display: {title: "Pods {data.name}", summary: "计数 {data.count}", severity: [{when: {path: "data.ready", op: "eq", value: false}, level: "warning"}], sections: [
    {type: "kv", title: "状态", fields: [{path: "data.count", label: "Count", format: "number"}, {path: "data.ready", label: "Ready", format: "boolean"}]},
    {type: "table", title: "Pod 表", rows: "data.pods[]", columns: [{path: "name", label: "Pod", format: "mono"}, {path: "ready", label: "Ready", format: "boolean"}], severity: [{when: {path: "ready", op: "eq", value: false}, level: "critical"}]},
    {type: "list", title: "Pod 列表", rows: "data.pods[]", fields: [{path: "name", label: "Pod", format: "text"}], max_rows: 1},
    {type: "series", title: "样本", rows: "data.samples[]", time: "time", value: "value"},
    {type: "text", title: "原始文字", path: "data.note"},
  ]}}
}
function observed(kind: "metrics" | "logs" | "topology"): Accepted {
  const common = {fact_id: kind, deployment_target_id: target.target_id, binding_fingerprint: "frozen", observed_at: now, source: {integration_id: kind, integration_revision: "integration-7", capability_version: "v1"}, scope: {cluster_id: "ui2-cluster", namespace: "ui2", deployment: "checkout"}, query: {rendered_digest: "digest", start: now, end: now}, gaps: ["owner_coverage_limited" as const]}
  if (kind === "metrics") return {tool_revision: "prometheus_metrics@7", fact: {...common, query_type: "prometheus.metric.v1", data: {metric: "pod_ready", unit: "bool", window: {start: now, end: now, step_seconds: 15}, series: [{pod: "checkout-0", first: [1, 0], last: [2, 1], sample_count: 2}], series_count: 1, omitted_series: 0}}, display: {title: "Metrics", sections: [{type: "table", rows: "data.series[]", columns: [{path: "sample_count", label: "Sample count", format: "number"}]}]}}
  if (kind === "logs") return {tool_revision: "loki_logs@4", fact: {...common, query_type: "loki.logs.v1", data: {window: {start: now, end: now}, lines: [{ts: now, pod: "checkout-0", container: "api", line: "retained log <script>unsafe</script>"}], effective_limit: 1, returned_by_backend: 1, limit_reached: false, backend_truncated: false, omitted_lines: 0, truncated_lines: 0, redacted_lines: 0}}, display: {title: "Logs", sections: [{type: "list", rows: "data.lines[]", fields: [{path: "line", label: "Line", format: "text"}]}]}}
  return {tool_revision: "service_topology@2", fact: {...common, query_type: "topology.service.v1", data: {nodes: [{name: "checkout"}]}}, display: {title: "Topology", sections: [{type: "list", rows: "data.nodes[]", fields: [{path: "name", label: "Node", format: "text"}]}]}}
}
const allFacts = [generic(), observed("metrics"), observed("logs"), observed("topology")]
const context = (ids: string[], input: string | null, relation: "same_input" | "historical" | "unknown" = "same_input"): Context => ({input_operation_id: input, references: ids.map((id) => ({fact_id: id, origin_input_id: relation === "unknown" ? null : relation === "historical" ? "original-input" : input, observed_at: id === "missing" ? null : now, relation}))})
const session = (id: string) => ({id, engine: "dsh", title: id === "ui2-general" ? "UI2 通用 Chat" : "UI2 资源 Chat", created_at: 1, updated_at: 1, expires_at: null, message_count: 2, pinned: false, archived: false, title_manual: false, selected_scope: null, messages: [], current_branch_head_id: null, event_cursor: 0})
const incident: components["schemas"]["Incident"] = {id: "ui2-incident", title: "UI2 事实展示", severity: "high", status: "active", lifecycle_state: "firing", binding_status: "bound", origin: "alert", cluster_id: "ui2-cluster", cluster_name: "UI2", environment: "test", namespace: "ui2", alertname: "Unavailable", workload_name: "checkout", service_name: "Checkout", team_name: "UI2 team", signal_count: 1, diagnosis_outcome: null, evidence_gate_status: null, evidence_revision: 1, resolved_at: null, reopened_at: null, created_at: 1, updated_at: 1}

// A retained wide result and the original long source metadata exercise the full Workbench layout.
const wideResult = "原始证据摘要保留 " + JSON.stringify({available_replicas: 1, conditions: [], generation: 1, observed_generation: 1, ready_replicas: 1, resource_version: "frozen-read-only-revision", uid: "synthetic-deployment-checkout", workload_kind: "Deployment", workload_name: "checkout", retained_detail: "synthetic-read-only-result/".repeat(12)})
const cancelledFactRead = "GET /api/v1/investigations/ui2-investigation/analysis/facts net::ERR_ABORTED"
const revokedFactRead = "Failed to load resource: the server responded with a status of 403 (Forbidden)"
type ExpectedFailure = "one deliberately cancelled old-input GET: net::ERR_ABORTED" | "one deliberately revoked facts GET: HTTP 403 console error"

async function fixture(page: Page, info: TestInfo) {
  const errors: string[] = [], uncontrolled: string[] = [], requests: string[] = [], failures: string[] = []
  const consoleErrors: string[] = [], pageErrors: string[] = [], expectedErrors: string[] = [], expectedRequestFailures: string[] = []
  page.on("console", (message) => { if (message.type() === "error") { consoleErrors.push(message.text()); errors.push(message.text()) } })
  page.on("pageerror", (error) => { pageErrors.push(error.message); errors.push(error.message) })
  page.on("requestfailed", (request) => failures.push(request.method() + " " + new URL(request.url()).pathname + " " + request.failure()?.errorText))
  const network: {id: number; method: string; url: string; started: number; terminal?: string; ended?: number; status?: number; body?: string; bytes?: number; bodyError?: string}[] = []
  const byRequest = new Map<Request, typeof network[number]>(), bodyJobs = new Set<Promise<void>>()
  page.on("request", (request) => { const row = {id: network.length + 1, method: request.method(), url: request.url(), started: Date.now()}; network.push(row); byRequest.set(request, row) })
  page.on("requestfinished", (request) => { const row = byRequest.get(request); if (row) { row.terminal = "finished"; row.ended = Date.now() } })
  page.on("requestfailed", (request) => { const row = byRequest.get(request); if (row) { row.terminal = "failed"; row.ended = Date.now() } })
  page.on("response", (response) => {
    const row = byRequest.get(response.request())
    if (!row) return
    row.status = response.status(); row.body = "pending"
    const job = (async () => { try { row.bytes = (await response.body()).length; row.body = "complete" } catch (error) { row.body = "failed"; row.bodyError = String(error) } })()
    bodyJobs.add(job); void job.finally(() => bodyJobs.delete(job))
  })
  const close: {phase: string; at: number; pending: number[]; bodyJobs: number; error?: string}[] = []
  let revision = 1, empty = false, malformed = false, denied = false
  let hold = false, release: (() => void) | undefined
  const expectedFailures: ExpectedFailure[] = []
  const assertObserved = (phase: string) => {
    expect(pageErrors, phase + ": unexpected pageerror").toEqual([])
    expect(consoleErrors, phase + ": exact console errors").toEqual(expectedErrors)
    expect(errors, phase + ": complete error observation").toEqual(expectedErrors)
    expect(failures, phase + ": exact failed requests").toEqual(expectedRequestFailures)
    expect(uncontrolled, phase + ": uncontrolled requests").toEqual([])
    expect(requests.every((request) => request.startsWith("GET ")), phase + ": GET-only business requests").toBe(true)
  }
  const evidence = () => writeFile(info.outputPath("fixture-evidence.json"), JSON.stringify({fixture: true, realGateway: false, requests, errors, consoleErrors, pageErrors, failures, uncontrolled, expectedFailures, expectedErrors, expectedRequestFailures, network, close, bodyJobs: bodyJobs.size, pageClosed: page.isClosed()}, null, 2))
  const batchIds = Array.from({length: 23}, (_, i) => "batch-" + String(i).padStart(2, "0"))
  const workbench = (): components["schemas"]["WorkbenchResponse"] => ({request_id: "ui2", incident, resource_context: {cluster_id: "ui2-cluster", cluster_name: "UI2", environment: "test", runtime_status: "online", namespace: "ui2", workload_kind: "Deployment", workload_name: "checkout", deployment_target_id: target.target_id, service_id: target.service_id, service_name: "Checkout", team_id: target.team_id, resource_binding_id: "binding", binding_revision: 1}, alert_signals: [], investigation: {id: "ui2-investigation", sequence: 1, status: "completed", model_revision: null, created_at: 1, updated_at: 1}, evidence_steps: [
    {id: "step", sequence: 1, purpose: "已接受工具事实", source: "k8s", scope: {cluster_id: "ui2-cluster", namespace: "ui2", workload_kind: "Deployment", workload_name: "checkout"}, state: "partial", result: wideResult, impact: "原始 impact", evidence_references: [...allFacts.map((f) => f.fact.fact_id), "preflight", ...batchIds], missing_guidance: "缺少部分事实", observed_at: 1, expires_at: 9999999999, attempt_started_at: 1, attempt_finished_at: 2},
    {id: "failed", sequence: 2, purpose: "失败取证", source: "k8s", scope: {cluster_id: "ui2-cluster", namespace: "ui2", workload_kind: "Deployment", workload_name: "checkout"}, state: "failed", result: null, impact: "无观测", evidence_references: [], missing_guidance: "读取失败", observed_at: null, expires_at: null, attempt_started_at: 1, attempt_finished_at: 2}], judgment: null, recommended_actions: [], change_requests: [], recovery_observation: null, responsibility: {status: "assigned", team_id: target.team_id, team_name: "UI2 team"}, actor_capabilities: ["view_incident"], snapshot_revision: "1", event_cursor: 0})
  await page.route("**/*", async (route: Route) => {
    const request = route.request(), url = new URL(request.url())
    if (url.origin !== new URL(info.project.use.baseURL!).origin) { uncontrolled.push(url.origin); return route.abort() }
    if (!/^\/(api|auth)\//.test(url.pathname)) return route.continue()
    requests.push(request.method() + " " + url.pathname + url.search)
    const json = (body: unknown) => route.fulfill({status: 200, contentType: "application/json", body: JSON.stringify(body)})
    if (request.method() !== "GET") { uncontrolled.push(request.method() + " " + url.pathname); return route.abort() }
    if (url.pathname === "/api/v1/actor") return json({actor: {id: "ui2-user", username: "fixture", display_name: "UI2 fixture", roles: ["sre"], capabilities: ["view_incident"], is_platform_administrator: false}})
    if (url.pathname === "/api/v1/resources") return json({request_id: "ui2", can_administer: false, clusters: [], services: [], resource_targets: [{...target, availability: "available"}], resource_candidates: []})
    if (url.pathname === "/api/v1/resource-types") return json({resource_types: types})
    if (url.pathname === "/api/v1/incidents") return json({incidents: [incident]})
    if (url.pathname === "/api/v1/chat/sessions") return json({chat_sessions: [session("ui2-resource"), session("ui2-general")]})
    if (/^\/api\/v1\/chat\/sessions\/ui2-(resource|general)$/.test(url.pathname)) return json({chat_session: session(url.pathname.split("/").at(-1)!)})
    if (url.pathname.endsWith("/attachments")) return json({attachments: []})
    if (url.pathname === "/api/v1/model-provider/status") return json({model: {readiness: "not_ready", configuration: "absent", configuration_revision: null, verification: {operation_id: null, state: "unverified", revision: null, checked_at: null, reason_code: "not_configured"}, availability: {state: "unknown", observed_at: null, reason_code: null}, runtime: {state: "unconfigured", active_model_revision: null, runtime_epoch: "fixture"}}})
    const chat = /\/chat\/sessions\/(ui2-(?:resource|general))\/analysis/.exec(url.pathname)?.[1]
    if (url.pathname.endsWith("/analysis/facts")) {
      const ids = url.searchParams.get("ids")!.split(",")
      const investigation = url.pathname.includes("/investigations/")
      expect(ids.length).toBeLessThanOrEqual(investigation ? 20 : 100)
      expect(new Set(ids).size).toBe(ids.length)
      if (investigation) { expect(url.searchParams.get("input_operation_id")).toBe("investigation-input-" + revision); expect(url.searchParams.has("view")).toBe(false) }
      else expect(url.searchParams.get("view")).toMatch(/^(input|history)$/)
      if (denied) return route.fulfill({status: 403, contentType: "application/json", body: JSON.stringify({error: {code: "forbidden", message: "private-upstream"}})})
      const facts = empty ? [] : ids.flatMap((id) => id.startsWith("batch-") ? [{...generic(id, id), display: {title: id, sections: []}}] : allFacts.filter((f) => f.fact.fact_id === id))
      const input = url.searchParams.get("input_operation_id")
      const body = {request_id: "facts", facts, fact_context: context(facts.map((f) => f.fact.fact_id), malformed ? "wrong-input" : input, input ? "same_input" : "unknown")}
      if (hold) {
        hold = false
        body.facts = facts.map((fact) => ({...fact, display: {...fact.display, title: "DELAYED OLD PAYLOAD"}}))
        await new Promise<void>((resolve) => { release = resolve })
      }
      return json(body)
    }
    if (chat && url.pathname.endsWith("/history")) return json({history: {chat_session_id: chat, events: [{seq: 0, type: "input", time: now, display: {summary: "已存输入", text: "只读查看"}}, {seq: 1, type: "answer", time: now, display: {summary: "历史回答", text: "已存回答", fact_refs: ["generic", "missing"]}, fact_context: context(["generic", "missing"], "older", "historical")}], next_cursor: null, has_more: false}})
    if (chat && url.pathname.endsWith("/analysis")) return json({analysis: {chat_session_id: chat, engine: "dsh", resource_target: chat === "ui2-resource" ? target : null, execution: "completed", cursor: "chat-cursor-" + revision, profile_digest: "a".repeat(64), model_revision: null, evidence_budget: null, incomplete_reason: null, latest_submission: {input_id: "chat-input-" + revision, chat_session_id: chat, model_revision: null, action: "continue", admission: "submitted"}, result: {text: "模型文本不构成事实", fact_refs: allFacts.map((f) => f.fact.fact_id), fact_context: context(allFacts.map((f) => f.fact.fact_id), "chat-input-" + revision)}}})
    if (url.pathname === "/api/v1/incidents/ui2-incident/workbench") return json(workbench())
    if (url.pathname === "/api/v1/investigations/ui2-investigation/analysis") return json({analysis: {investigation_id: "ui2-investigation", applicable: true, engine: "dsh", start_policy: "automatic_alert", execution: "completed", cursor: "cursor-" + revision, resource_target: target, latest_submission: {input_id: "investigation-input-" + revision, investigation_id: "ui2-investigation", model_revision: null, action: "start", admission: "submitted", error_code: null, expected_result_schema: "investigation.v2", evidence_generation: "gateway_attempt_v1", producer_digest: "a".repeat(64), publication: "published"}, allowed_actions: [], error_code: null, result_projected: true, legacy_terminal: null}})
    if (url.pathname === "/api/v1/investigations/ui2-investigation/events") return json({events: [], next_cursor: 0, has_more: false})
    if (url.pathname.endsWith("/events/stream")) return route.fulfill({status: 200, contentType: "text/event-stream", body: "event: terminal\ndata: {}\n\n"})
    uncontrolled.push(url.pathname); return route.abort()
  })
  return {requests, errors, failures, uncontrolled, next: () => { revision++; empty = false }, missing: () => { empty = true }, malformed: () => { malformed = true }, deny: () => { denied = true },
    holdNext: () => { hold = true }, isHeld: () => Boolean(release), release: () => { release?.(); release = undefined },
    expectFailure: (label: ExpectedFailure) => {
      expectedFailures.push(label)
      if (label === "one deliberately cancelled old-input GET: net::ERR_ABORTED") expectedRequestFailures.push(cancelledFactRead)
      else expectedErrors.push(revokedFactRead)
    },
    assertObserved,
    finish: async () => {
      release?.()
      close.push({phase: "before", at: Date.now(), pending: network.filter((row) => !row.terminal).map((row) => row.id), bodyJobs: bodyJobs.size})
      try { if (!page.isClosed()) await page.close(); await Promise.all([...bodyJobs]) }
      catch (error) { close.push({phase: "error", at: Date.now(), pending: [], bodyJobs: bodyJobs.size, error: String(error)}); throw error }
      finally {
        close.push({phase: "after", at: Date.now(), pending: network.filter((row) => !row.terminal).map((row) => row.id), bodyJobs: bodyJobs.size})
        await evidence()
        assertObserved("after page close")
        expect(network.filter((row) => !row.terminal), "complete browser request terminals").toEqual([])
        expect(network.filter((row) => row.status !== undefined && row.body !== "complete"), "complete response bodies").toEqual([])
        expect(bodyJobs.size, "no body observations left after close").toBe(0)
      }
    }}
}
async function capture(page: Page, info: TestInfo, name: string, state: Awaited<ReturnType<typeof fixture>>) {
  await page.screenshot({path: info.outputPath(name + ".png"), fullPage: true})
  if (name.includes("investigation")) await page.getByRole("region", {name: "证据步骤（Evidence Steps）", exact: true}).screenshot({path: info.outputPath(name + "-evidence.png")})
  const size = await page.evaluate(() => ({width: innerWidth, content: document.documentElement.scrollWidth}))
  expect(size.content, "page horizontal overflow").toBeLessThanOrEqual(size.width)
  state.assertObserved("after capture " + name)
}


async function readableText(locator: Locator, page: Page, info: TestInfo, label: string) {
  await locator.scrollIntoViewIfNeeded()
  const geometry = await locator.evaluate((element) => {
    const rect = (r: DOMRect) => ({left: r.left, right: r.right, top: r.top, bottom: r.bottom, width: r.width, height: r.height})
    let clip = {left: 0, right: innerWidth, top: 0, bottom: innerHeight}
    const ancestors = []
    for (let parent = element.parentElement; parent; parent = parent.parentElement) {
      const box = parent.getBoundingClientRect(), style = getComputedStyle(parent)
      const bounds = {left: box.left + parent.clientLeft, right: box.left + parent.clientLeft + parent.clientWidth, top: box.top + parent.clientTop, bottom: box.top + parent.clientTop + parent.clientHeight}
      const clipsX = /^(auto|scroll|hidden|clip|overlay)$/.test(style.overflowX), clipsY = /^(auto|scroll|hidden|clip|overlay)$/.test(style.overflowY)
      if (clipsX) { clip.left = Math.max(clip.left, bounds.left); clip.right = Math.min(clip.right, bounds.right) }
      if (clipsY) { clip.top = Math.max(clip.top, bounds.top); clip.bottom = Math.min(clip.bottom, bounds.bottom) }
      ancestors.push({tag: parent.tagName, slot: parent.getAttribute("data-slot"), label: parent.getAttribute("aria-label"), rect: rect(box), bounds, clientWidth: parent.clientWidth, scrollWidth: parent.scrollWidth, scrollLeft: parent.scrollLeft, overflowX: style.overflowX, overflowY: style.overflowY, transform: style.transform, clipPath: style.clipPath})
    }
    const characters = [], walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT)
    let node: Node | null
    while ((node = walker.nextNode())) {
      const text = node.textContent ?? ""
      for (let offset = 0; offset < text.length;) {
        const character = String.fromCodePoint(text.codePointAt(offset)!)
        if (character.trim()) {
          const range = document.createRange(); range.setStart(node, offset); range.setEnd(node, offset + character.length)
          for (const r of range.getClientRects()) if (r.width && r.height) characters.push({character, rect: rect(r), inside: r.left >= clip.left - 0.5 && r.right <= clip.right + 0.5 && r.top >= clip.top - 0.5 && r.bottom <= clip.bottom + 0.5})
        }
        offset += character.length
      }
    }
    return {text: element.textContent, rect: rect(element.getBoundingClientRect()), clip, ancestors, characters, clipped: characters.filter((character) => !character.inside)}
  })
  await writeFile(info.outputPath(label + "-range.json"), JSON.stringify(geometry, null, 2))
  await page.screenshot({path: info.outputPath(label + ".png")})
  expect(geometry.characters.length, label + ": actual text Range boxes").toBeGreaterThan(0)
  expect(geometry.ancestors.filter((ancestor) => ancestor.transform !== "none" || ancestor.clipPath !== "none"), label + ": supported rectangular clip chain").toEqual([])
  expect(geometry.clipped, label + ": text clipped by viewport or ancestor").toEqual([])
}
async function evidenceReadability(page: Page, info: TestInfo, state: Awaited<ReturnType<typeof fixture>>, phase: string) {
  const evidence = page.getByRole("region", {name: "证据步骤（Evidence Steps）", exact: true})
  const card = evidence.getByLabel("工具事实 generic", {exact: true})
  await page.evaluate(() => document.fonts.ready.then(() => undefined))
  await readableText(card.locator("h4"), page, info, phase + "-title")
  for (const [name, label] of [["revision", "工具 revision"], ["observed", "观测时间"], ["source", "来源"]]) {
    await readableText(card.locator("dl > div").filter({hasText: label}).locator("dd"), page, info, phase + "-" + name)
  }
  const origin = card.locator("..").getByRole("list", {name: "事实引用与来源"}).locator("li").filter({hasText: /^generic ·/})
  await readableText(origin, page, info, phase + "-origin")
  state.assertObserved("after readable text " + phase)
}

test("UI2 fixture: resource Chat five cards, original history, safe expansion and reload", async ({page}, info) => {
  const state = await fixture(page, info)
  try {
    await page.goto("/chat/ui2-resource")
    const result = page.getByRole("region", {name: "原生分析结果", exact: true})
    const card = result.getByLabel("工具事实 generic", {exact: true})
    await expect(card).toContainText("k8s_pods@3")
    for (const text of ["Pod 表", "Pod 列表", "样本数", "原始文字", "警告", "严重", "owner_unresolved"]) await expect(card).toContainText(text)
    for (const revision of ["prometheus_metrics@7", "loki_logs@4", "service_topology@2"]) await expect(result).toContainText(revision)
    await expect(result).not.toContainText("在途缺口")
    await expect(result).toContainText("integration-7")
    await expect(page.getByRole("region", {name: "原生事件历史"})).toContainText("历史复用")
    await expect(page.getByRole("region", {name: "原生事件历史"})).toContainText("original-input")
    await capture(page, info, "01-resource-five-sections", state)
    const summary = card.locator("details summary").first()
    await summary.focus(); await summary.press("Enter")
    await expect(summary).toBeFocused()
    expect(await summary.evaluate((element) => getComputedStyle(element).boxShadow)).not.toBe("none")
    await expect(card.locator("details").first()).toHaveAttribute("open", "")
    await expect(card.locator("img,script,iframe,a[href^='http']")).toHaveCount(0)
    expect(await page.evaluate(() => (window as Window & {ui2Unsafe?: boolean}).ui2Unsafe)).toBeUndefined()
    await capture(page, info, "02-keyboard-expanded-text", state)
    await summary.press("Enter")
    state.next()
    await page.getByRole("button", {name: "刷新状态与历史", exact: true}).click()
    await expect.poll(() => state.requests.some((r) => r.includes("input_operation_id=chat-input-2"))).toBe(true)
    await expect(page.getByText("正在读取展示数据…", {exact: true})).toHaveCount(0)
    await page.reload(); await expect(result).toContainText("Pods checkout")
    await capture(page, info, "03-new-input-reload", state)
    expect(state.uncontrolled).toEqual([]); expect(state.errors).toEqual([]); expect(state.failures).toEqual([])
    expect(state.requests.every((r) => r.startsWith("GET "))).toBe(true)
  } finally { await state.finish() }
})

test("UI2 fixture: general Chat details and investigation exact-input batches remain read only", async ({page}, info) => {
  const state = await fixture(page, info)
  try {
    await page.goto("/chat/ui2-general")
    await page.getByText("分析详情", {exact: true}).click()
    const status = page.getByRole("region", {name: "对话状态", exact: true})
    for (const revision of ["k8s_pods@3", "prometheus_metrics@7", "loki_logs@4", "service_topology@2"]) await expect(status).toContainText(revision)
    await expect(status).toContainText("历史复用")
    await capture(page, info, "01-general-chat-details", state)
    await page.goto("/incidents/ui2-incident")
    const evidence = page.getByRole("region", {name: "证据步骤（Evidence Steps）", exact: true})
    await expect(evidence).toContainText("Pods checkout")
    for (const revision of ["k8s_pods@3", "prometheus_metrics@7", "loki_logs@4", "service_topology@2"]) await expect(evidence).toContainText(revision)
    await expect(evidence).toContainText("原始证据摘要保留")
    await expect(evidence).toContainText("原采集输入：investigation-input-1")
    await expect(evidence).toContainText("本轮采集")
    await expect(evidence).toContainText("尚无观测，未获取证据")
    await expect(evidence).toContainText("preflight · 未获取展示数据")
    await expect(evidence).toContainText("部分事实引用尚未加载展示数据")
    const factReads = () => state.requests.filter((r) => r.includes("/investigations/") && r.includes("/analysis/facts"))
    expect(factReads()).toHaveLength(1)
    await evidenceReadability(page, info, state, "02-default-scroll")
    const tableViewport = evidence.getByLabel("证据步骤表格，可横向滚动", {exact: true})
    await tableViewport.focus()
    await expect(tableViewport).toBeFocused()
    if (info.project.name === "mobile-390") {
      await tableViewport.press("ArrowRight")
      await expect.poll(() => tableViewport.evaluate((element) => element.scrollLeft)).toBeGreaterThan(0)
      await tableViewport.press("ArrowRight")
      const card = evidence.getByLabel("工具事实 generic", {exact: true})
      expect(await card.evaluate((element) => element.getBoundingClientRect().width)).toBeGreaterThan(280)
      await page.screenshot({path: info.outputPath("02-mobile-table-inner-scroll.png")})
    }
    await evidenceReadability(page, info, state, "02-after-focus-keyboard")
    await capture(page, info, "02-investigation-first-batch", state)
    await evidence.getByRole("button", {name: "加载后续事实"}).click()
    await expect.poll(() => factReads().length).toBe(2)
    await expect(evidence.getByRole("button", {name: "加载后续事实"})).toHaveCount(0)
    await capture(page, info, "03-explicit-second-batch", state)
    state.missing()
    await evidence.getByRole("button", {name: "刷新展示数据"}).click()
    await expect(evidence.getByLabel("工具事实 generic", {exact: true})).toHaveCount(0)
    await expect(evidence).toContainText("generic · 未获取展示数据")
    await capture(page, info, "04-payload-withheld-no-stale-card", state)
    state.next()
    await page.getByRole("button", {name: "刷新分析状态", exact: true}).click()
    await expect(evidence).toContainText("Pods checkout")
    expect(factReads().at(-1)).toContain("input_operation_id=investigation-input-2")
    await capture(page, info, "05-new-investigation-input", state)
    state.malformed()
    await evidence.getByRole("button", {name: "刷新展示数据"}).click()
    await expect(evidence).toContainText("展示数据暂不可读")
    await expect(evidence.getByLabel("工具事实 generic", {exact: true})).toHaveCount(0)
    await expect(evidence).toContainText("原始证据摘要保留")
    await capture(page, info, "06-foreign-context-withheld", state)
    expect(state.uncontrolled).toEqual([]); expect(state.errors).toEqual([]); expect(state.failures).toEqual([])
    expect(state.requests.every((r) => r.startsWith("GET "))).toBe(true)
  } finally { await state.finish() }
})

test("UI2 fixture: cancelled old input and revoked payload never restore cards", async ({page}, info) => {
  const state = await fixture(page, info)
  try {
    await page.goto("/incidents/ui2-incident")
    const evidence = page.getByRole("region", {name: "证据步骤（Evidence Steps）", exact: true})
    await expect(evidence).toContainText("Pods checkout")
    state.holdNext()
    await evidence.getByRole("button", {name: "刷新展示数据"}).click()
    await expect.poll(state.isHeld).toBe(true)
    state.next()
    await page.getByRole("button", {name: "刷新分析状态", exact: true}).click()
    await expect.poll(() => state.requests.some((r) => r.includes("input_operation_id=investigation-input-2"))).toBe(true)
    await expect(evidence).toContainText("Pods checkout")
    state.release()
    await expect.poll(() => state.failures.length).toBe(1)
    expect(state.failures[0]).toBe(cancelledFactRead)
    state.expectFailure("one deliberately cancelled old-input GET: net::ERR_ABORTED")
    await expect(evidence).not.toContainText("DELAYED OLD PAYLOAD")
    await capture(page, info, "01-cancelled-input-isolated", state)
    state.deny()
    await evidence.getByRole("button", {name: "刷新展示数据"}).click()
    await expect(evidence).toContainText("展示数据暂不可读")
    await expect(evidence.getByLabel("工具事实 generic", {exact: true})).toHaveCount(0)
    await expect(evidence).not.toContainText("private-upstream")
    await expect(evidence).toContainText("原始证据摘要保留")
    await expect.poll(() => state.errors.length).toBe(1)
    expect(state.errors[0]).toBe(revokedFactRead)
    state.expectFailure("one deliberately revoked facts GET: HTTP 403 console error")
    await capture(page, info, "02-revoked-investigation-payload", state)
    expect(state.uncontrolled).toEqual([])
    expect(state.failures).toHaveLength(1)
    expect(state.requests.every((r) => r.startsWith("GET "))).toBe(true)
  } finally { state.release(); await state.finish() }
})
