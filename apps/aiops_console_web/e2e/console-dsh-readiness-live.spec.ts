import { expect, test, type Page, type Request } from "@playwright/test"
import { readFile, writeFile } from "node:fs/promises"
import type { components } from "../src/api/schema"

type Analysis = components["schemas"]["DshAnalysisView"]
type ModelDetail = components["schemas"]["ModelProviderDetail"]
type ModelStatus = components["schemas"]["ModelProviderStatus"]
type RequestRecord = {
  source: "page" | "assertion"
  phase: string
  method: string
  path: string
  started_at: string
  action?: string
  status?: number
  request_id?: string
  error_code?: string
  duration_ms?: number
  failure?: string
}

function required(name: string) {
  const value = process.env[name]
  if (!value) throw new Error(`Missing explicit readiness handoff: ${name}`)
  return value
}

async function login(page: Page, username: string, password: string) {
  await page.goto("/chat")
  await page.getByLabel("用户名", {exact: true}).fill(username)
  await page.getByLabel("密码", {exact: true}).fill(password)
  await page.getByRole("button", {name: "登录", exact: true}).click()
  await expect(page.getByLabel("密码", {exact: true})).toHaveCount(0)
}

test("readiness: existing model settings drive native dsh on the authorized local K8s target", async ({page, context}, info) => {
  test.skip(process.env.AIOPS_DSH_READINESS_MODE !== "full", "requires P's explicit stable browser window")
  const revision = required("AIOPS_DSH_READINESS_REVISION")
  const epoch = required("AIOPS_DSH_READINESS_EPOCH")
  const profile = required("AIOPS_DSH_READINESS_PROFILE")
  const image = required("AIOPS_DSH_READINESS_IMAGE")
  const username = required("AIOPS_DSH_READINESS_USERNAME")
  const password = required("AIOPS_DSH_READINESS_PASSWORD")
  const adminUsername = required("AIOPS_DSH_READINESS_ADMIN_USERNAME")
  const adminPassword = required("AIOPS_DSH_READINESS_ADMIN_PASSWORD")
  const fixture = JSON.parse(await readFile(required("AIOPS_DSH_READINESS_FIXTURE"), "utf8"))
  const target = {
    deployment_target_id: fixture.deployment_target_id,
    service_id: fixture.service_id,
    cluster_id: fixture.cluster_id,
    namespace: fixture.namespace,
    workload_kind: "Deployment",
    workload_name: fixture.workload_name,
  }
  for (const value of Object.values(target)) expect(typeof value === "string" && value.length > 0).toBe(true)
  const targetLabel = `${target.cluster_id} / ${target.namespace} / Deployment / ${target.workload_name}`
  const selectionLabel = `${target.cluster_id} / ${target.namespace} / ${target.workload_name}`
  const records: RequestRecord[] = []
  const pending: Promise<unknown>[] = []
  const pageErrors: string[] = []
  const requestViolations: string[] = []
  const publicStatuses: ModelStatus[] = []
  const snapshots: Array<{phase: string; analysis: Analysis}> = []
  let phase = "model-settings"
  let detail: ModelDetail | undefined
  let id: string | undefined
  let passed = false
  const watch = (surface: Page) => {
    const index = new Map<Request, RequestRecord>()
    surface.on("pageerror", (error) => pageErrors.push(error.message))
    surface.on("request", (request) => {
      const url = new URL(request.url())
      if (/^\/(api|auth|internal)\//.test(url.pathname) && url.origin !== "http://127.0.0.1:4173") {
        requestViolations.push("API bypassed the Console Gateway proxy")
      }
      if (url.pathname.startsWith("/internal/")) requestViolations.push("Browser requested a service-only route")
      if (!/^\/api\/v1\/(chat\/|model-provider|admin\/model-provider)/.test(url.pathname)) return
      const input = request.method() === "POST" && url.pathname.endsWith("/analysis/inputs") ? request.postDataJSON() : null
      if (input) {
        for (const key of ["model_revision", "native_id", "actor_id", "user_id"]) {
          if (Object.hasOwn(input, key)) requestViolations.push(`Browser supplied ${key}`)
        }
      }
      const record: RequestRecord = {source: "page", phase, method: request.method(), path: url.pathname + url.search,
        started_at: new Date().toISOString(), ...(input?.action ? {action: input.action} : {})}
      records.push(record)
      index.set(request, record)
    })
    surface.on("response", (response) => {
      const record = index.get(response.request())
      if (!record) return
      record.status = response.status()
      pending.push(response.json().then((body) => {
        record.request_id = body.request_id
        record.error_code = body.error?.code
        if (record.path === "/api/v1/model-provider/status" && response.ok()) publicStatuses.push(body.model)
      }).catch(() => undefined))
    })
    surface.on("requestfinished", (request) => {
      const record = index.get(request)
      if (record) record.duration_ms = Math.round(Date.now() - Date.parse(record.started_at))
    })
    surface.on("requestfailed", (request) => {
      const record = index.get(request)
      if (record) record.failure = request.failure()?.errorText
    })
  }
  const inputs = () => records.filter((record) => record.path.endsWith("/analysis/inputs"))
  const read = async () => {
    const path = `/api/v1/chat/sessions/${encodeURIComponent(id!)}/analysis`
    const started = Date.now()
    const response = await page.request.get(path, {timeout: 15_000})
    const body = await response.json()
    records.push({source: "assertion", phase, method: "GET", path, status: response.status(), request_id: body.request_id,
      started_at: new Date(started).toISOString(), duration_ms: Date.now() - started})
    expect(response.status()).toBe(200)
    const analysis = body.analysis as Analysis
    snapshots.push({phase, analysis})
    return analysis
  }
  const submit = async (button: string, action: string) => {
    const previousCursor = snapshots.at(-1)?.analysis.cursor ?? null
    const [response] = await Promise.all([
      page.waitForResponse((response) => response.url().endsWith("/analysis/inputs") && response.request().method() === "POST"),
      page.getByRole("button", {name: button, exact: true}).click(),
    ])
    expect(response.status()).toBe(202)
    const body = await response.json()
    expect(body.submission).toMatchObject({action, admission: "submitted", model_revision: revision})
    await expect.poll(async () => {
      const value = await read()
      return value.execution === "completed" && value.cursor !== previousCursor
    }, {timeout: 45_000, intervals: [1000, 2000]}).toBe(true)
    await expect(page.getByRole("button", {name: "继续诊断（不重新取数）", exact: true})).toBeEnabled({timeout: 45_000})
    const analysis = await read()
    expect(analysis).toMatchObject({execution: "completed", resource_target: expect.objectContaining({
      target_id: target.deployment_target_id, service_id: target.service_id, resource_type: "k8s.deployment@1",
      identity: {cluster_id: target.cluster_id, namespace: target.namespace,
        workload_kind: target.workload_kind, workload_name: target.workload_name},
    }), model_revision: revision})
    expect(analysis.result?.text).toBeTruthy()
    await expect(page.getByText(`最近实际接受输入的模型版本：${revision}`, {exact: true})).toBeVisible()
    return analysis
  }
  watch(page)
  const adminContext = await context.browser()!.newContext({baseURL: "http://127.0.0.1:4173"})
  const admin = await adminContext.newPage()
  watch(admin)
  try {
    await login(admin, adminUsername, adminPassword)
    const detailResponse = admin.waitForResponse((response) => new URL(response.url()).pathname === "/api/v1/admin/model-provider" && response.request().method() === "GET")
    await admin.goto("/admin?section=ai&tab=model")
    const response = await detailResponse
    expect(response.status()).toBe(200)
    detail = (await response.json()).model_provider as ModelDetail
    expect(detail).toMatchObject({readiness: "ready", configuration_revision: revision,
      runtime: {state: "ready", active_model_revision: revision, runtime_epoch: epoch}})
    const modelRegion = admin.getByRole("region", {name: "Model Provider 状态", exact: true})
    await expect(modelRegion).toContainText(`当前配置版本：${revision}`)
    await expect(modelRegion).toContainText(`dsh 当前激活版本：${revision}`)
    await admin.screenshot({path: info.outputPath("model-settings-ready.png"), fullPage: true})
    await adminContext.close()

    phase = "empty"
    await login(page, username, password)
    await page.goto("/chat")
    await page.getByRole("button", {name: "新建诊断会话", exact: true}).click()
    await expect(page).toHaveURL(/\/chat\/[^/]+$/)
    id = new URL(page.url()).pathname.split("/").at(-1)!
    const empty = await read()
    expect(empty).toMatchObject({engine: "dsh", execution: "not_started", resource_target: null, cursor: null, profile_digest: null, model_revision: null})
    expect(records.some((record) => record.path.includes("/analysis/history"))).toBe(false)
    await expect.poll(() => publicStatuses.at(-1)).toMatchObject({readiness: "ready", configuration_revision: revision,
      runtime: {state: "ready", active_model_revision: revision, runtime_epoch: epoch}})
    await page.getByRole("combobox", {name: "诊断 Deployment"}).click()
    await page.getByRole("option", {name: selectionLabel, exact: true}).click()
    await expect(page.getByText(`读取范围：${targetLabel}`)).toBeVisible()

    phase = "start"
    const initial = await submit("读取此 Deployment 状态并开始诊断", "start")
    expect(initial.profile_digest).toBe(profile)
    expect(initial.result?.fact_refs.length).toBeGreaterThan(0)
    await expect(page.getByRole("region", {name: "原生事件历史", exact: true}).locator("li").first()).toBeVisible()
    await page.getByRole("button", {name: "查看最近轨迹", exact: true}).click()
    await expect(page.getByRole("region", {name: "原生调用轨迹", exact: true}).locator("li").first()).toBeVisible()

    phase = "read-only-refresh"
    await page.reload()
    await expect(page.getByText(targetLabel, {exact: true})).toBeVisible()
    await expect(page.getByRole("region", {name: "原生分析结果", exact: true})).toBeVisible()
    await page.getByRole("button", {name: "刷新状态与历史", exact: true}).click()
    await expect(page.getByRole("button", {name: "刷新状态与历史", exact: true})).toBeEnabled()
    await page.waitForTimeout(2300)
    const afterRefresh = await read()
    expect(afterRefresh).toMatchObject({cursor: initial.cursor, result: initial.result, model_revision: revision})
    expect(afterRefresh.resource_target).toEqual(initial.resource_target)
    expect(inputs().map((input) => input.action)).toEqual(["start"])

    phase = "continue"
    const continued = await submit("继续诊断（不重新取数）", "continue")
    expect(continued.cursor).not.toBe(initial.cursor)
    phase = "confirm-query"
    await page.getByRole("button", {name: "再次读取此 Deployment 状态并继续", exact: true}).click()
    await page.getByRole("button", {name: "取消", exact: true}).click()
    expect(inputs()).toHaveLength(2)
    await page.getByRole("button", {name: "再次读取此 Deployment 状态并继续", exact: true}).click()
    await expect(page.getByRole("dialog")).toContainText(targetLabel)
    const final = await submit("确认读取并继续", "confirm_query")
    expect(final.cursor).not.toBe(continued.cursor)
    expect(inputs().map((input) => input.action)).toEqual(["start", "continue", "confirm_query"])
    expect(records.filter((record) => record.path.startsWith("/api/v1/admin/model-provider") && record.method !== "GET")).toEqual([])
    expect(records.filter((record) => /\/(messages|attachments|events\/stream|handoffs|branches)(\/|\?|$)/.test(record.path))).toEqual([])
    expect(requestViolations).toEqual([])
    expect(pageErrors).toEqual([])
    await page.screenshot({path: info.outputPath("dsh-k8s-frozen-target-revision.png"), fullPage: true})
    passed = true
  } finally {
    await adminContext.close()
    await Promise.allSettled(pending)
    await writeFile(info.outputPath("console-live-result.json"), JSON.stringify({
      passed, scope: "real Console/Gateway/HTTPS runtime/native dsh/local Kubernetes; deterministic model fixture, no external model claim",
      gateway: process.env.AIOPS_DSH_READINESS_GATEWAY, image, expected: {revision, epoch, profile, target},
      id, detail, publicStatuses, snapshots, pageErrors, requestViolations, records,
      expected_operations: {model_admin_mutations: 0, explicit_inputs: 3, connector_reads: 2}, counter_verification_owner: "P",
    }, null, 2))
  }
})
