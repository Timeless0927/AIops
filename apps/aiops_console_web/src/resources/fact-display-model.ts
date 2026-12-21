import type { components } from "@/api/schema"

export type AcceptedFact = components["schemas"]["DshFactsResponse"]["facts"][number]
export type FactContext = components["schemas"]["DshFactContext"]
export type FactReference = components["schemas"]["DshFactReference"]
type Level = "info" | "warning" | "critical"
export type FactCell = {text: string; format: string}
export type FactSection = {type: string; title: string; headings: string[]; rows: FactCell[][]; levels: (Level | null)[]; omitted: number}
export type FactProjection = {title: string; summary: string; metadata: {label: string; value: string}[]; sections: FactSection[]; level: Level | null; fallback: string | null}
const formats = new Set(["text", "mono", "badge", "number", "bytes", "duration", "timestamp", "boolean"])
const forbidden = new Set(["__proto__", "prototype", "constructor"])
const levels: Level[] = ["info", "warning", "critical"]
const invalid = () => { throw new Error("invalid_display") }
const record = (v: unknown): v is Record<string, unknown> => typeof v === "object" && v !== null && !Array.isArray(v)

// Bound traversal before serialization. Neither getters nor inherited properties are evaluated.
export function boundedFactText(value: unknown, limit = 32768) {
  let nodes = 0
  let remaining = limit
  let omitted = false
  function visit(v: unknown, depth: number): unknown {
    if (++nodes > 2000 || depth > 6 || remaining <= 0) { omitted = true; return "[已省略]" }
    if (typeof v === "string") {
      const result = v.slice(0, remaining)
      omitted ||= result.length !== v.length
      remaining -= result.length
      return result
    }
    if (v === null || typeof v === "boolean" || (typeof v === "number" && Number.isFinite(v))) { remaining -= 16; return v }
    if (typeof v !== "object") { omitted = true; return "[不可展示]" }
    if (Array.isArray(v)) {
      const result: unknown[] = []
      for (let i = 0; i < v.length; i++) {
        if (i >= 200 || nodes >= 2000 || remaining <= 0) { omitted = true; break }
        const descriptor = Object.getOwnPropertyDescriptor(v, String(i))
        if (!descriptor || !("value" in descriptor)) { omitted = true; continue }
        result.push(visit(descriptor.value, depth + 1))
      }
      return result
    }
    const result: Record<string, unknown> = Object.create(null)
    let count = 0
    for (const key in v) {
      if (!Object.hasOwn(v, key)) continue
      if (++count > 200 || nodes >= 2000 || remaining <= 0) { omitted = true; break }
      const descriptor = Object.getOwnPropertyDescriptor(v, key)
      if (!descriptor || !("value" in descriptor) || forbidden.has(key)) { omitted = true; continue }
      remaining -= key.length
      result[key.slice(0, 256)] = visit(descriptor.value, depth + 1)
    }
    return result
  }
  const projected = visit(value, 0)
  const text = typeof projected === "string" ? projected : JSON.stringify(projected)
  omitted ||= text.length > limit
  return {text: text.slice(0, limit) + (omitted ? "…（内容已省略）" : ""), omitted}
}

function keys(value: unknown, required: string[], optional: string[] = []): asserts value is Record<string, unknown> {
  if (!record(value) || required.some((key) => !Object.hasOwn(value, key))
    || Object.keys(value).some((key) => ![...required, ...optional].includes(key))) invalid()
}
function string(value: unknown, max = 2048): string {
  if (typeof value !== "string" || !value.trim() || value.length > max) return invalid()
  return value
}
function array(value: unknown, max: number): unknown[] {
  if (!Array.isArray(value) || value.length > max) return invalid()
  return value
}
function pathValue(root: unknown, path: unknown, fact: boolean, rows = false): unknown {
  const p = checkedPath(path, fact, rows)
  let value = root
  for (const segment of p.replace(/\[\]$/, "").split(".")) {
    const descriptor = record(value) ? Object.getOwnPropertyDescriptor(value, segment) : undefined
    if (!descriptor || !("value" in descriptor)) return invalid()
    value = descriptor.value
  }
  if (rows && !Array.isArray(value)) return invalid()
  return value
}
function checkedPath(path: unknown, fact: boolean, rows = false) {
  const p = string(path, 256)
  if (!/^[A-Za-z_][A-Za-z0-9_]*(?:\[\])?(?:\.[A-Za-z_][A-Za-z0-9_]*(?:\[\])?){0,5}$/.test(p)
    || (fact && !p.startsWith("data.")) || (rows ? !p.endsWith("[]") || p.slice(0, -2).includes("[]") : p.includes("[]"))) return invalid()
  if (p.replace(/\[\]$/, "").split(".").some((segment) => forbidden.has(segment))) return invalid()
  return p
}

