import { renderToStaticMarkup } from "react-dom/server"
import { MemoryRouter } from "react-router"
import { afterEach, describe, expect, it, vi } from "vitest"

import { listResourceTypes } from "./resource-client"
import { ResourceWorkspaceView, filterResources, resourceFilters } from "@/resources/resource-workspace-page"

const data = {
  request_id: "req-1", can_administer: true,
  clusters: [{id: "cluster-1", name: "Production", environment: "prod" as const, runtime_status: "offline" as const, read_verification: "verified" as const}, {id: "cluster-idle", name: "Idle", environment: "test" as const, runtime_status: "online" as const, read_verification: "unverified" as const}],
  services: [{id: "service-1", team_id: "team-1", team_name: "Payments", name: "Checkout", active: true}, {id: "service-idle", team_id: "team-1", team_name: "Payments", name: "Worker", active: false}],
  resource_targets: [{target_id: "target-1", resource_type: "k8s.deployment@1",
    identity: {cluster_id: "cluster-1", namespace: "payments", workload_kind: "Deployment", workload_name: "checkout-api"},
    environment: "prod" as const, service_id: "service-1", team_id: "team-1",
    context: {team_name: "Payments", service_name: "Checkout", cluster_name: "Production"},
    availability: "unavailable" as const}],
  resource_candidates: [{candidate_id: "candidate-2", target_id: null, resource_type: "k8s.deployment@1",
    identity: {cluster_id: "cluster-1", namespace: "payments", workload_kind: "Deployment", workload_name: "worker"},
    environment: "prod" as const, service_id: null, team_id: null,
    context: {team_name: null, service_name: null, cluster_name: "Production"},
    binding_state: "unbound" as const, availability: "unbound" as const}],
}

const types = [{type_revision: "k8s.deployment@1", location: "cluster" as const, identity_key: ["cluster_id", "namespace", "workload_kind", "workload_name"], display: {label: "Deployment", icon: "server" as const, category: "Kubernetes", title: "{identity.workload_name}", subtitle: "{environment}", list_fields: [], detail_fields: []}}]
const all = resourceFilters(new URLSearchParams())
afterEach(() => vi.unstubAllGlobals())

describe("ResourceWorkspacePage", () => {
  it("owns bounded URL filters", () => {
    expect(resourceFilters(new URLSearchParams("cluster=cluster-1&environment=prod&team=team-1&state=unavailable&runtime=offline&service=service-1&resource=target-1"))).toEqual({cluster: "cluster-1", environment: "prod", team: "team-1", state: "unavailable", runtime: "offline", service: "service-1", resource: "target-1"})
    expect(resourceFilters(new URLSearchParams("state=deleted")).state).toBe("all")
    expect(filterResources(data, {cluster: "all", environment: "prod", team: "all", state: "unbound", runtime: "offline", service: "all", resource: ""})).toEqual([data.resource_candidates[0]])
  })

  it("renders safe states and admin deep-link without edit forms", () => {
    const markup = renderToStaticMarkup(<MemoryRouter><ResourceWorkspaceView data={data} filters={{cluster: "all", environment: "all", team: "all", state: "all", runtime: "all", service: "all", resource: "target-1"}} /></MemoryRouter>)
    expect(markup).toContain("checkout-api")
    expect(markup).toContain("不可用")
    expect(markup).toContain("未绑定")
    expect(markup).toContain("cluster-idle")
    expect(markup).toContain("Read unverified")
    expect(markup).toContain("Worker")
    expect(markup).toContain("Inactive")
    expect(markup).toContain("/admin?section=catalog")
    expect(markup).toContain("resource=target-1")
    expect(markup).toContain('aria-current="true"')
    expect(markup).toContain("min-w-0")
    expect(markup).not.toContain("governance_notes")
    expect(markup).not.toContain("保存")
  })
  it("reads enabled exact resource display revisions from the real GET client", async () => {
    const fetcher = vi.fn().mockResolvedValue(new Response(JSON.stringify({request_id: "types", resource_types: types})))
    vi.stubGlobal("fetch", fetcher)
    await expect(listResourceTypes()).resolves.toEqual(types)
    expect(fetcher).toHaveBeenCalledWith("/api/v1/resource-types", expect.objectContaining({credentials: "same-origin"}))
    expect(fetcher.mock.calls[0][1].method).toBeUndefined()
  })

  it("keeps live provider unknown without assigning Cluster/runtime, and retains historical candidates", () => {
    const provider = {...data.resource_targets[0], target_id: "network-17", resource_type: "network.device@1", identity: {device: "edge", cluster_id: "cluster-1"}, availability: "unknown" as const}
    const deleted = {...data.resource_candidates[0], candidate_id: "deleted", target_id: "retired-target", binding_state: "bound" as const, availability: "unavailable" as const}
    const workspace = {...data, resource_targets: [...data.resource_targets, provider], resource_candidates: [...data.resource_candidates, deleted]}
    const registrations = [...types, {...types[0], type_revision: "network.device@1", location: "provider" as const}]
    expect(filterResources(workspace, all, registrations)).toHaveLength(4)
    expect(filterResources(workspace, {...all, state: "unknown"}, registrations)).toEqual([provider])
    expect(filterResources(workspace, {...all, cluster: "cluster-1"}, registrations)).not.toContain(provider)
    expect(filterResources(workspace, {...all, runtime: "offline"}, registrations)).not.toContain(provider)
    const html = renderToStaticMarkup(<MemoryRouter><ResourceWorkspaceView data={workspace} filters={{...all, resource: "retired-target"}} resourceTypes={registrations} /></MemoryRouter>)
    expect(html).toContain('aria-current="true"')
    for (const value of ["network-17", "可用性未知", "deleted", "retired-target", "候选 · 不可选择"]) expect(html).toContain(value)
    expect(html).not.toContain("resource=deleted")
    expect(html).not.toContain("resource=retired-target")
  })

})
