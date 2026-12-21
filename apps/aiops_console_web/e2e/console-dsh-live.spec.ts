import { expect, test, type Page, type TestInfo } from "@playwright/test"
import { writeFile } from "node:fs/promises"
import type { components } from "../src/api/schema"

// Opt-in I1 only: actual Gateway login/cookie/CSRF/DB and HTTPS runtime/native dsh.
// The model and Deployment/Connector responses are explicitly local deterministic fixtures.
const mode = process.env.AIOPS_DSH_I1_MODE
const password = process.env.AIOPS_DSH_I1_PASSWORD
const expectedTarget = "cluster-local-i1 / local-fixture / Deployment / checkout-local-fixture"
type Analysis = components["schemas"]["DshAnalysisView"]

async function login(page: Page, username: string, secret: string) {
  await page.goto("/chat")
  await page.getByLabel("用户名", {exact: true}).fill(username)
  await page.getByLabel("密码", {exact: true}).fill(secret)
  await page.getByRole("button", {name: "登录", exact: true}).click()
  await expect(page.getByLabel("密码", {exact: true})).toHaveCount(0)
  await page.goto("/chat")
}

function audit(page: Page) {
  const requests: Array<{method: string; path: string; action?: string}> = []
  page.on("request", (request) => {
    const url = new URL(request.url())
    if (!url.pathname.startsWith("/api/v1/chat/")) return
    const body = request.method() === "POST" && request.postData() ? request.postDataJSON() : null
    requests.push({method: request.method(), path: url.pathname + url.search, ...(body?.action ? {action: body.action} : {})})
  })
  return {
    requests,
    inputs: () => requests.filter((request) => request.path.endsWith("/analysis/inputs")),
    legacy: () => requests.filter((request) => /\/(messages|attachments|events\/stream|handoffs|branches)(\/|\?|$)/.test(request.path)),
  }
}

async function createAndSelect(page: Page) {
  await page.getByRole("button", {name: "新建诊断会话", exact: true}).click()
  await expect(page).toHaveURL(/\/chat\/[^/]+$/)
  await expect(page.getByText("尚未开始", {exact: true})).toBeVisible()
  const id = new URL(page.url()).pathname.split("/").at(-1)!
  const read = async () => {
    const response = await page.request.get(`/api/v1/chat/sessions/${encodeURIComponent(id)}/analysis`)
    expect(response.status()).toBe(200)
    return (await response.json()).analysis as Analysis
  }
  const empty = await read()
  expect(empty).toMatchObject({engine: "dsh", target: null, execution: "not_started", cursor: null, profile_digest: null})
  await page.getByRole("combobox", {name: "诊断 Deployment"}).click()
  await page.getByRole("option", {name: "cluster-local-i1 / local-fixture / checkout-local-fixture", exact: true}).click()
  await expect(page.getByText(/读取范围：cluster-local-i1/)).toBeVisible()
  return {id, read, empty}
}

async function clickInput(page: Page, button: string) {
  const [response] = await Promise.all([
    page.waitForResponse((response) => response.url().endsWith("/analysis/inputs") && response.request().method() === "POST"),
    page.getByRole("button", {name: button, exact: true}).click(),
  ])
  return {status: response.status(), body: await response.json()}
}

async function evidence(page: Page, info: TestInfo, body: object) {
  const path = info.outputPath("i1-browser-evidence.json")
  await writeFile(path, JSON.stringify(body, null, 2))
  await info.attach("i1-browser-evidence", {path, contentType: "application/json"})
  await page.screenshot({path: info.outputPath("i1-console.png"), fullPage: true})
}

test("I1 preflight: real Gateway login and empty view remain read-only", async ({page}, info) => {
  test.skip(mode !== "preflight" || !password, "requires the explicit local I1 fixture")
  const network = audit(page)
  await login(page, process.env.AIOPS_DSH_I1_USERNAME ?? "alice", password!)
  const {empty, id, read} = await createAndSelect(page)
  expect(network.requests.some((request) => request.path.includes("/analysis/history"))).toBe(false)
  let failure: {status: number; code: string} | null = null
  if (process.env.AIOPS_DSH_I1_UNAVAILABLE === "1") {
    const failed = await clickInput(page, "读取此 Deployment 状态并开始诊断")
    expect(failed.status).toBe(503)
    expect(failed.body.error.code).toBe("runtime_unavailable")
    await expect(page.getByRole("alert")).toContainText("分析服务暂不可用")
    failure = {status: failed.status, code: failed.body.error.code}
  }
  const expectedInputs = failure ? 1 : 0
  await page.waitForTimeout(2300)
  expect(network.inputs()).toHaveLength(expectedInputs)
  await page.getByRole("button", {name: "刷新状态与历史", exact: true}).click()
  await expect(page.getByRole("button", {name: "刷新状态与历史", exact: true})).toBeEnabled()
  expect(network.inputs()).toHaveLength(expectedInputs)
  expect(network.legacy()).toEqual([])
  await evidence(page, info, {scope: "actual Gateway preflight only, not full I1", id, empty, failure, after: await read(), requests: network.requests})
})

