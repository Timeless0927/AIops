import type { components } from "@/api/schema"
import { request, write } from "@/api/transport"

export type ResourceTypeRegistration = components["schemas"]["ResourceTypeRegistration"]
export type ResourceTypeDraft = Omit<components["schemas"]["ResourceTypeRegistrationRequest"], "reason">
type Transition = components["schemas"]["ResourceTypeTransitionRequest"]
const root = "/api/v1/admin/resource-types"

export function listResourceTypeRegistrations() {
  return request<components["schemas"]["ResourceTypeListResponse"]>(root).then((value) => value.resource_types)
}

export function getResourceTypeRegistration(revision: string) {
  return request<components["schemas"]["ResourceTypeResponse"]>(root + "/" + encodeURIComponent(revision))
    .then((value) => value.resource_type)
}

export function registerResourceType(draft: ResourceTypeDraft, reason: string) {
  return write<components["schemas"]["ResourceTypeResponse"]>(root, "POST", {...draft, reason})
    .then((value) => value.resource_type)
}

export function approveResourceType(revision: string, body: Transition) {
  return write<components["schemas"]["ResourceTypeResponse"]>(root + "/" + encodeURIComponent(revision) + "/approve", "POST", body)
    .then((value) => value.resource_type)
}
