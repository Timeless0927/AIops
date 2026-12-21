import { expect, test, type Page, type TestInfo } from "@playwright/test"
import { writeFile } from "node:fs/promises"
import type { components } from "../src/api/schema"

type Workspace = components["schemas"]["ResourceWorkspaceResponse"]
type ResourceType = components["schemas"]["DshResourceTypeView"]
const types: ResourceType[] = [
  {type_revision: "k8s.deployment@1", location: "cluster", identity_key: ["cluster_id", "namespace", "workload_kind", "workload_name"],
    display: {label: "Deployment", icon: "server", category: "Kubernetes", title: "{cluster_name} / {identity.namespace} / {identity.workload_kind} / {identity.workload_name}", subtitle: "{team_name} / {service_name} / {environment}",
      list_fields: [{field: "identity.namespace", label: "Namespace", format: "mono"}], detail_fields: [{field: "identity.workload_name", label: "Name", format: "mono"}]}},
  {type_revision: "network.device@3", location: "provider", identity_key: ["device", "serial"],
    display: {label: "设备", icon: "network", category: "Network", title: "{identity.device}", subtitle: "{team_name} / {service_name} / {environment}",
      list_fields: [{field: "identity.serial", label: "Serial", format: "mono"}], detail_fields: [{field: "identity.serial", label: "Serial", format: "mono"}]}},
]
const k8s: Workspace["resource_targets"][number] = {target_id: "target-checkout", resource_type: "k8s.deployment@1", identity: {cluster_id: "cluster-prod", namespace: "shop", workload_kind: "Deployment", workload_name: "checkout"}, environment: "prod", service_id: "service-checkout", team_id: "team-payments", context: {team_name: "Payments", service_name: "Checkout", cluster_name: "Production"}, availability: "available"}
const provider: Workspace["resource_targets"][number] = {target_id: "device-17", resource_type: "network.device@3", identity: {device: "edge-17", serial: '<img src=x onerror="window.ui1Unsafe=true">https://untrusted.invalid/' + "精确身份".repeat(90)}, environment: "test", service_id: "service-edge", team_id: "team-network", context: {team_name: "Network", service_name: "Edge"}, availability: "unknown"}
const workspace: Workspace = {
  request_id: "ui1-fixture", can_administer: false,
  clusters: [{id: "cluster-prod", name: "Production", environment: "prod", runtime_status: "online", read_verification: "verified"}],
  services: [{id: "service-checkout", team_id: "team-payments", team_name: "Payments", name: "Checkout", active: true}, {id: "service-edge", team_id: "team-network", team_name: "Network", name: "Edge", active: true}],
  resource_targets: [k8s, provider, {...k8s, target_id: "offline-live", identity: {...k8s.identity, workload_name: "offline-workload"}, availability: "unavailable"}],
  resource_candidates: [
    {...k8s, candidate_id: "unbound-candidate", target_id: null, service_id: null, team_id: null, identity: {...k8s.identity, workload_name: "unbound"}, context: {...k8s.context, team_name: null, service_name: null, cluster_name: "Production"}, binding_state: "unbound", availability: "unbound"},
    {...k8s, candidate_id: "deleted-candidate", target_id: "historical-target", identity: {...k8s.identity, workload_name: "deleted-workload"}, context: {...k8s.context, cluster_name: "Production"}, binding_state: "bound", availability: "unavailable"},
    {...k8s, candidate_id: "unknown-kind", target_id: "retired-target", resource_type: null, identity: {kind: "DaemonSet", name: "retired-daemon"}, context: {...k8s.context, cluster_name: "Production"}, binding_state: "bound", availability: "unavailable"},
  ],
}

async function capture(page: Page, info: TestInfo, name: string) {
  await page.screenshot({path: info.outputPath(`${name}.png`), fullPage: true})
  const size = await page.evaluate(() => ({width: innerWidth, content: document.documentElement.scrollWidth}))
  expect(size.content, "UI1 horizontal overflow").toBeLessThanOrEqual(size.width)
}

