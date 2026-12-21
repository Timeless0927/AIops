import { test, expect } from "./dsh-changeplan-fixture"
import { changePlanReadScenario, changeRequestId, desiredOutcome, incidentId, question } from "./dsh-changeplan-scenario"

test("retained Change Requests stay readable through both entries, refresh and remount without POST", async ({page, fixtureApi}) => {
  changePlanReadScenario(fixtureApi)
  const writes = () => fixtureApi.requests.filter((request) => !["GET", "HEAD", "OPTIONS"].includes(request.method))
  await page.goto(`/changes/${changeRequestId}`)
  await expect(page.getByRole("heading", {name: desiredOutcome, exact: true})).toBeVisible()
  await expect(page.getByText(question, {exact: true}).first()).toBeVisible()
  await expect(page.getByRole("list", {name: "Plan revision 历史"})).toContainText("Revision 1")
  await expect(page.getByRole("list", {name: "Governance event 历史"})).toContainText("规划需要输入")
  await expect(page.getByRole("button", {name: "重试规划"})).toHaveCount(0)
  expect(writes()).toEqual([])
  await fixtureApi.checkpoint("retained-detail-get")

  await page.getByRole("link", {name: "Checkout 容量事件", exact: true}).click()
  await expect(page).toHaveURL(new RegExp(`/incidents/${incidentId}$`))
  const section = page.getByRole("region", {name: "变更请求", exact: true})
  await expect(section.getByText(desiredOutcome, {exact: true})).toBeVisible()
  await expect(section.getByText(question, {exact: true})).toBeVisible()
  await expect(section.getByRole("textbox", {name: "变更请求补充输入"})).toHaveCount(0)
  expect(writes()).toEqual([])
  await fixtureApi.checkpoint("workbench-entry-get")

  await page.reload()
  await expect(section.getByText(question, {exact: true})).toBeVisible()
  expect(writes()).toEqual([])
  await fixtureApi.checkpoint("workbench-reload")

  if (test.info().project.name.startsWith("mobile")) await page.getByRole("button", {name: "切换侧栏", exact: true}).click()
  await page.getByRole("link", {name: "变更", exact: true}).click()
  await expect(page).toHaveURL(/\/changes$/)
  await expect(page.getByRole("list", {name: "Change Request 列表"})).toContainText(desiredOutcome)
  expect(writes()).toEqual([])
  await fixtureApi.checkpoint("change-center-list-navigation")

  await page.getByRole("link", {name: new RegExp(desiredOutcome)}).click()
  await expect(page).toHaveURL(new RegExp(`/changes/${changeRequestId}$`))
  await expect(page.getByRole("heading", {name: desiredOutcome, exact: true})).toBeVisible()
  await expect(page.getByRole("list", {name: "Plan revision 历史"})).toContainText(question)
  expect(writes()).toEqual([])
  await fixtureApi.checkpoint("detail-remounted")

  await page.reload()
  await expect(page.getByRole("list", {name: "Governance event 历史"})).toContainText("规划需要输入")
  expect(writes()).toEqual([])
  await fixtureApi.checkpoint("detail-reload")
})

