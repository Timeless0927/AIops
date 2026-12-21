import { renderToStaticMarkup } from "react-dom/server"
import { describe, expect, it } from "vitest"
import { FactCards, projectFactDisplay, type AcceptedFact } from "./fact-display"
const item: AcceptedFact = {tool_revision: "pods@3", fact: {fact_id: "fact-original", tool_revision: "pods@3", resource_type: "k8s.deployment@1", target_id: "target-1", binding_fingerprint: "frozen", observed_at: "2026-11-05T01:00:00Z", source: {provider_kind: "builtin", ref: "pods@3"}, gaps: ["owner_unresolved"], data: {name: "checkout", ready: false, count: 2, size: 1024, age: 30, time: "2026-11-05T01:00:00Z", note: "<script>alert(1)</script> https://example.test", items: [{name: "pod-a", ready: false}], points: [{time: "2026-11-05T01:00:00Z", value: 1}, {time: "2026-11-05T01:01:00Z", value: 3}]}}, display: {title: "Pods {data.name}", summary: "Ready {data.ready}", sections: []}}
const withDisplay = (display: unknown) => ({...item, display}) as AcceptedFact

describe("Tool fact display public projection", () => {
  it("renders five sections, all formats, severity and original metadata", () => {
    const value = withDisplay({...item.display, severity: [{when: {path: "data.count", op: "gt", value: 1}, level: "critical"}], sections: [
      {type: "kv", fields: [
        {path: "data.name", label: "Name", format: "text"}, {path: "data.name", label: "Mono", format: "mono"},
        {path: "data.name", label: "Badge", format: "badge"}, {path: "data.count", label: "Count", format: "number"},
        {path: "data.size", label: "Size", format: "bytes"}, {path: "data.age", label: "Age", format: "duration"},
        {path: "data.time", label: "Time", format: "timestamp"}, {path: "data.ready", label: "Ready", format: "boolean"}]},
      {type: "table", rows: "data.items[]", columns: [{path: "name", label: "Pod", format: "text"}], severity: [{when: {path: "ready", op: "eq", value: false}, level: "warning"}]},
      {type: "list", rows: "data.items[]", fields: [{path: "name", label: "Pod", format: "mono"}]},
      {type: "series", rows: "data.points[]", time: "time", value: "value"}, {type: "text", path: "data.note"}]})
    const model = projectFactDisplay(value)
    expect(model.fallback).toBeNull()
    expect(model.sections.map((s) => s.type)).toEqual(["kv", "table", "list", "series", "text"])
    expect(model.sections[3].rows[0].map((c) => c.text)).toEqual(["2", "1", "3", "2026-11-05T01:00:00Z", "2026-11-05T01:01:00Z"])
    const html = renderToStaticMarkup(<FactCards facts={[value]} ids={[item.fact.fact_id]} />)
    for (const text of ["pods@3", "target-1", "owner_unresolved", "Fact ID", "观测时间", "严重", "警告", "1024 B", "30 秒", "样本数", "&lt;script&gt;"]) expect(html).toContain(text)
    expect(html).not.toContain("<script>"); expect(html).not.toContain('href=')
  })
  it.each([
    {title: "{data.constructor}", sections: []}, {title: "{{data.name}}", sections: []},
    {title: "$" + "{data.name}", sections: []}, {title: "{data.name.toUpperCase()}", sections: []},
    {title: "{source.ref}", sections: []}, {title: "{data.missing}", sections: []},
    {title: "Facts", sections: [{type: "html", path: "data.note"}]},
    {title: "Facts", sections: [{type: "text", path: "data.__proto__.name"}]},
    {title: "Facts", sections: [{type: "kv", fields: [{path: "data.name", label: "x", format: "html"}]}]},
    {title: "Facts", sections: [{type: "table", rows: "data.items[]", columns: [{path: "missing", label: "x", format: "text"}]}]},
    {title: "Facts", sections: [], severity: [{when: {path: "data.count", op: "exec", value: 1}, level: "warning"}]},
    {title: "Facts", sections: [], metadata: "override"},
  ])("falls back without losing metadata: %j", (display) => {
    const model = projectFactDisplay(withDisplay(display))
    expect(model.fallback).toContain("checkout")
    expect(model.metadata.find((f) => f.label === "工具 revision")?.value).toBe("pods@3")
    expect(model.sections).toEqual([])
  })
  it("bounds expansion and rows and exposes omissions", () => {
    const value = structuredClone(item)
    value.fact.data = {note: "x".repeat(50000), items: Array.from({length: 205}, (_, i) => ({name: "pod-" + i}))}
    value.display = {title: "Facts", sections: [{type: "text", path: "data.note"}, {type: "table", rows: "data.items[]", max_rows: 2, columns: [{path: "name", label: "Pod", format: "text"}]}]}
    const html = renderToStaticMarkup(<FactCards facts={[value]} ids={[value.fact.fact_id]} />)
    for (const text of ["展开内容", "内容已省略", "已省略 203 行"]) expect(html).toContain(text)
    expect(html.length).toBeLessThan(20000)
    expect(projectFactDisplay(withDisplay({title: "界".repeat(3000), sections: []})).fallback).not.toBeNull()
  })
  it("preserves historical origin and unavailable payload without invention", () => {
    const html = renderToStaticMarkup(<FactCards facts={[]} ids={["prefetch", "preflight"]} context={{input_operation_id: "new", references: [{fact_id: "prefetch", origin_input_id: "old", observed_at: null, relation: "historical"}]}} />)
    for (const text of ["历史复用", "old", "未留存", "未获取展示数据"]) expect(html).toContain(text)
    expect(html).not.toContain("1970"); expect(html).not.toContain("本轮采集")
  })
  it("labels same-input references against the actual latest submission", () => {
    const context = {input_operation_id: "old", references: [{fact_id: "old-fact", origin_input_id: "old", observed_at: null, relation: "same_input" as const}]}
    const old = renderToStaticMarkup(<FactCards facts={[]} ids={["old-fact"]} context={context} currentInputId="latest" />)
    expect(old).toContain("原输入采集"); expect(old).not.toContain("本轮采集")
    const current = renderToStaticMarkup(<FactCards facts={[]} ids={["old-fact"]} context={context} currentInputId="old" />)
    expect(current).toContain("本轮采集")
  })
  it("shows the exact accepted observability revision without changing its original payload", () => {
    const value: AcceptedFact = {tool_revision: "prometheus_metrics@7", fact: {fact_id: "metric", deployment_target_id: "target", binding_fingerprint: "frozen", observed_at: "2026-11-05T01:00:00Z", source: {integration_id: "prom", integration_revision: "integration-3", capability_version: "v1"}, scope: {cluster_id: "c", namespace: "n", deployment: "d"}, query: {rendered_digest: "digest", start: "2026-11-05T00:00:00Z", end: "2026-11-05T01:00:00Z"}, query_type: "prometheus.metric.v1", gaps: ["owner_coverage_limited"], data: {metric: "pod_ready", unit: "bool", window: {start: "2026-11-05T00:00:00Z", end: "2026-11-05T01:00:00Z", step_seconds: 15}, series: [], series_count: 0, omitted_series: 0}}, display: {title: "Metrics", sections: []}}
    const original = JSON.stringify(value.fact)
    const model = projectFactDisplay(value)
    expect(model.metadata.find((f) => f.label === "工具 revision")?.value).toBe("prometheus_metrics@7")
    expect(JSON.stringify(value.fact)).toBe(original)
    expect(value.fact).not.toHaveProperty("tool_revision")
    expect(renderToStaticMarkup(<FactCards facts={[value]} ids={[value.fact.fact_id]} />)).not.toContain("在途缺口")
    expect(model.metadata.find((f) => f.label === "Query type")?.value).toBe("prometheus.metric.v1")
    expect(model.metadata.find((f) => f.label === "来源")?.value).toContain("integration-3")
  })
  it("rejects empty-row invalid paths and never invokes getters on fallback", () => {
    const empty = {...item, fact: {...item.fact, data: {...item.fact.data, empty: []}}}
    expect(projectFactDisplay({...empty, display: {title: "Bad", sections: [{type: "series", rows: "data.empty[]", time: "constructor", value: "value"}]}} as AcceptedFact).fallback).not.toBeNull()
    expect(projectFactDisplay({...empty, display: {title: "Bad", sections: [{type: "table", rows: "data.empty[]", columns: [], severity: [{when: {path: "constructor", op: "eq", value: 1}, level: "warning"}]}]}} as AcceptedFact).fallback).not.toBeNull()
    const malicious = structuredClone(item)
    Object.defineProperty(malicious.fact.data, "nested", {enumerable: true, get() {throw new Error("getter executed")}})
    malicious.display = {title: "Bad", sections: [{type: "text", path: "data.nested"}]}
    expect(() => projectFactDisplay(malicious)).not.toThrow()
    expect(projectFactDisplay(malicious).fallback).toContain("已省略")
  })
  it.each(["ne", "lt", "in"] as const)("evaluates the allowed %s rule without expression evaluation", (op) => {
    const value = op === "in" ? [1, 2] : op === "ne" ? 0 : 3
    expect(projectFactDisplay(withDisplay({...item.display, severity: [{when: {path: "data.count", op, value}, level: "info"}]})).level).toBe("info")
  })

})
