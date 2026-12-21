import { createContext, runInContext } from "node:vm"
import { afterEach, expect, it, vi } from "vitest"
import { InfiniteQueryObserver, QueryClient } from "@tanstack/react-query"

import { getDshHistory } from "@/chat/dsh-client"
import { imageEventRecorder, imageHistoryInit } from "../../e2e/history-observer.mjs"

afterEach(() => vi.unstubAllGlobals())

it("records a proven Query teardown cancellation separately from HTTP and unproven abort failures", async () => {
  const historyPath = "/api/v1/chat/sessions/controlled-chat/analysis/history"
  const queryKey = ["dsh", "controlled-chat", "history"]
  const cached = {chat_session_id: "controlled-chat", events: [], has_more: false}
  let time = 0, phase = "history-read"
  const diagnostics = imageEventRecorder(historyPath, () => phase, () => ++time)
  const calls = [], listeners = new Map(), subscribers = []
  const controlledFetch = (input, init) => {
    let resolve, reject
    const promise = new Promise((accept, fail) => { resolve = accept; reject = fail })
    init.signal.addEventListener("abort", () => reject(new DOMException("private reason omitted", "AbortError")), {once: true})
    calls.push({method: init.method ?? "GET", route: new URL(input, "http://controlled.invalid").pathname,
      signal: init.signal, resolve, reject})
    return promise
  }
  const context = createContext({
    Request, URL, location: {href: "http://controlled.invalid/chat/controlled-chat", origin: "http://controlled.invalid"},
    performance: {timeOrigin: 12345, now: () => ++time}, fetch: controlledFetch,
    addEventListener: (name, listener) => listeners.set(name, listener),
    __historyCapture: (value) => { diagnostics.browser(value); return Promise.resolve() },
  })
  runInContext(`(${imageHistoryInit.toString()})(${JSON.stringify({historyPath, bindingName: "__historyCapture"})})`, context)
  vi.stubGlobal("fetch", (input, init) => context.fetch(input, init))
  const client = new QueryClient({defaultOptions: {queries: {retry: false, gcTime: 0}}})
  const options = {queryKey, initialPageParam: undefined, queryFn: ({signal, pageParam}) => getDshHistory("controlled-chat", pageParam, signal),
    getNextPageParam: () => undefined, retry: false, gcTime: 0, refetchOnWindowFocus: false, refetchOnReconnect: false}
  const observe = () => {
    const observer = new InfiniteQueryObserver(client, options)
    const unsubscribe = observer.subscribe(() => undefined)
    subscribers.push(unsubscribe)
    return {observer, unsubscribe}
  }
  const flush = async () => { for (let step = 0; step < 12; ++step) await Promise.resolve() }
  const records = (kind) => diagnostics.events.filter((event) => event.kind === kind)
  const evidence = []
  try {
    client.setQueryData(queryKey, {pages: [cached], pageParams: [undefined]})
    const first = observe()
    expect(calls).toHaveLength(1)
    expect(calls[0].signal.aborted).toBe(false)
    phase = "controlled-observer-teardown"
    diagnostics.action("controlled-observer-unsubscribe")
    first.unsubscribe()
    await flush()
    const start = records("history-fetch-start")[0], abort = records("history-signal-abort")[0]
    const failure = records("history-fetch-failed")[0]
    expect(calls[0].signal.aborted).toBe(true)
    expect(abort).toMatchObject({fetch_token: start.fetch_token, signal_aborted: true, phase, query_trigger: "unknown"})
    expect(failure).toMatchObject({fetch_token: start.fetch_token, failure_kind: "AbortError", signal_aborted: true})
    expect(failure.started_mono_ms).toBe(start.started_mono_ms)
    expect(failure.failed_mono_ms).toBeGreaterThan(start.started_mono_ms)
    expect(start.seq).toBeLessThan(abort.seq)
    expect(abort.seq).toBeLessThan(failure.seq)
    expect(client.getQueryState(queryKey)).toMatchObject({status: "success", error: null, fetchStatus: "idle", data: {pages: [cached]}})
    expect(records("framenavigated")).toEqual([])
    expect(records("pagehide")).toEqual([])
    evidence.push({case: "controlled Query observer teardown", signal_aborted: true, fetch_token: start.fetch_token,
      query_error: false, navigation_observed: false, strict_resource_gate_exemption: false})

    phase = "controlled-http-failure"
    const http = observe()
    calls[1].resolve(new Response(JSON.stringify({error: {code: "runtime_unavailable", message: "private text omitted"}}), {status: 503}))
    await flush()
    expect(http.observer.getCurrentResult()).toMatchObject({isError: true, error: {status: 503, code: "runtime_unavailable"}})
    expect(calls[1].signal.aborted).toBe(false)
    expect(records("history-signal-abort")).toHaveLength(1)
    expect(records("history-fetch-resolved")).toHaveLength(1)
    evidence.push({case: "controlled HTTP error", status: 503, signal_aborted: false, query_error: true})
    http.unsubscribe()

    phase = "controlled-unproven-abort"
    const unproven = observe()
    calls[2].reject(new DOMException("private network abort text omitted", "AbortError"))
    await flush()
    expect(unproven.observer.getCurrentResult()).toMatchObject({isError: true, error: {name: "AbortError"}})
    expect(calls[2].signal.aborted).toBe(false)
    const unprovenFailure = records("history-fetch-failed").at(-1)
    expect(unprovenFailure).toMatchObject({failure_kind: "AbortError", signal_aborted: false, query_trigger: "unknown"})
    expect(records("history-signal-abort").some((event) => event.fetch_token === unprovenFailure.fetch_token)).toBe(false)
    expect(calls).toHaveLength(3)
    for (const call of calls) expect(call).toMatchObject({method: "GET", route: historyPath})
    expect(JSON.stringify(diagnostics.events)).not.toMatch(/private|cookie|authorization|body|key=/)
    evidence.push({case: "controlled AbortError without signal cancellation", signal_aborted: false, query_error: true,
      classification: "unproven cancellation; no exemption"})
    console.info(JSON.stringify({seam: "real InfiniteQueryObserver + public getDshHistory + test-only init-script in Node VM",
      business_posts: 0, network_requests: 0, query_trigger: "unknown", cross_layer_network_fetch_join: "unknown", evidence}))
  } finally {
    for (const unsubscribe of subscribers) unsubscribe()
    client.clear()
  }
})
