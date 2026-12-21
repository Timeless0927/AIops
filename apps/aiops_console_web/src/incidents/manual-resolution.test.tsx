import { renderToStaticMarkup } from "react-dom/server"
import { afterEach, describe, expect, it, vi } from "vitest"

import { resolveUserIncident, type Workbench, type ManualResolutionRequest } from "./incident-client"
import { useManualResolution } from "./manual-resolution"

function ManualResolution({workbench, refresh}: {workbench: Workbench; refresh: () => Promise<unknown>}) {
  return useManualResolution(workbench.incident.id, workbench, refresh)
}

const view = (incident: Partial<Workbench["incident"]> = {}, signals: Workbench["alert_signals"] = []): Workbench => ({
  request_id: "fixture", snapshot_revision: "7", event_cursor: 0,
  incident: {id: "user-incident", title: "用户事件", severity: "medium", status: "active", origin: "user", signal_count: 0, revision: 7,
    lifecycle_state: "firing", binding_status: "bound", cluster_id: "cluster", cluster_name: "Cluster", environment: "test", namespace: "shop",
    alertname: "", workload_name: "checkout", service_name: "Checkout", team_name: "Shop", diagnosis_outcome: null, evidence_gate_status: null,
    evidence_revision: 0, resolved_at: null, reopened_at: null, created_at: 1000, updated_at: 1000, manual_resolution_id: null, resolution_revision: null, ...incident},
  resource_context: {cluster_id: "cluster", cluster_name: "Cluster", environment: "test", runtime_status: "online", namespace: "shop",
    workload_kind: "Deployment", workload_name: "checkout", deployment_target_id: "target", service_id: "service", service_name: "Checkout",
    team_id: "team", resource_binding_id: "binding", binding_revision: 1},
  alert_signals: signals, evidence_steps: [], investigation: null, judgment: null, recommended_actions: [], change_requests: [],
  recovery_observation: null, responsibility: {status: "assigned", team_id: "team", team_name: "Shop"}, actor_capabilities: [],
})

describe("ManualResolution entry", () => {
  it("offers a conservative explicit entry without claiming role-derived authority", () => {
    const markup = renderToStaticMarkup(<ManualResolution workbench={view()} refresh={async () => undefined} />)
    for (const value of ["人工确认解决", "真实用户", "近期认证", "KubernetesChangeAuthority", "由后端终判", "入口不代表已获授权", "不会终止在途调查"]) expect(markup).toContain(value)
  })
  it.each([
    {origin: "alert" as const}, {signal_count: 1}, {status: "resolved" as const},
  ])("hides the entry for an ineligible public projection %j", (incident) => {
    expect(renderToStaticMarkup(<ManualResolution workbench={view(incident)} refresh={async () => undefined} />)).toBe("")
  })
  it("hides the entry when recovered signal history exists even if the count is inconsistent", () => {
    const signals = [{fingerprint: "recovered", status: "recovered"}] as Workbench["alert_signals"]
    expect(renderToStaticMarkup(<ManualResolution workbench={view({}, signals)} refresh={async () => undefined} />)).toBe("")
  })
})

describe("Manual resolution public transport", () => {
  afterEach(() => vi.unstubAllGlobals())
  it("preserves the exact command across an uncertain result and explicit same-body retrieval, using cookie CSRF", async () => {
    const response = {request_id: "retry", resolution: {incident_id: "a/b", status: "resolved", lifecycle_state: "resolved",
      manual_resolution_id: "frozen", source_revision: 7, resolved_revision: 8, resolution_cycle: null, resolved_at: 1000}}
    const fetch = vi.fn()
      .mockResolvedValueOnce(new Response(JSON.stringify({csrf_token: "first"})))
      .mockRejectedValueOnce(new TypeError("response lost"))
      .mockResolvedValueOnce(new Response(JSON.stringify({csrf_token: "second"})))
      .mockResolvedValueOnce(new Response(JSON.stringify(response)))
    vi.stubGlobal("fetch", fetch)
    const body: ManualResolutionRequest = {reason: "人工核对已恢复", expected_revision: 7, idempotency_key: "stable-key", evidence_refs: ["existing-step"]}
    await expect(resolveUserIncident("a/b", body)).rejects.toThrow("response lost")
    expect(fetch).toHaveBeenCalledTimes(2)
    await expect(resolveUserIncident("a/b", body)).resolves.toEqual(response)
    for (const index of [1, 3]) {
      expect(fetch.mock.calls[index][0]).toBe("/api/v1/incidents/a%2Fb/manual-resolution")
      expect(fetch.mock.calls[index][1]).toMatchObject({method: "POST", credentials: "same-origin", body: JSON.stringify(body),
        headers: {"X-CSRF-Token": index === 1 ? "first" : "second"}})
    }
  })
})
