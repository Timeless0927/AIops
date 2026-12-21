import { afterEach, describe, expect, it, vi } from "vitest"

import { ApiError, newClientId, write } from "./transport"

describe("API transport", () => {
  afterEach(() => vi.unstubAllGlobals())

  it("generates client IDs when randomUUID is unavailable on remote HTTP", () => {
    vi.stubGlobal("crypto", {})

    expect(newClientId()).toMatch(/^req-[a-z0-9]+-[a-z0-9]+$/)
  })
})

// Exercise the public transport across its real CSRF -> mutation fetch seam.
describe("abortable CSRF writes", () => {
  afterEach(() => vi.unstubAllGlobals())

  it("starts no request when the scope is already cancelled", async () => {
    const fetch = vi.fn()
    vi.stubGlobal("fetch", fetch)
    const controller = new AbortController()
    controller.abort()
    await expect(write("/mutation", "POST", {}, undefined, controller.signal)).rejects.toMatchObject({name: "AbortError"})
    expect(fetch).not.toHaveBeenCalled()
  })

  it.each(["response", "body"])("does not POST after cancellation while the CSRF %s is pending even if fetch ignores abort", async (stage) => {
    let release!: () => void
    const waiting = new Promise<void>((resolve) => {release = resolve})
    let entered!: () => void
    const ready = new Promise<void>((resolve) => {entered = resolve})
    const csrf = {ok: true, json: async () => {
      if (stage === "body") {entered(); await waiting}
      return {csrf_token: "csrf"}
    }}
    const fetch = vi.fn(async () => {
      if (stage === "response") {entered(); await waiting}
      return csrf
    })
    vi.stubGlobal("fetch", fetch)
    const controller = new AbortController()
    const result = write("/mutation", "POST", {reason: "explicit"}, "req-fixed", controller.signal)
    const rejected = expect(result).rejects.toMatchObject({name: "AbortError"})
    await ready
    controller.abort(); release()
    await rejected
    expect(fetch).toHaveBeenCalledTimes(1)
    expect(fetch).toHaveBeenCalledWith("/auth/csrf", expect.objectContaining({signal: controller.signal}))
  })

  it("forwards the same signal, body, CSRF and explicit request ID into the final write", async () => {
    const fetch = vi.fn()
      .mockResolvedValueOnce(new Response(JSON.stringify({csrf_token: "csrf"})))
      .mockResolvedValueOnce(new Response(JSON.stringify({receipt: "owner"})))
    vi.stubGlobal("fetch", fetch)
    const controller = new AbortController()
    await expect(write("/mutation", "POST", {reason: "explicit"}, "req-fixed", controller.signal)).resolves.toEqual({receipt: "owner"})
    expect(fetch).toHaveBeenNthCalledWith(1, "/auth/csrf", expect.objectContaining({signal: controller.signal, credentials: "same-origin"}))
    expect(fetch).toHaveBeenNthCalledWith(2, "/mutation", expect.objectContaining({
      signal: controller.signal, method: "POST", body: JSON.stringify({reason: "explicit"}),
      headers: expect.objectContaining({"X-CSRF-Token": "csrf", "X-Request-ID": "req-fixed"}),
    }))
  })

  it("preserves Gateway errors without dispatching after rejected CSRF", async () => {
    const fetch = vi.fn().mockResolvedValue(new Response(JSON.stringify({request_id: "req-denied", error: {code: "unauthorized", message: "denied"}}), {status: 401}))
    vi.stubGlobal("fetch", fetch)
    await expect(write("/mutation", "POST")).rejects.toEqual(new ApiError(401, "unauthorized", "denied", "req-denied", {request_id: "req-denied", error: {code: "unauthorized", message: "denied"}}))
    expect(fetch).toHaveBeenCalledTimes(1)
  })
})
