import { afterEach, describe, expect, it, vi } from "vitest"

import { createChatSession } from "./chat-client"

describe("Chat client", () => {
  afterEach(() => vi.unstubAllGlobals())

  it("creates every new conversation with an explicit immutable dsh engine", async () => {
    const fetch = vi.fn()
      .mockResolvedValueOnce(new Response(JSON.stringify({csrf_token: "csrf"})))
      .mockResolvedValueOnce(new Response(JSON.stringify({chat_session: {id: "dsh-1", engine: "dsh"}})))
      .mockResolvedValueOnce(new Response(JSON.stringify({csrf_token: "csrf"})))
      .mockResolvedValueOnce(new Response(JSON.stringify({chat_session: {id: "chat-1", engine: "dsh"}})))
    vi.stubGlobal("fetch", fetch)
    await createChatSession("dsh", "stable-create-key")
    await createChatSession()
    expect(JSON.parse(fetch.mock.calls[1][1].body)).toEqual({idempotency_key: "stable-create-key", engine: "dsh"})
    expect(JSON.parse(fetch.mock.calls[3][1].body)).toEqual({idempotency_key: expect.any(String), engine: "dsh"})
  })
})
