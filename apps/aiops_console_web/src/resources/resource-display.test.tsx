import { renderToStaticMarkup } from "react-dom/server"
import { describe, expect, it } from "vitest"

import { ResourceDisplay, projectResourceDisplay, type DisplayResource, type DisplayResourceType } from "./resource-display"

const deploymentType: DisplayResourceType = {
  type_revision: "k8s.deployment@1", location: "cluster",
  identity_key: ["cluster_id", "namespace", "workload_kind", "workload_name"],
  display: {
    label: "Deployment", icon: "server", category: "Kubernetes",
    title: "{cluster_name} / {identity.namespace} / {identity.workload_kind} / {identity.workload_name}",
    subtitle: "{team_name} / {service_name} / {environment}",
    list_fields: [{field: "identity.namespace", label: "Namespace", format: "mono"}],
    detail_fields: [{field: "identity.cluster_id", label: "Cluster", format: "mono"}],
  },
}
const target = {
  target_id: "target-checkout", resource_type: "k8s.deployment@1",
  identity: {cluster_id: "cluster-prod", namespace: "shop", workload_kind: "Deployment", workload_name: "checkout-api"},
  environment: "prod", service_id: "service-checkout", team_id: "team-payments",
  context: {team_name: "Payments", service_name: "Checkout", cluster_name: "Production"},
  availability: "available",
} satisfies DisplayResource
const providerType: DisplayResourceType = {
  type_revision: "network.device@3", location: "provider", identity_key: ["device", "address"],
  display: {label: "设备", icon: "network", category: "网络", title: "{identity.device}",
    subtitle: "{identity.address} / {environment}",
    list_fields: [{field: "identity.address", label: "地址", format: "text"}], detail_fields: []},
}
const provider = {...target, target_id: "device-17", resource_type: "network.device@3",
  identity: {device: "edge-17", address: "192.0.2.17"},
  context: {team_name: "Network", service_name: "Edge"}, availability: "unknown"} satisfies DisplayResource

function markup(resource: DisplayResource = target, types = [deploymentType], detail = false) {
  return renderToStaticMarkup(<ResourceDisplay resource={resource} resourceTypes={types} detail={detail} />)
}