test("I1: real Console → Gateway → HTTPS runtime → native dsh with explicit continuation and re-read", async ({page}, info) => {
  test.skip(mode !== "full" || !password, "requires the explicit local I1 runtime fixture")
  // The local HTTPS relay costs 3.5–6.6s per real read; keep both waits and the run bounded.
  test.setTimeout(180_000)
  const liveExpect = expect.configure({timeout: 15_000})
  const network = audit(page)
  await login(page, process.env.AIOPS_DSH_I1_USERNAME ?? "alice", password!)
  const {empty, id, read} = await createAndSelect(page)
  const start = await clickInput(page, "读取此 Deployment 状态并开始诊断")
  expect(start.status).toBe(202)
  await liveExpect(page.getByRole("region", {name: "原生分析结果", exact: true})).toBeVisible({timeout: 45_000})
  await liveExpect(page.getByRole("button", {name: "继续诊断（不重新取数）", exact: true})).toBeEnabled()
  const initial = await read()
  expect(initial.execution).toBe("completed")
  expect(initial.resource_target?.identity.workload_name).toBe("checkout-local-fixture")
  expect(initial.cursor).toBeTruthy()
  await liveExpect(page.getByText(expectedTarget, {exact: true})).toBeVisible()
  await liveExpect(page.getByRole("region", {name: "原生事件历史", exact: true}).locator("li").first()).toBeVisible()
  await page.getByRole("button", {name: "查看最近轨迹", exact: true}).click()
  await liveExpect(page.getByRole("region", {name: "原生调用轨迹", exact: true}).locator("li").first()).toBeVisible()
  await page.reload()
  await liveExpect(page.getByText(expectedTarget, {exact: true})).toBeVisible()
  await liveExpect(page.getByRole("region", {name: "原生分析结果", exact: true})).toBeVisible()
  await page.getByRole("button", {name: "刷新状态与历史", exact: true}).click()
  await liveExpect(page.getByRole("button", {name: "刷新状态与历史", exact: true})).toBeEnabled()
  await page.waitForTimeout(2300)
  expect(network.inputs().map((input) => input.action)).toEqual(["start"])
  const afterReadOnly = await read()
  expect(afterReadOnly.cursor).toBe(initial.cursor)
  expect(afterReadOnly.result).toEqual(initial.result)
  const continued = await clickInput(page, "继续诊断（不重新取数）")
  expect(continued.status).toBe(202)
  await expect.poll(async () => (await read()).cursor, {timeout: 45_000}).not.toBe(initial.cursor)
  await liveExpect(page.getByRole("button", {name: "继续诊断（不重新取数）", exact: true})).toBeEnabled({timeout: 45_000})
  const afterContinue = await read()
  expect(afterContinue.resource_target).toEqual(initial.resource_target)
  await page.getByRole("button", {name: "再次读取此 Deployment 状态并继续", exact: true}).click()
  await page.getByRole("button", {name: "取消", exact: true}).click()
  expect(network.inputs()).toHaveLength(2)
  await page.getByRole("button", {name: "再次读取此 Deployment 状态并继续", exact: true}).click()
  await liveExpect(page.getByRole("dialog")).toContainText(expectedTarget)
  const confirmed = await clickInput(page, "确认读取并继续")
  expect(confirmed.status).toBe(202)
  await expect.poll(async () => (await read()).cursor, {timeout: 45_000}).not.toBe(afterContinue.cursor)
  await liveExpect(page.getByRole("button", {name: "继续诊断（不重新取数）", exact: true})).toBeEnabled({timeout: 45_000})
  const final = await read()
  expect(final.resource_target).toEqual(initial.resource_target)
  expect(final.execution).toBe("completed")
  expect(final.result?.text).toBeTruthy()
  expect(network.inputs().map((input) => input.action)).toEqual(["start", "continue", "confirm_query"])
  expect(network.legacy()).toEqual([])
  await evidence(page, info, {scope: "actual Gateway/cookie/CSRF/DB/Connector lifecycle/HTTPS runtime/native dsh; local deterministic model and resource fixtures", id, empty, initial, afterReadOnly, afterContinue, final, receipts: [start.body, continued.body, confirmed.body], requests: network.requests})
})