function template(value: unknown, fact: unknown) {
  const s = string(value)
  if (/\{\{|\}\}|\$\{/.test(s)) return invalid()
  let result = ""
  let previous = 0
  for (const match of s.matchAll(/\{([^{}]+)\}|[{}]/g)) {
    if (!match[1]) return invalid()
    result += s.slice(previous, match.index) + cell(pathValue(fact, match[1], true), "text").text
    previous = match.index! + match[0].length
    if (result.length > 8192) return invalid()
  }
  result += s.slice(previous)
  if (result.length > 8192) return invalid()
  return result
}
function cell(value: unknown, format: unknown): FactCell {
  if (typeof format !== "string" || !formats.has(format)) return invalid()
  if (value === null) return {text: "未提供", format}
  if (format === "boolean" && typeof value !== "boolean") return invalid()
  if (["number", "bytes", "duration"].includes(format) && (typeof value !== "number" || !Number.isFinite(value))) return invalid()
  if (format === "timestamp" && (typeof value !== "string" || !/^\d{4}-\d\d-\d\dT/.test(value) || !Number.isFinite(Date.parse(value)))) return invalid()
  const rendered = boundedFactText(value, 4096)
  return {text: format === "boolean" ? value ? "是" : "否" : format === "bytes" ? `${rendered.text} B`
    : format === "duration" ? `${rendered.text} 秒` : rendered.text, format}
}
function severityRules(value: unknown, fact: boolean) {
  return (value === undefined ? [] : array(value, 20)).map((rule) => {
    keys(rule, ["when", "level"])
    keys(rule.when, ["path", "op", "value"])
    checkedPath(rule.when.path, fact)
    if (!levels.includes(rule.level as Level) || !["eq", "ne", "gt", "lt", "in"].includes(String(rule.when.op))) return invalid()
    if (rule.when.op === "in") array(rule.when.value, 200)
    if (["gt", "lt"].includes(String(rule.when.op)) && (typeof rule.when.value !== "number" || !Number.isFinite(rule.when.value))) return invalid()
    return {level: rule.level, when: rule.when}
  })
}
function severity(value: unknown, root: unknown, fact: boolean): Level | null {
  let level: Level | null = null
  for (const rule of severityRules(value, fact)) {
    const actual = pathValue(root, rule.when.path, fact)
    const expected = rule.when.value
    let matches = false
    switch (rule.when.op) {
      case "eq": matches = actual === expected; break
      case "ne": matches = actual !== expected; break
      case "gt": case "lt":
        if (typeof actual !== "number" || !Number.isFinite(actual) || typeof expected !== "number" || !Number.isFinite(expected)) return invalid()
        matches = rule.when.op === "gt" ? actual > expected : actual < expected; break
      case "in": matches = array(expected, 200).includes(actual); break
      default: return invalid()
    }
    if (matches && (level === null || levels.indexOf(rule.level as Level) > levels.indexOf(level))) level = rule.level as Level
  }
  return level
}
function section(value: unknown, fact: unknown): FactSection {
  if (!record(value)) return invalid()
  const kind = value.type
  const optional = ["title", "severity"]
  if (kind === "kv") keys(value, ["type", "fields"], optional)
  else if (kind === "table") keys(value, ["type", "rows", "columns"], [...optional, "max_rows"])
  else if (kind === "list") keys(value, ["type", "rows", "fields"], [...optional, "max_rows"])
  else if (kind === "series") keys(value, ["type", "rows", "time", "value"], optional)
  else if (kind === "text") keys(value, ["type", "path"], optional)
  else return invalid()
  severityRules(value.severity, kind === "text" || kind === "kv")
  const title = value.title === undefined ? "" : template(value.title, fact)
  const result: FactSection = {type: String(kind), title, headings: [], rows: [], levels: [], omitted: 0}
  if (kind === "text") {
    result.rows = [[cell(pathValue(fact, value.path, true), "text")]]
    result.levels = [severity(value.severity, fact, true)]
    return result
  }
  if (kind === "kv") {
    result.headings = ["字段", "值"]
    result.rows = array(value.fields, 20).map((field) => {
      keys(field, ["path", "label", "format"])
      return [cell(string(field.label, 200), "text"), cell(pathValue(fact, field.path, true), field.format)]
    })
    result.levels = result.rows.map(() => severity(value.severity, fact, true))
    return result
  }
  const rows = pathValue(fact, value.rows, true, true) as unknown[]
  const max = value.max_rows === undefined ? 200 : value.max_rows
  if (typeof max !== "number" || !Number.isInteger(max) || max < 1 || max > 200) return invalid()
  const shown = rows.slice(0, max)
  result.omitted = rows.length - shown.length
  if (kind === "series") {
    checkedPath(value.time, false)
    checkedPath(value.value, false)
    const samples = shown.map((row) => [cell(pathValue(row, value.time, false), "timestamp"), cell(pathValue(row, value.value, false), "number")])
    result.headings = ["样本数", "首值", "末值", "开始时间", "结束时间"]
    result.rows = samples.length ? [[cell(rows.length, "number"), samples[0][1], samples.at(-1)![1], samples[0][0], samples.at(-1)![0]]] : []
    result.levels = [shown.reduce<Level | null>((current, row) => {
      const next = severity(value.severity, row, false)
      return next && (!current || levels.indexOf(next) > levels.indexOf(current)) ? next : current
    }, null)]
  } else {
    const fields = array(kind === "table" ? value.columns : value.fields, 20)
    for (const field of fields) { keys(field, ["path", "label", "format"]); result.headings.push(string(field.label, 200)) }
    result.rows = shown.map((row) => fields.map((field) => {
      const f = field as Record<string, unknown>
      return cell(pathValue(row, f.path, false), f.format)
    }))
    // Validate empty-table field syntax too, without inventing a data row.
    for (const field of fields) {
      const f = field as Record<string, unknown>
      checkedPath(f.path, false)
      if (!formats.has(String(f.format))) return invalid()
    }
    result.levels = shown.map((row) => severity(value.severity, row, false))
  }
  return result
}

export function projectFactDisplay(item: AcceptedFact): FactProjection {
  const f = item.fact
  const metadata = [
    {label: "Fact ID", value: f.fact_id},
    {label: "工具 revision", value: item.tool_revision},
    {label: "目标", value: "target_id" in f ? f.target_id : f.deployment_target_id},
    {label: "来源", value: boundedFactText(f.source, 4096).text},
    {label: "观测时间", value: f.observed_at},
    {label: "gaps", value: f.gaps.length ? f.gaps.join(" · ") : "无已报告缺口"},
    ...("query_type" in f ? [{label: "Query type", value: f.query_type}] : [{label: "资源类型", value: f.resource_type}]),
  ]
  try {
    const bounded = boundedFactText(item.display, 8192)
    if (bounded.omitted || new TextEncoder().encode(JSON.stringify(item.display)).length > 8192) return invalid()
    keys(item.display, ["title", "sections"], ["summary", "severity"])
    const model: FactProjection = {title: template(item.display.title, f), summary: item.display.summary === undefined ? "" : template(item.display.summary, f),
      metadata, sections: array(item.display.sections, 8).map((s) => section(s, f)), level: severity(item.display.severity, f, true), fallback: null}
    if (JSON.stringify(model.sections).length + model.title.length + model.summary.length > 32768) return invalid()
    return model
  } catch {
    return {title: "工具事实", summary: "显示说明不可用，已回退为有界文本。", metadata, sections: [], level: null, fallback: boundedFactText(f.data).text}
  }
}
