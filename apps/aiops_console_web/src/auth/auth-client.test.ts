import { afterEach, describe, expect, it, vi } from "vitest"
import { MutationObserver, QueryClient } from "@tanstack/react-query"

import { ApiError } from "@/api/transport"
import { getActor, getSessionActor, logout, reauthenticate } from "./auth-client"

describe("authentication client", () => {
  afterEach(() => vi.unstubAllGlobals())

  it("normalizes Gateway authentication errors", async () => {
    vi.stubGlobal("crypto", {})
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify({
      request_id: "req-gateway",
      error: {code: "unauthorized", message: "authentication required"},
    }), {status: 401, headers: {"Content-Type": "application/json"}})))

    await expect(getActor()).rejects.toEqual(new ApiError(401, "unauthorized", "authentication required", "req-gateway", {request_id: "req-gateway", error: {code: "unauthorized", message: "authentication required"}}))
  })

  it.each([null, {id: "user-1", username: "alice", display_name: "Alice", roles: [], capabilities: [], is_platform_administrator: false}])(
    "loads the server session projection for actor=%s without a protected probe", async (actor) => {
      const fetch = vi.fn().mockResolvedValue(new Response(JSON.stringify({request_id: "req-session", actor})))
      vi.stubGlobal("fetch", fetch)

      await expect(getSessionActor()).resolves.toEqual(actor)
      expect(fetch).toHaveBeenCalledTimes(1)
      expect(fetch).toHaveBeenCalledWith("/auth/session", expect.objectContaining({credentials: "same-origin", cache: "no-store"}))
    },
  )

  it("preserves a real session projection error rather than reporting anonymous success", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify({
      request_id: "req-unavailable", error: {code: "unavailable", message: "Gateway unavailable"},
    }), {status: 503})))

    await expect(getSessionActor()).rejects.toMatchObject({status: 503, code: "unavailable", requestId: "req-unavailable"})
  })

  it("logs out through the empty CSRF POST contract", async () => {
    const fetch = vi.fn()
      .mockResolvedValueOnce(new Response(JSON.stringify({csrf_token: "csrf-logout"})))
      .mockResolvedValueOnce(new Response(JSON.stringify({})))
    vi.stubGlobal("fetch", fetch)

    await logout()

    expect(fetch).toHaveBeenNthCalledWith(2, "/auth/logout", expect.objectContaining({
      method: "POST",
      headers: expect.objectContaining({"X-CSRF-Token": "csrf-logout"}),
      body: undefined,
    }))
  })
})

describe("identity-scoped password reauthentication", () => {
  afterEach(() => vi.unstubAllGlobals())

  it.each([false, true])("preserves the password POST contract with optional signal=%s", async (withSignal) => {
    const fetch = vi.fn()
      .mockResolvedValueOnce(new Response(JSON.stringify({csrf_token: "reauth-csrf"})))
      .mockResolvedValueOnce(new Response(JSON.stringify({status: "ok"})))
    vi.stubGlobal("fetch", fetch)
    const signal = withSignal ? new AbortController().signal : undefined
    await expect(reauthenticate("synthetic-password", signal)).resolves.toEqual({status: "ok"})
    expect(fetch).toHaveBeenNthCalledWith(1, "/auth/csrf", expect.objectContaining({signal}))
    expect(fetch).toHaveBeenNthCalledWith(2, "/auth/reauth", expect.objectContaining({
      signal, method: "POST", body: JSON.stringify({password: "synthetic-password"}),
      headers: expect.objectContaining({"X-CSRF-Token": "reauth-csrf"}),
    }))
  })

  it("cannot send the old password after its scope is aborted during CSRF", async () => {
    let release!: (response: Response) => void
    const csrf = new Promise<Response>((resolve) => {release = resolve})
    const fetch = vi.fn().mockReturnValue(csrf)
    vi.stubGlobal("fetch", fetch)
    const controller = new AbortController()
    const result = reauthenticate("old-scope-password", controller.signal)
    const rejected = expect(result).rejects.toMatchObject({name: "AbortError"})
    controller.abort()
    release(new Response(JSON.stringify({csrf_token: "old-scope-csrf"})))
    await rejected
    expect(fetch).toHaveBeenCalledTimes(1)
    expect(fetch).toHaveBeenCalledWith("/auth/csrf", expect.objectContaining({signal: controller.signal}))
  })

  it("cancels the already-started reauth wait without claiming to undo a server write", async () => {
    const controller = new AbortController()
    let posted!: () => void
    const started = new Promise<void>((resolve) => {posted = resolve})
    const fetch = vi.fn().mockResolvedValueOnce(new Response(JSON.stringify({csrf_token: "csrf"})))
      .mockImplementationOnce((_path: string, init: RequestInit) => new Promise((_resolve, reject) => {
        init.signal!.addEventListener("abort", () => reject(init.signal!.reason), {once: true})
        posted()
      }))
    vi.stubGlobal("fetch", fetch)
    const result = reauthenticate("synthetic-password", controller.signal)
    const rejected = expect(result).rejects.toMatchObject({name: "AbortError"})
    await started; controller.abort(); await rejected
    expect(fetch).toHaveBeenCalledTimes(2)
    expect(fetch).toHaveBeenLastCalledWith("/auth/reauth", expect.objectContaining({signal: controller.signal}))
  })
})

it("remains a unary Query mutation callback without treating its context as an AbortSignal", async () => {
  const fetch = vi.fn()
    .mockResolvedValueOnce(new Response(JSON.stringify({csrf_token: "csrf"})))
    .mockResolvedValueOnce(new Response(JSON.stringify({status: "ok"})))
  vi.stubGlobal("fetch", fetch)
  const client = new QueryClient()
  try {
    const mutation = new MutationObserver(client, {mutationFn: reauthenticate})
    await expect(mutation.mutate("synthetic-password")).resolves.toEqual({status: "ok"})
    expect(fetch).toHaveBeenNthCalledWith(1, "/auth/csrf", expect.objectContaining({signal: undefined}))
    expect(fetch).toHaveBeenNthCalledWith(2, "/auth/reauth", expect.objectContaining({signal: undefined, body: JSON.stringify({password: "synthetic-password"})}))
  } finally {client.clear(); vi.unstubAllGlobals()}
})