describe("Resource display public interface", () => {
  it("reproduces the registered K8s title, fixed identity/context and list/detail fields", () => {
    const before = JSON.stringify([target, deploymentType])
    const list = markup()
    for (const value of ["Production / shop / Deployment / checkout-api", "Payments / Checkout / prod",
      "target-checkout", "k8s.deployment@1", "Namespace", "可用", "目录可用性不代表资源健康、工具就绪或操作授权"])
      expect(list).toContain(value)
    expect(list).not.toContain("暂无匹配")
    expect(markup(target, [deploymentType], true)).toContain("cluster-prod")
    expect(JSON.stringify([target, deploymentType])).toBe(before)
  })

  it("renders a real provider type without inventing K8s identity or availability", () => {
    const result = markup(provider, [deploymentType, providerType])
    for (const value of ["edge-17", "192.0.2.17", "network.device@3", "可用性未知", "Network", "Edge"]) expect(result).toContain(value)
    for (const value of ["Deployment", "cluster-prod", "Namespace", "未绑定", "不可用"]) expect(result).not.toContain(value)
    const {availability: _, ...analysisTarget} = target
    expect(projectResourceDisplay(analysisTarget, [deploymentType]).availability).toBeNull()
    expect(markup(analysisTarget)).not.toContain("目录可用性")
  })

  it.each(["available", "unavailable", "unknown"] as const)("preserves workspace availability %s", (availability) => {
    const model = projectResourceDisplay({...target, availability}, [deploymentType])
    expect(model.availability).toBe(availability)
    const label = {available: "可用", unavailable: "不可用", unknown: "可用性未知"}[availability]
    expect(markup({...target, availability})).toContain(`>${label}</span>`)
  })

  it.each([
    {target_id: null, binding_state: "unbound", availability: "unbound"},
    {target_id: "retired-target", binding_state: "bound", availability: "unavailable"},
    {target_id: "inactive-target", binding_state: "bound", availability: "available"},
  ] as const)("keeps candidate identity separate and nonselectable: %s", (state) => {
    const candidate = {...target, ...state, candidate_id: "observed-candidate",
      service_id: null, team_id: null, context: {team_name: null, service_name: null, cluster_name: "Production"}}
    expect(projectResourceDisplay(candidate, [deploymentType]).reference).toEqual({
      kind: "candidate", id: "observed-candidate", historicalTargetId: state.target_id,
    })
    const result = markup(candidate)
    for (const value of ["Candidate ID", "observed-candidate", "候选 · 不可选择", "未绑定"]) expect(result).toContain(value)
    expect(result).not.toMatch(/<(?:a|button|input|select)\b|role="(?:option|button)"/)
    if (state.target_id) expect(result).toContain("历史 Target ID（不可选择）")
    else expect(result).not.toContain("历史 Target ID")
  })

  it("falls back for unknown/null/exactly unmatched revisions without synthesizing a target", () => {
    for (const types of [[], [{...deploymentType, type_revision: "k8s.deployment@2"}], [deploymentType, deploymentType]]) {
      const result = markup(target, types)
      for (const value of ["暂无匹配的有效显示说明", "target-checkout", "workload_kind", "checkout-api"]) expect(result).toContain(value)
      expect(projectResourceDisplay(target, types).title).toBe("target-checkout")
    }
    const candidate = {...target, candidate_id: "unknown-kind", target_id: null, resource_type: null,
      binding_state: "unbound" as const, availability: "unbound" as const, identity: {kind: "DaemonSet", name: "node-agent"}}
    const result = markup(candidate)
    for (const value of ["未知资源类型", "未登记", "DaemonSet", "node-agent", "unknown-kind", "不可选择"]) expect(result).toContain(value)
    expect(result).not.toContain("k8s.deployment@1")
  })

  it("marks missing own fields without reading prototypes or fabricating context", () => {
    const identity = Object.assign(Object.create({workload_name: "inherited-secret"}), {namespace: "shop"}) as Record<string, string>
    const resource = {...target, identity, context: {team_name: "Payments", service_name: "Checkout"}}
    expect(projectResourceDisplay(resource, [deploymentType]).title).toBe("未提供 / shop / 未提供 / 未提供")
    expect(markup(resource)).not.toContain("inherited-secret")
    expect(markup(resource)).not.toContain("Production")
  })

  it.each([
    {title: "{identity.workload_name.toUpperCase()}"},
    {title: "{identity.workload_name!r}"},
    {title: "{identity.workload_name:>20}"},
    {title: "{identity.__proto__}"},
    {title: "{context.team_name}"},
    {title: "{identity.workload_name"},
    {title: "}"},
    {icon: "https://untrusted.invalid/icon.svg"},
    {list_fields: [{field: "identity.namespace", label: "Namespace", format: "html"}]},
    {detail_fields: [{field: "target_id", label: "Override", format: "text"}]},
    {label: "x".repeat(8200)},
  ])("uses raw identity fallback for malformed or unsafe display: %s", (patch) => {
    const type = {...deploymentType, display: {...deploymentType.display, ...patch}} as DisplayResourceType
    const result = markup(target, [type])
    expect(result).toContain("暂无匹配的有效显示说明")
    expect(result).toContain("checkout-api")
    expect(result).not.toContain("Override")
    expect(result).not.toContain("untrusted.invalid")
  })

  it("supports escaped literal braces and never evaluates template-looking identity values", () => {
    const resource = {...target, identity: {...target.identity, workload_name: "{environment} ${1+1}"}}
    const type = {...deploymentType, display: {...deploymentType.display, title: "{{device}} {identity.workload_name}"}}
    expect(projectResourceDisplay(resource, [type]).title).toBe("{device} {environment} ${1+1}")
  })

  it("renders malicious markup and URLs only as escaped text, with full text available for long values", () => {
    const hostile = '<img src="https://untrusted.invalid" onerror="alert(1)"><script>alert(2)</script>'
    const value = hostile + "https://untrusted.invalid/" + "长".repeat(300)
    const resource = {...provider, identity: {...provider.identity, device: value}}
    const type = {...providerType, display: {...providerType.display, label: hostile, category: hostile,
      list_fields: [{field: "identity.device", label: hostile, format: "badge" as const}]}}
    const result = markup(resource, [type])
    expect(result).toContain("&lt;img")
    expect(result).toContain("&lt;script&gt;")
    expect(result).toContain("https://untrusted.invalid/")
    expect(result).toContain("长".repeat(300))
    expect(result).toContain("展开全文")
    expect(result).toContain("<details")
    expect(result).toContain("focus-visible:ring-2")
    expect(result).toContain("min-w-0")
    expect(result).not.toMatch(/<(?:img|script|a|iframe)\b|<[^>]*\s(?:href|src|onerror)=/)
  })

  it("formats scalar fields without coercing malformed data, timestamps or unspecified duration units", () => {
    const identity = {device: "edge", count: "1024", size: "2048", enabled: "false", duration: "17ms",
      at: "2026-11-04T11:30:00-05:00", invalid: "not-a-number", precise: "9007199254740993"}
    const type: DisplayResourceType = {...providerType, identity_key: Object.keys(identity), display: {...providerType.display,
      list_fields: [
        {field: "identity.count", label: "Count", format: "number"},
        {field: "identity.size", label: "Size", format: "bytes"},
        {field: "identity.enabled", label: "Enabled", format: "boolean"},
        {field: "identity.duration", label: "Duration", format: "duration"},
        {field: "identity.at", label: "At", format: "timestamp"},
        {field: "identity.invalid", label: "Invalid", format: "number"},
        {field: "identity.precise", label: "Precise", format: "number"},
      ], subtitle: "{environment}"}}
    const result = markup({...provider, identity}, [type])
    for (const value of ["1,024", "2,048 B", "否", "17ms", identity.at, "not-a-number", identity.precise]) expect(result).toContain(value)
  })

  it.each(["number", "bytes"] as const)("preserves every fractional digit in a legal %s identity field", (format) => {
    const original = "0.0000012345678901234567"
    const resource = {...provider, identity: {device: "edge", precise: original}}
    const field = {field: "identity.precise", label: "Precise identity", format}
    const type: DisplayResourceType = {...providerType, identity_key: ["device", "precise"],
      display: {...providerType.display, subtitle: "{environment}", list_fields: [field], detail_fields: [field]}}
    for (const detail of [false, true]) {
      const result = markup(resource, [type], detail)
      expect(result).toContain(original)
      expect(result).not.toContain("0.00000123456789012346")
      expect(projectResourceDisplay(resource, [type], detail).fields[0].value).toBe(original)
    }
  })

  it.each(["display", "list_fields", "detail_fields"] as const)("rejects extra %s properties according to the closed display contract", (location) => {
    const type = structuredClone(providerType)
    if (location === "display") Object.assign(type.display, {unexpected: "not registered"})
    else type.display[location] = [{field: "identity.address", label: "Address", format: "text", unexpected: true} as typeof type.display.list_fields[number]]
    for (const detail of [false, true]) {
      expect(projectResourceDisplay(provider, [type], detail).fallback).toBe(true)
      const result = markup(provider, [type], detail)
      expect(result).toContain("暂无匹配的有效显示说明")
      expect(result).toContain("192.0.2.17")
      expect(result).not.toContain("not registered")
    }
  })
})
