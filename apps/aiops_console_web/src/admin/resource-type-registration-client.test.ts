import { afterEach, describe, expect, it, vi } from "vitest"
import {
  listResourceTypeRegistrations, getResourceTypeRegistration, registerResourceType, approveResourceType,
  type ResourceTypeDraft,
} from "./resource-type-registration-client"

afterEach(() => vi.unstubAllGlobals())
describe("resource type management HTTP interface", () => {
  it("reads exact revisions and writes draft/approval through CSRF with the server sequence", async () => {
    const registration = {type_revision: "synthetic.device@1", state: "draft", seq: 7, events: []}
    const fetch = vi.fn()
      .mockResolvedValueOnce(Response.json({resource_types: [registration]}))
      .mockResolvedValueOnce(Response.json({resource_type: registration}))
      .mockResolvedValueOnce(Response.json({csrf_token: "draft-csrf"}))
      .mockResolvedValueOnce(Response.json({resource_type: registration}, {status: 201}))
      .mockResolvedValueOnce(Response.json({csrf_token: "approve-csrf"}))
      .mockResolvedValueOnce(Response.json({resource_type: {...registration, state: "approved", seq: 8}}))
    vi.stubGlobal("fetch", fetch)
    const draft = {type_id: "synthetic.device", version: 1} as ResourceTypeDraft
    expect(await listResourceTypeRegistrations()).toEqual([registration])
    expect(await getResourceTypeRegistration("a/b@1")).toEqual(registration)
    expect(await registerResourceType(draft, "review draft")).toEqual(registration)
    expect(await approveResourceType("a/b@1", {expected_seq: 7, reason: "approve exact revision"})).toMatchObject({state: "approved", seq: 8})
    expect(fetch.mock.calls[1]).toEqual(["/api/v1/admin/resource-types/a%2Fb%401", expect.objectContaining({credentials: "same-origin"})])
    expect(fetch.mock.calls[3]).toEqual(["/api/v1/admin/resource-types", expect.objectContaining({
      method: "POST", headers: expect.objectContaining({"X-CSRF-Token": "draft-csrf"}),
      body: JSON.stringify({...draft, reason: "review draft"}),
    })])
    expect(fetch.mock.calls[5]).toEqual(["/api/v1/admin/resource-types/a%2Fb%401/approve", expect.objectContaining({
      method: "POST", headers: expect.objectContaining({"X-CSRF-Token": "approve-csrf"}),
      body: JSON.stringify({expected_seq: 7, reason: "approve exact revision"}),
    })])
    expect(fetch.mock.calls.some(([path]) => String(path).includes("/enable"))).toBe(false)
  })

  it.each([[403, "fresh_auth_required"], [409, "resource_type_conflict"], [500, "resource_write_failed"]])(
    "preserves %s/%s without retrying a mutation", async (status, code) => {
      const fetch = vi.fn().mockResolvedValueOnce(Response.json({csrf_token: "csrf"}))
        .mockResolvedValueOnce(Response.json({request_id: "rejected", error: {code, message: "rejected"}}, {status}))
      vi.stubGlobal("fetch", fetch)
      await expect(approveResourceType("device@1", {expected_seq: 2, reason: "check"}))
        .rejects.toMatchObject({status, code, requestId: "rejected"})
      expect(fetch).toHaveBeenCalledTimes(2)
    },
  )
  it("preserves an unknown transport outcome without resending", async () => {
    const fetch = vi.fn().mockResolvedValueOnce(Response.json({csrf_token: "csrf"})).mockRejectedValueOnce(new TypeError("connection closed"))
    vi.stubGlobal("fetch", fetch)
    await expect(approveResourceType("device@1", {expected_seq: 2, reason: "check"})).rejects.toThrow("connection closed")
    expect(fetch).toHaveBeenCalledTimes(2)
  })
})