test("explicit create, clarification and retry consume server actions; GET polling stops at unknown and validation", async ({page, fixtureApi}) => {
  const state = changePlanReadScenario(fixtureApi, true)
  await page.goto(`/incidents/${incidentId}`)
  const section = page.getByRole("region", {name: "变更请求", exact: true})
  await expect(section).toContainText("旧记录的模型规划只读")
  await expect(section.getByRole("textbox", {name: "变更请求补充输入"})).toHaveCount(0)
  await section.getByLabel("期望结果", {exact: true}).fill("显式恢复 checkout 容量")
  await section.getByLabel("背景信息", {exact: true}).fill("受控规划 fixture")
  await fixtureApi.checkpoint("create-intent-only")
  expect(state.posts).toHaveLength(0)
  await section.getByRole("button", {name: "创建变更请求", exact: true}).click()
  await expect(section).toContainText("模型规划进行中")
  await expect(section.getByRole("button", {name: "重试规划", exact: true})).toHaveCount(0)
  expect(state.posts).toHaveLength(1)
  await fixtureApi.checkpoint("create-submitted-once")

  state.needsInput()
  const input = section.getByRole("textbox", {name: "变更请求补充输入"})
  await expect(input).toBeVisible()
  expect(state.posts).toHaveLength(1)
  await fixtureApi.checkpoint("workbench-poll-question-no-post")
  await input.fill("保持 3 个副本")
  await fixtureApi.checkpoint("answer-before-submit")
  await section.getByRole("button", {name: "提交", exact: true}).click()
  await expect(section).toContainText("模型规划进行中")
  await expect(input).toHaveCount(0)
  expect(state.posts).toHaveLength(2)
  expect(state.posts[1].body).toMatchObject({content: "保持 3 个副本", expected_revision_id: "created-question-1"})
  await fixtureApi.checkpoint("answer-original-question-submitted")

  state.invalid()
  await expect(section.getByRole("button", {name: "重试规划", exact: true})).toBeVisible()
  await expect(section).toContainText("未通过计划校验")
  await expect(input).toHaveCount(0)
  await fixtureApi.checkpoint("invalid-plan-no-approval")
  await section.getByRole("button", {name: "重试规划", exact: true}).click()
  await expect(section).toContainText("模型规划进行中")
  expect(state.posts).toHaveLength(3)
  await fixtureApi.checkpoint("explicit-retry-once")

  if (test.info().project.name.startsWith("mobile")) await page.getByRole("button", {name: "切换侧栏", exact: true}).click()
  await page.getByRole("link", {name: "变更", exact: true}).click()
  await expect(page.getByRole("list", {name: "Change Request 列表"})).toContainText("显式恢复 checkout 容量")
  const listReads = () => fixtureApi.requests.filter((request) => request.path === "/api/v1/changes").length
  const beforeList = listReads()
  await page.waitForTimeout(1300)
  expect(listReads()).toBe(beforeList)
  await fixtureApi.checkpoint("list-has-no-model-poll")
  await page.getByRole("link", {name: /显式恢复 checkout 容量/}).click()
  await expect(page.getByLabel("模型规划状态")).toContainText("模型规划进行中")
  await fixtureApi.checkpoint("detail-running-read-only")
  state.unknown()
  await expect(page.getByLabel("模型规划状态")).toContainText("模型规划结果不明")
  await expect(page.getByRole("button", {name: "重试规划", exact: true})).toHaveCount(0)
  const detailReads = () => fixtureApi.requests.filter((request) => request.path === "/api/v1/changes/created-request").length
  const beforeUnknown = detailReads()
  await page.waitForTimeout(1300)
  expect(detailReads()).toBe(beforeUnknown)
  expect(state.posts).toHaveLength(3)
  await fixtureApi.checkpoint("unknown-stops-detail-poll-no-post")

  state.validating()
  await page.getByRole("button", {name: "刷新变更状态", exact: true}).click()
  await expect(page.getByText("扩容 checkout 到 3 副本", {exact: true}).first()).toBeVisible()
  await expect(page.getByText("验证中", {exact: true})).toBeVisible()
  await expect(page.getByRole("button", {name: "重试规划", exact: true})).toHaveCount(0)
  await expect(page.getByRole("button", {name: "执行 Change", exact: true})).toHaveCount(0)
  const beforeValidation = detailReads()
  await page.waitForTimeout(1300)
  expect(detailReads()).toBe(beforeValidation)
  expect(state.posts).toHaveLength(3)
  await fixtureApi.checkpoint("draft-enters-existing-validation")
})

test("a lost create receipt survives route remount and only an explicit frozen-key retrieval recovers it", async ({page, fixtureApi}) => {
  const state = changePlanReadScenario(fixtureApi, true)
  await page.addInitScript(() => {
    const fetch = window.fetch.bind(window)
    let lost = false
    window.fetch = async (input, init) => {
      const response = await fetch(input, init)
      if (!lost && init?.method === "POST" && String(input).endsWith("/change-requests")) {
        lost = true
        throw new TypeError("controlled fixture: accepted receipt lost")
      }
      return response
    }
  })
  await page.goto(`/incidents/${incidentId}`)
  const section = page.getByRole("region", {name: "变更请求", exact: true})
  await section.getByLabel("期望结果", {exact: true}).fill("回执不明时不重复创建")
  await section.getByLabel("背景信息", {exact: true}).fill("冻结原始 payload")
  await fixtureApi.checkpoint("lost-create-intent")
  await section.getByRole("button", {name: "创建变更请求", exact: true}).click()
  await expect(section.getByRole("alert")).toContainText("提交回执尚未确认")
  await expect(section.getByRole("textbox", {name: "期望结果", exact: true})).toBeDisabled()
  await expect(section.getByRole("button", {name: "重取原提交回执", exact: true})).toBeVisible()
  expect(state.posts).toHaveLength(1)
  await fixtureApi.checkpoint("lost-receipt-freezes-payload-key")

  if (test.info().project.name.startsWith("mobile")) await page.getByRole("button", {name: "切换侧栏", exact: true}).click()
  await page.getByRole("link", {name: "变更", exact: true}).click()
  await page.getByRole("link", {name: /回执不明时不重复创建/}).click()
  await expect(page.getByRole("heading", {name: "回执不明时不重复创建", exact: true})).toBeVisible()
  await fixtureApi.checkpoint("accepted-request-read-without-repost")
  await page.getByRole("link", {name: "Checkout 容量事件", exact: true}).click()
  await expect(section.getByRole("button", {name: "创建变更请求", exact: true})).toBeDisabled()
  await expect(section.getByRole("button", {name: "重取原提交回执", exact: true})).toBeVisible()
  expect(state.posts).toHaveLength(1)
  await fixtureApi.checkpoint("remount-keeps-original-unresolved-intent")

  await section.getByRole("button", {name: "重取原提交回执", exact: true}).click()
  await expect(section.getByRole("button", {name: "重取原提交回执", exact: true})).toHaveCount(0)
  expect(state.posts).toHaveLength(2)
  expect(state.posts[1]).toEqual(state.posts[0])
  expect(state.receipts.size).toBe(1)
  await fixtureApi.checkpoint("explicit-same-key-receipt-recovered")
})

