export function imageEventRecorder(historyPath, readPhase, monotonicNow = () => performance.now()) {
  const events = []
  let sequence = 0, requestSequence = 0, navigationSequence = 0
  const emit = (kind, fields) => {
    const value = {seq: ++sequence, mono_ms: monotonicNow(), phase: readPhase(), kind, ...fields}
    events.push(value)
    return value
  }
  return {
    events,
    start(method, route) {
      const value = emit("request-start", {request_token: `network-${++requestSequence}`, method, route})
      return {request_token: value.request_token, started_mono_ms: value.mono_ms, started_seq: value.seq}
    },
    failed(entry, failure) {
      const value = emit("requestfailed", {request_token: entry.request_token, route: entry.route, failure})
      return {failure, failed_at: new Date().toISOString(), failed_mono_ms: value.mono_ms,
        failed_phase: value.phase, failed_seq: value.seq, elapsed_ms: value.mono_ms - entry.started_mono_ms}
    },
    action(action) { emit("runner-action", {action}) },
    navigated(route) { emit("framenavigated", {navigation_seq: ++navigationSequence, route}) },
    browser(raw) {
      const kinds = ["history-fetch-start", "history-signal-abort", "history-fetch-resolved", "history-fetch-failed", "pagehide"]
      if (!raw || !kinds.includes(raw.kind) || typeof raw.document_token !== "string" || !/^[a-zA-Z0-9_-]{1,96}$/.test(raw.document_token)
          || !Number.isInteger(raw.source_seq) || !Number.isFinite(raw.browser_mono_ms) || !Number.isFinite(raw.browser_time_origin_ms)
          || (raw.kind !== "pagehide" && (typeof raw.fetch_token !== "string" || !/^[a-zA-Z0-9_-]{1,128}$/.test(raw.fetch_token) || raw.route !== historyPath))) return
      const fields = {document_token: raw.document_token, source_seq: raw.source_seq,
        browser_mono_ms: raw.browser_mono_ms, browser_time_origin_ms: raw.browser_time_origin_ms,
        request_token: raw.kind === "pagehide" ? null : raw.fetch_token,
        fetch_token: raw.kind === "pagehide" ? null : raw.fetch_token, route: raw.kind === "pagehide" ? null : historyPath,
        query_trigger: "unknown", network_request_token: null}
      for (const key of ["started_mono_ms", "failed_mono_ms"]) if (Number.isFinite(raw[key])) fields[key] = raw[key]
      for (const key of ["signal_present", "signal_aborted", "persisted"]) if (typeof raw[key] === "boolean") fields[key] = raw[key]
      if (["pending", "headers", "rejected"].includes(raw.fetch_state)) fields.fetch_state = raw.fetch_state
      if (["AbortError", "TypeError", "other"].includes(raw.failure_kind)) fields.failure_kind = raw.failure_kind
      emit(raw.kind, fields)
    },
  }
}

// Serialized by Playwright addInitScript. Original fetch arguments, signal and returned promise are preserved.
export function imageHistoryInit({historyPath, bindingName}) {
  const documentToken = `document-${String(performance.timeOrigin).replaceAll(".", "_")}`
  let sequence = 0, fetchSequence = 0
  const emit = (kind, fields = {}) => {
    const value = {kind, document_token: documentToken, source_seq: ++sequence,
      browser_mono_ms: performance.now(), browser_time_origin_ms: performance.timeOrigin, ...fields}
    try { globalThis[bindingName](value).catch(() => undefined) } catch { /* Page teardown may drop the binding. */ }
  }
  globalThis.addEventListener("pagehide", (event) => emit("pagehide", {persisted: event.persisted}))
  const originalFetch = globalThis.fetch
  globalThis.fetch = function (input, init) {
    let signal, matches = false
    try {
      const isRequest = input instanceof Request, url = new URL(isRequest ? input.url : String(input), location.href)
      const method = init?.method ?? (isRequest ? input.method : "GET")
      matches = url.origin === location.origin && url.pathname === historyPath && method.toUpperCase() === "GET"
      if (matches) signal = init && "signal" in init ? init.signal : isRequest ? input.signal : null
    } catch { /* Native fetch retains responsibility for invalid arguments. */ }
    if (!matches) return Reflect.apply(originalFetch, this, arguments)
    const fetchToken = `${documentToken}-fetch-${++fetchSequence}`
    const started = performance.now()
    let state = "pending"
    const fields = () => ({fetch_token: fetchToken, route: historyPath, signal_present: Boolean(signal),
      signal_aborted: Boolean(signal?.aborted), fetch_state: state, started_mono_ms: started})
    emit("history-fetch-start", fields())
    try { signal?.addEventListener("abort", () => emit("history-signal-abort", fields()), {once: true}) } catch { /* Preserve native argument validation. */ }
    const failed = (error) => {
      state = "rejected"
      emit("history-fetch-failed", {...fields(), failed_mono_ms: performance.now(), failure_kind: ["AbortError", "TypeError"].includes(error?.name) ? error.name : "other"})
    }
    let result
    try { result = Reflect.apply(originalFetch, this, arguments) } catch (error) { failed(error); throw error }
    result.then(() => { state = "headers"; emit("history-fetch-resolved", fields()) }, failed)
    return result
  }
}
