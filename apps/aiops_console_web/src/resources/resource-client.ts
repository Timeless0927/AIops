import type { components } from "@/api/schema"
import { request } from "@/api/transport"

export type ResourceWorkspace = components["schemas"]["ResourceWorkspaceResponse"]

export function listResourceWorkspace() {
  return request<ResourceWorkspace>("/api/v1/resources")
}

export type ResourceTypes = components["schemas"]["ResourceTypeViewListResponse"]["resource_types"]

export async function listResourceTypes() {
  const response = await request<components["schemas"]["ResourceTypeViewListResponse"]>("/api/v1/resource-types")
  return response.resource_types
}
