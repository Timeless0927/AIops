import type { components } from "@/api/schema"
import { request, write } from "@/api/transport"

export type PolicyListResponse = components["schemas"]["RemediationPolicyListResponse"]
export type PolicyReadResponse = components["schemas"]["RemediationPolicyReadResponse"]
export type PolicyApprovalResponse = components["schemas"]["RemediationPolicyApprovalResponse"]
type ApproveRequest = components["schemas"]["RemediationPolicyApproveRequest"]
type RevokeRequest = components["schemas"]["RemediationPolicyRevokeRequest"]
const collection = "/api/v1/remediation-policies"

export function listRemediationPolicies() {
  return request<PolicyListResponse>(collection)
}

export function getRemediationPolicy(policyId: string, revision?: number) {
  const path = `${collection}/${encodeURIComponent(policyId)}`
  return request<PolicyReadResponse>(revision === undefined ? path : `${path}/revisions/${revision}`)
}

export function approveRemediationPolicy(policyId: string, revision: number, body: ApproveRequest, signal?: AbortSignal) {
  return write<PolicyApprovalResponse>(`${collection}/${encodeURIComponent(policyId)}/revisions/${revision}/approvals`, "POST", body, undefined, signal)
}

export function revokeRemediationPolicyApproval(approvalId: string, body: RevokeRequest, signal?: AbortSignal) {
  return write<PolicyApprovalResponse>(`${collection}/approvals/${encodeURIComponent(approvalId)}/revoke`, "POST", body, undefined, signal)
}
