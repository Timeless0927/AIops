import type { components } from "@/api/schema"

export type DisplayResource = components["schemas"]["DshResourceTarget"]
  | components["schemas"]["ResourceWorkspaceTarget"]
  | components["schemas"]["ResourceWorkspaceCandidate"]
export type DisplayResourceType = components["schemas"]["DshResourceTypeView"]
type Display = DisplayResourceType["display"]
type Format = Display["list_fields"][number]["format"]
export type ResourceDisplayField = { label: string; value: string; format: Format }

const formats = new Set(["text", "mono", "badge", "number", "bytes", "duration", "timestamp", "boolean"])
const icons = new Set(["server", "network", "database", "box", "cpu", "globe", "hard-drive"])
const displayKeys = new Set(["label", "icon", "category", "title", "subtitle", "list_fields", "detail_fields"])
const fieldKeys = new Set(["field", "label", "format"])
const forbiddenKeys = new Set(["__proto__", "prototype", "constructor"])
const missing = "未提供"

function record(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value)
}

function text(value: unknown, limit: number): value is string {
  return typeof value === "string" && value.trim().length > 0 && value.length <= limit
}

// Only explicit, own scalar values enter the template context. No general object traversal.
function displayValues(resource: DisplayResource, keys: string[]) {
  const values = new Map<string, string | null | undefined>([
    ["environment", resource.environment],
    ["team_name", resource.context.team_name],
    ["service_name", resource.context.service_name],
    ["cluster_name", resource.context.cluster_name],
  ])
  for (const key of keys) {
    const value = Object.hasOwn(resource.identity, key) ? resource.identity[key] : undefined
    values.set(`identity.${key}`, typeof value === "string" ? value : undefined)
  }
  return values
}

function interpolate(template: string, values: Map<string, string | null | undefined>): string | null {
  let result = ""
  let previous = 0
  for (const match of template.matchAll(/\{\{|\}\}|\{([^{}]+)\}|[{}]/g)) {
    result += template.slice(previous, match.index)
    if (match[0] === "{{") result += "{"
    else if (match[0] === "}}") result += "}"
    else if (match[1] && values.has(match[1])) result += values.get(match[1]) || missing
    else return null
    previous = match.index + match[0].length
    if (result.length > 8192) return null
  }
  result += template.slice(previous)
  return result.length <= 8192 ? result : null
}

function approvedDisplay(type: DisplayResourceType, resource: DisplayResource): Display | null {
  const display: unknown = type.display
  if (!Array.isArray(type.identity_key) || type.identity_key.length < 1 || type.identity_key.length > 20
    || type.identity_key.some((key) => typeof key !== "string" || !/^[A-Za-z_][A-Za-z0-9_]*$/.test(key) || forbiddenKeys.has(key))
    || new Set(type.identity_key).size !== type.identity_key.length || !record(display)) return null
  if (Object.keys(display).length !== displayKeys.size || Object.keys(display).some((key) => !displayKeys.has(key))) return null
  try {
    if (new TextEncoder().encode(JSON.stringify(display)).length > 8192) return null
  } catch { return null }
  if (!text(display.label, 200) || !text(display.category, 200) || !icons.has(display.icon as string)
    || !text(display.title, 2048) || !text(display.subtitle, 2048)) return null
  const values = displayValues(resource, type.identity_key)
  if (interpolate(display.title, values) === null || interpolate(display.subtitle, values) === null) return null
  for (const name of ["list_fields", "detail_fields"] as const) {
    const fields = display[name]
    if (!Array.isArray(fields) || fields.length > 20 || fields.some((field: unknown) =>
      !record(field) || Object.keys(field).length !== fieldKeys.size || Object.keys(field).some((key) => !fieldKeys.has(key))
      || !text(field.label, 200) || typeof field.field !== "string"
      || !values.has(field.field) || !formats.has(field.format as string))) return null
  }
  return display as Display
}

function formatValue(value: string | null | undefined, format: Format): string {
  if (value === undefined || value === null || value === "") return missing
  if (format === "boolean") return value === "true" ? "是" : value === "false" ? "否" : value
  if ((format === "number" || format === "bytes") && /^-?(?:0|[1-9]\d*)(?:\.\d+)?$/.test(value)) {
    const number = Number(value)
    // Preserve exact identity strings when numeric coercion would lose information.
    if (Number.isFinite(number) && Math.abs(number) <= Number.MAX_SAFE_INTEGER && String(number) === value) {
      const formatted = new Intl.NumberFormat("en-US", {maximumFractionDigits: 20}).format(number)
      // Intl can round fractions even when Number -> String preserved the original.
      if (formatted.replaceAll(",", "") === value) return format === "bytes" ? `${formatted} B` : formatted
    }
  }
  // Duration units and timestamp timezone are not specified by this contract; retain the original.
  return value
}

/** Pure display projection; availability and catalog visibility never confer authorization. */
export function projectResourceDisplay(resource: DisplayResource, resourceTypes: readonly DisplayResourceType[], detail = false) {
  const matches = resourceTypes.filter((type) => type.type_revision === resource.resource_type)
  const type = matches.length === 1 ? matches[0] : undefined
  const display = type ? approvedDisplay(type, resource) : null
  const candidate = "candidate_id" in resource
  const reference = candidate
    ? {kind: "candidate" as const, id: resource.candidate_id, historicalTargetId: resource.target_id}
    : {kind: "target" as const, id: resource.target_id}
  const values = displayValues(resource, type && display ? type.identity_key : [])
  const icon: Display["icon"] = display?.icon ?? "box"
  const fields: ResourceDisplayField[] = display
    ? display[detail ? "detail_fields" : "list_fields"].map((field) => ({
      label: field.label, value: formatValue(values.get(field.field), field.format), format: field.format,
    }))
    : Object.entries(resource.identity).filter(([, value]) => typeof value === "string")
      .map(([key, value]) => ({label: key, value: value || missing, format: "mono"}))
  return {
    reference,
    title: display ? interpolate(display.title, values)! : reference.id,
    subtitle: display ? interpolate(display.subtitle, values)! : null,
    label: display?.label ?? resource.resource_type ?? "未知资源类型",
    category: display?.category ?? null,
    icon,
    fallback: !display,
    fields,
    availability: "availability" in resource ? resource.availability : null,
    bindingState: candidate ? resource.binding_state : null,
  }
}