test("an accepted 503 receipt leads to GET recovery; a stale question never changes its revision silently", async ({page, fixtureApi}) => {
  const state = changePlanReadScenario(fixtureApi, true)
  // Exercise error DTO consumption at fetch's seam. Actual browser HTTP failures
  // still fail the strict gate; this does not claim a real Gateway 503/409.
  await page.addInitScript(() => {
    const fetch = window.fetch.bind(window)
    let unavailable = true
    let stale = true
    const inputs: unknown[] = []
    Object.assign(window, {changePlanFixtureInputs: inputs})
    window.fetch = async (input, init) => {
      if (init?.method === "POST" && String(input).endsWith("/input")) inputs.push(JSON.parse(String(init.body)))
      if (stale && init?.method === "POST" && String(input).endsWith("/input")) {
        stale = false
        return new Response(JSON.stringify({error: {code: "planning_conflict", message: "question changed"}}), {status: 409, headers: {"Content-Type": "application/json"}})
      }
      const response = await fetch(input, init)
      if (unavailable && init?.method === "POST" && String(input).endsWith("/change-requests")) {
        unavailable = false
        const receipt = await response.json()
        return new Response(JSON.stringify({error: {code: "dispatch_uncertain", message: "unconfirmed dispatch"}, change_request_id: receipt.change_request.id, submission: receipt.submission}), {status: 503, headers: {"Content-Type": "application/json"}})
      }
      return response
    }
  })
  await page.goto(`/incidents/${incidentId}`)
  const section = page.getByRole("region", {name: "变更请求", exact: true})
  await section.getByLabel("期望结果", {exact: true}).fill("已接受的错误回执")
  await fixtureApi.checkpoint("accepted-error-intent")
  await section.getByRole("button", {name: "创建变更请求", exact: true}).click()
  await expect(section.getByRole("link", {name: "查看已保存的变更请求", exact: true})).toBeVisible()
  await expect(section.getByRole("button", {name: "重取原提交回执", exact: true})).toHaveCount(0)
  expect(state.posts).toHaveLength(1)
  await fixtureApi.checkpoint("accepted-503-known-id")
  await section.getByRole("link", {name: "查看已保存的变更请求", exact: true}).click()
  await expect(page).toHaveURL(/\/changes\/created-request$/)
  await expect(page.getByLabel("模型规划状态")).toContainText("模型规划进行中")
  expect(state.posts).toHaveLength(1)
  await fixtureApi.checkpoint("known-id-get-recovery")

  state.needsInput("question-before-conflict")
  const input = page.getByRole("textbox", {name: "变更请求补充输入"})
  await expect(input).toBeVisible()
  await input.fill("旧问题的回答")
  await fixtureApi.checkpoint("old-question-answer-frozen")
  state.needsInput("question-after-conflict")
  await page.getByRole("button", {name: "提交", exact: true}).click()
  await expect(page.getByRole("alert")).toContainText("问题版本已变化")
  await expect(input).toHaveValue("")
  await expect(page.getByRole("button", {name: "提交", exact: true})).toBeDisabled()
  expect(await page.evaluate(() => (window as unknown as {changePlanFixtureInputs: unknown[]}).changePlanFixtureInputs)).toEqual([
    expect.objectContaining({content: "旧问题的回答", expected_revision_id: "question-before-conflict"}),
  ])
  await page.waitForTimeout(1300)
  expect(state.posts).toHaveLength(1)
  await fixtureApi.checkpoint("stale409-refresh-no-repost")
  await input.fill("核对新问题后保持 3 个副本")
  await fixtureApi.checkpoint("new-question-explicit-answer")
  await page.getByRole("button", {name: "提交", exact: true}).click()
  await expect(page.getByLabel("模型规划状态")).toContainText("模型规划进行中")
  expect(state.posts).toHaveLength(2)
  expect(state.posts[1].body).toMatchObject({content: "核对新问题后保持 3 个副本", expected_revision_id: "question-after-conflict"})
  await fixtureApi.checkpoint("new-question-explicit-submit")
})