// Contract fixtures only. Real Gateway reads are a separately authorized serial window.
test("UI1 fixture: real target/candidate references, filters, URL, safe full text and keyboard", async ({page}, info) => {
  const errors: string[] = [], requests: string[] = [], uncontrolled: string[] = []
  page.on("pageerror", (error) => errors.push(error.message))
  page.on("console", (message) => { if (message.type() === "error") errors.push(message.text()) })
  let typeReads = 0, workspaceReads = 0
  await page.route("**/*", async (route) => {
    const request = route.request(), url = new URL(request.url())
    if (url.origin !== new URL(info.project.use.baseURL!).origin) { uncontrolled.push(url.origin); return route.abort() }
    if (!/^\/(api|auth)\//.test(url.pathname)) return route.continue()
    requests.push(`${request.method()} ${url.pathname}`)
    const json = (body: object) => route.fulfill({status: 200, contentType: "application/json", body: JSON.stringify(body)})
    if (url.pathname === "/api/v1/actor") return json({actor: {id: "fixture-sre", username: "fixture", display_name: "UI1 fixture", roles: ["sre"], capabilities: ["view_incident"], is_platform_administrator: false}})
    if (url.pathname === "/api/v1/resources") { workspaceReads++; return json(workspace) }
    if (url.pathname === "/api/v1/resource-types") { typeReads++; return json({request_id: "types", resource_types: types}) }
    uncontrolled.push(`${request.method()} ${url.pathname}`)
    return route.abort()
  })
  await page.goto("/resources")
  const list = page.getByRole("list", {name: "资源列表", exact: true})
  await expect(list.getByRole("listitem")).toHaveCount(6)
  await expect(list).toContainText("Production / shop / Deployment / checkout")
  for (const id of ["unbound-candidate", "deleted-candidate", "unknown-kind"]) {
    const row = list.getByRole("listitem").filter({hasText: id})
    await expect(row).toContainText("候选 · 不可选择")
    await expect(row.getByRole("link")).toHaveCount(0)
    await expect(row.getByRole("combobox")).toHaveCount(0)
  }
  await expect(list).toContainText("历史 Target ID（不可选择）")
  await expect(list).toContainText("DaemonSet")
  await expect(list).toContainText("可用性未知")
  await expect(list.locator("img,script,iframe,a[href^='http']")).toHaveCount(0)
  expect(await page.evaluate(() => (window as Window & {ui1Unsafe?: boolean}).ui1Unsafe)).toBeUndefined()
  await capture(page, info, "01-all-real-references")

  const serial = list.getByRole("listitem").filter({hasText: "device-17"}).locator("details")
  await expect(serial).not.toHaveAttribute("open", "")
  const summary = serial.locator("summary")
  await summary.focus()
  await summary.press("Enter")
  await expect(serial).toHaveAttribute("open", "")
  await expect(summary).toBeFocused()
  expect(await summary.evaluate((element) => getComputedStyle(element).boxShadow)).not.toBe("none")
  await expect(serial.locator("span").last()).toHaveText(provider.identity.serial)
  await capture(page, info, "02-keyboard-full-identity")
  await summary.press("Enter")

  const state = page.getByRole("combobox", {name: "按状态筛选"})
  await state.focus(); await state.press("Enter")
  await page.getByRole("option", {name: "可用性未知", exact: true}).click()
  await expect(page).toHaveURL(/state=unknown/)
  await expect(list.getByRole("listitem")).toHaveCount(1)
  await expect(list).toContainText("device-17")
  await capture(page, info, "03-unknown-filter")
  await page.reload()
  await expect(list.getByRole("listitem")).toHaveCount(1)
  await capture(page, info, "04-filter-reload")

  await page.goto("/resources?environment=prod&cluster=cluster-prod&team=team-payments&service=service-checkout&runtime=online&state=available&resource=target-checkout")
  await expect(list.getByRole("listitem")).toHaveCount(1)
  await expect(list.getByRole("listitem")).toHaveAttribute("aria-current", "true")
  await capture(page, info, "05-exact-url-location")
  await page.goto("/resources?state=unbound")
  await expect(list.getByRole("listitem")).toHaveCount(1)
  await expect(list).toContainText("unbound-candidate")
  await capture(page, info, "06-unbound-filter")
  await page.goto("/resources?resource=historical-target")
  const historical = list.getByRole("listitem").filter({hasText: "deleted-candidate"})
  await expect(historical).toHaveAttribute("aria-current", "true")
  await expect(historical.getByRole("link")).toHaveCount(0)
  await capture(page, info, "07-historical-url-no-choice")
  expect(typeReads).toBeGreaterThan(0); expect(workspaceReads).toBeGreaterThan(0)
  expect(requests.every((request) => request.startsWith("GET "))).toBe(true)
  expect(uncontrolled).toEqual([]); expect(errors).toEqual([])
  await writeFile(info.outputPath("ui1-fixture-results.json"), JSON.stringify({fixture: true, realBackend: false, requests, uncontrolled, errors, typeReads, workspaceReads}, null, 2))
})
