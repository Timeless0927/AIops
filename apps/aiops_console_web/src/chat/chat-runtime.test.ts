import { describe, expect, it } from "vitest"

import { chatAttachmentAdapter, chatThreadListAdapter, dshMessageRepository, textFromAssistantMessage } from "@/chat/chat-runtime"

describe("Chat runtime adapters", () => {
  it("projects native input and answer history into the existing thread without inventing attachment bindings", () => {
    const event = (seq: number, type: "input" | "answer" | "tool_call", text: string) => ({seq, type, time: "2026-10-27T00:00:00Z", display: {summary: "摘要", text}})
    const question = event(2, "input", "解释日志")
    const repository = dshMessageRepository("native-chat", [event(4, "answer", "<script>非可信回答</script>"), question, event(3, "tool_call", "工具"), question])
    expect(repository.messages).toHaveLength(2)
    expect(repository.messages[0]).toMatchObject({parentId: null, message: {role: "user", content: [{type: "text", text: "解释日志"}]}})
    expect(repository.messages[1]).toMatchObject({parentId: repository.messages[0].message.id, message: {role: "assistant", content: [{type: "text", text: "<script>非可信回答</script>"}]}})
    expect(repository.messages[0].message.attachments ?? []).toEqual([])
    expect(dshMessageRepository("native-chat", []).messages).toEqual([])
  })





  it("keeps Gateway attachment ids through upload, send, and remove", async () => {
    const changed: string[] = []
    const removed: string[] = []
    const attachment = {id: "attachment-1", session_id: "chat-1", filename: "incident.log", content_type: "text/plain", size: 12, sha256: "abc", status: "pending" as const, parse_state: "pending" as const, extraction_sha256: "", model_use_status: "not_used" as const, rejection_code: null, message_id: null, input_id: null, created_at: 1, updated_at: 1}
    const adapter = chatAttachmentAdapter({
      reserve: async () => attachment,
      upload: async () => ({...attachment, status: "ready", parse_state: "ready"}),
      retry: async () => ({...attachment, status: "ready", parse_state: "ready"}),
      remove: async (id) => { removed.push(id) },
      onChange: (value) => { changed.push(value.status) },
    })
    const states = []
    const addition = adapter.add({file: new File(["log"], "incident.log", {type: "text/plain"})})
    if (!(Symbol.asyncIterator in addition)) throw new Error("expected attachment lifecycle")
    for await (const state of addition) states.push(state)

    expect(states).toMatchObject([
      {id: "attachment-1", status: {type: "running", reason: "uploading", progress: 0}},
      {id: "attachment-1", status: {type: "requires-action", reason: "composer-send"}},
    ])
    expect(changed).toEqual(["pending", "ready"])
    await expect(adapter.send(states[1]!)).resolves.toMatchObject({id: "attachment-1", status: {type: "complete"}, content: []})
    await adapter.retry("attachment-1")
    expect(changed).toEqual(["pending", "ready", "ready"])
    await adapter.remove(states[1]!)
    expect(removed).toEqual(["attachment-1"])
  })

  it("keeps a rejected Gateway attachment in an incomplete composer state", async () => {
    const attachment = {id: "attachment-rejected", session_id: "chat-1", filename: "secret.txt", content_type: "text/plain", size: 12, sha256: "", status: "pending" as const, parse_state: "pending" as const, extraction_sha256: "", model_use_status: "not_used" as const, rejection_code: null, message_id: null, input_id: null, created_at: 1, updated_at: 1}
    const adapter = chatAttachmentAdapter({reserve: async () => attachment, upload: async () => ({...attachment, status: "rejected", parse_state: "rejected", rejection_code: "sensitive_content"}), retry: async () => attachment, remove: async () => undefined, onChange: () => undefined})
    const addition = adapter.add({file: new File(["secret"], "secret.txt", {type: "text/plain"})})
    if (!(Symbol.asyncIterator in addition)) throw new Error("expected attachment lifecycle")
    const states = []
    for await (const state of addition) states.push(state)
    expect(states.at(-1)).toMatchObject({id: "attachment-rejected", status: {type: "incomplete", reason: "error", message: "sensitive_content"}})
  })

  it("extracts only text parts for Gateway message mutations", () => {
    expect(textFromAssistantMessage([{type: "text", text: "检查"}, {type: "image"}, {type: "text", text: "日志"}])).toBe("检查日志")
  })

  it("routes thread list operations through the Gateway callbacks", async () => {
    const calls: string[] = []
    const adapter = chatThreadListAdapter({
      threadId: "chat-1",
      sessions: [{id: "chat-1", engine: "diagnosis", title: "排查 checkout", created_at: 1, updated_at: 2, expires_at: null, message_count: 2, selected_scope: null, pinned: false, archived: false, title_manual: false}],
      archived: false,
      onCreate: () => { calls.push("create") },
      onSelect: (id) => { calls.push(`select:${id}`) },
      onRename: (id, title) => { calls.push(`rename:${id}:${title}`) },
      onPin: (id, pinned) => { calls.push(`pin:${id}:${pinned}`) },
      onArchive: (id, archived) => { calls.push(`archive:${id}:${archived}`) },
      onDelete: (id) => { calls.push(`delete:${id}`) },
    })

    expect(adapter.threads).toMatchObject([{id: "chat-1", status: "regular", custom: {pinned: false}}])
    await adapter.onSwitchToNewThread?.()
    await adapter.onSwitchToThread?.("chat-1")
    await adapter.onRename?.("chat-1", "新的标题")
    await adapter.onUpdateCustom?.("chat-1", {pinned: true})
    await adapter.onArchive?.("chat-1")
    await adapter.onUnarchive?.("chat-1")
    await adapter.onDelete?.("chat-1")

    expect(calls).toEqual([
      "create", "select:chat-1", "rename:chat-1:新的标题", "pin:chat-1:true",
      "archive:chat-1:true", "archive:chat-1:false", "delete:chat-1",
    ])
    const archived = chatThreadListAdapter({
      threadId: "chat-1",
      sessions: [{id: "chat-1", engine: "diagnosis", title: "排查 checkout", created_at: 1, updated_at: 2, expires_at: null, message_count: 2, selected_scope: null, pinned: false, archived: true, title_manual: false}],
      archived: true,
      onCreate: () => undefined,
      onSelect: () => undefined,
      onRename: () => undefined,
      onPin: () => undefined,
      onArchive: () => undefined,
      onDelete: () => undefined,
    })
    expect(archived.threads).toEqual([])
    expect(archived.archivedThreads).toMatchObject([{id: "chat-1", status: "archived"}])
  })

  it("reuses an empty thread before creating another one", async () => {
    const calls: string[] = []
    const adapter = chatThreadListAdapter({
      threadId: "empty-chat",
      sessions: [
        {id: "empty-chat", engine: "diagnosis", title: "新对话", created_at: 1, updated_at: 1, expires_at: null, message_count: 0, selected_scope: null, pinned: false, archived: false, title_manual: false},
      ],
      archived: false,
      onCreate: () => { calls.push("create") },
      onSelect: (id) => { calls.push(`select:${id}`) },
      onRename: () => undefined,
      onPin: () => undefined,
      onArchive: () => undefined,
      onDelete: () => undefined,
    })

    await adapter.onSwitchToNewThread?.()
    await adapter.onSwitchToNewThread?.()

    expect(calls).toEqual([])
  })


})
