import { afterEach, describe, expect, it, vi } from "vitest"
import { ApiError } from "@/api/transport"
import { getRemediationPolicy, listRemediationPolicies, approveRemediationPolicy, revokeRemediationPolicyApproval } from "./remediation-policy-client"

afterEach(() => vi.unstubAllGlobals())

describe("Remediation Policy client", () => {
  it("keeps the read envelope, registered displays and unavailable usage", async () => {
    const body = {request_id: "policy-list", remediation_policies: [], registered_actions: [],
      automation: {execution_available: false, platform_limits: null, usage: null, reason: "automation_unavailable"}}
    const fetch = vi.fn().mockResolvedValue(new Response(JSON.stringify(body)))
    vi.stubGlobal("fetch", fetch)
    expect(await listRemediationPolicies()).toEqual(body)
    expect(fetch).toHaveBeenCalledWith("/api/v1/remediation-policies", expect.objectContaining({credentials: "same-origin"}))
    expect(fetch.mock.calls[0][1].method).toBeUndefined()
  })

  it("encodes the exact policy identity and selects the formal revision path", async () => {
    const fetch = vi.fn().mockImplementation(() => Promise.resolve(new Response(JSON.stringify({request_id: "detail"}))))
    vi.stubGlobal("fetch", fetch)
    await getRemediationPolicy("policy/part ?#")
    await getRemediationPolicy("policy/part ?#", 7)
    expect(fetch.mock.calls.map(([path]) => path)).toEqual([
      "/api/v1/remediation-policies/policy%2Fpart%20%3F%23",
      "/api/v1/remediation-policies/policy%2Fpart%20%3F%23/revisions/7",
    ])
    expect(fetch.mock.calls.every(([, init]) => init.method === undefined)).toBe(true)
  })

  it.each([401, 403, 404, 500])("preserves a %s failure and its request identity", async (status) => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify({request_id: `policy-${status}`,
      error: {code: "policy_read_failed", message: "read denied"}}), {status})))
    await expect(getRemediationPolicy("policy")).rejects.toMatchObject({
      status, code: "policy_read_failed", requestId: `policy-${status}`,
    } satisfies Partial<ApiError>)
  })
})


describe("Policy approval client", () => {
  it("uses exact revision/hash and fixed intent keys through cookie CSRF without adding CAS fields", async () => {
    const calls: {path: string; init?: RequestInit}[] = []
    vi.stubGlobal("fetch", vi.fn().mockImplementation((path, init) => {
      calls.push({path, init})
      return Promise.resolve(new Response(JSON.stringify(path === "/auth/csrf" ? {csrf_token: "csrf"} : {request_id: "receipt", remediation_policy_approval: {id: "approval"}})))
    }))
    const body = {content_hash: "a".repeat(64), reason: "explicit reason", idempotency_key: "fixed-intent"}
    await approveRemediationPolicy("policy/?", 2, body)
    await approveRemediationPolicy("policy/?", 2, body)
    await revokeRemediationPolicyApproval("approval/?", {reason: "withdraw", idempotency_key: "revoke-intent"})
    expect(calls.map((c) => c.path)).toEqual([
      "/auth/csrf", "/api/v1/remediation-policies/policy%2F%3F/revisions/2/approvals",
      "/auth/csrf", "/api/v1/remediation-policies/policy%2F%3F/revisions/2/approvals",
      "/auth/csrf", "/api/v1/remediation-policies/approvals/approval%2F%3F/revoke",
    ])
    for (const c of calls.filter((c) => c.init?.method === "POST")) {
      expect(c.init?.credentials).toBe("same-origin")
      expect(c.init?.headers).toMatchObject({"X-CSRF-Token": "csrf", "Content-Type": "application/json"})
    }
    expect(JSON.parse(calls[1].init!.body as string)).toEqual(body)
    expect(calls[3].init!.body).toBe(calls[1].init!.body)
    expect(JSON.parse(calls[5].init!.body as string)).toEqual({reason: "withdraw", idempotency_key: "revoke-intent"})
  })
  it("preserves an uncertain write failure and never retries automatically", async () => {
    const fetch = vi.fn().mockResolvedValueOnce(new Response(JSON.stringify({csrf_token: "csrf"})))
      .mockResolvedValueOnce(new Response(JSON.stringify({request_id: "write-500", error: {code: "policy_write_failed", message: "unavailable"}}), {status: 500}))
    vi.stubGlobal("fetch", fetch)
    await expect(approveRemediationPolicy("p", 1, {content_hash: "a".repeat(64), reason: "review", idempotency_key: "intent"})).rejects.toMatchObject({status: 500, code: "policy_write_failed", requestId: "write-500"})
    expect(fetch).toHaveBeenCalledTimes(2)
  })
})
