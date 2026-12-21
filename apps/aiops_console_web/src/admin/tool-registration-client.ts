import type { components } from "@/api/schema"
import { request, write } from "@/api/transport"

export type ToolRegistration = components["schemas"]["ToolRegistration"]
export type ToolDraft = Omit<components["schemas"]["ToolRegistrationRequest"], "reason">
type Transition = components["schemas"]["ToolRegistrationTransitionRequest"]
const root = "/api/v1/admin/tool-registrations"

export function listToolRegistrations() {
  return request<components["schemas"]["ToolRegistrationListResponse"]>(root).then((value) => value.tool_registrations)
}

export function getToolRegistration(revision: string) {
  return request<components["schemas"]["ToolRegistrationResponse"]>(root + "/" + encodeURIComponent(revision))
    .then((value) => value.tool_registration)
}

export function registerTool(draft: ToolDraft, reason: string) {
  return write<components["schemas"]["ToolRegistrationResponse"]>(root, "POST", {...draft, reason})
    .then((value) => value.tool_registration)
}

export function approveToolRegistration(revision: string, body: Transition) {
  return write<components["schemas"]["ToolRegistrationResponse"]>(root + "/" + encodeURIComponent(revision) + "/approve", "POST", body)
    .then((value) => value.tool_registration)
}
