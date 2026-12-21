import {
  ExportedMessageRepository,
  type AttachmentAdapter,
  type PendingAttachment,
} from "@assistant-ui/react"
import type {
  ExternalStoreThreadData,
  ExternalStoreThreadListAdapter,
} from "@assistant-ui/react"

import { type ChatAttachment, type ChatSessionSummary } from "@/chat/chat-client"
import type { DshEvent } from "@/chat/dsh-client"

export const CHAT_ATTACHMENT_ACCEPT = ".png,.jpg,.jpeg,.webp,.pdf,.txt,.log,.md,.markdown,.json,.yaml,.yml,.csv"

export type ChatAttachmentAdapter = AttachmentAdapter & {
  retry: (attachmentId: string) => Promise<void>
}

export function chatAttachmentAdapter({
  reserve,
  upload,
  retry,
  remove,
  onChange,
  onError,
}: {
  reserve: (file: File) => Promise<ChatAttachment>
  upload: (attachmentId: string, file: File) => Promise<ChatAttachment>
  retry: (attachmentId: string) => Promise<ChatAttachment>
  remove: (attachmentId: string) => Promise<void>
  onChange: (attachment: ChatAttachment) => void
  onError?: (error: unknown | null) => void
}): ChatAttachmentAdapter {
  return {
    accept: CHAT_ATTACHMENT_ACCEPT,
    async *add({file}) {
      onError?.(null)
      let pending: PendingAttachment | undefined
      try {
        const reserved = await reserve(file)
        onChange(reserved)
        pending = {
          id: reserved.id,
          type: reserved.content_type.startsWith("image/") ? "image" : "document",
          name: reserved.filename,
          contentType: reserved.content_type,
          file,
          status: {type: "running", reason: "uploading", progress: 0},
        }
        yield pending
        const uploaded = await upload(reserved.id, file)
        onChange(uploaded)
        yield {
          ...pending,
          status: uploaded.status === "rejected" || uploaded.status === "failed"
            ? {type: "incomplete", reason: "error", message: uploaded.rejection_code ?? "附件处理失败"}
            : {type: "requires-action", reason: "composer-send"},
        }
      } catch (error) {
        onError?.(error)
        if (pending) yield {...pending, status: {type: "incomplete", reason: "error", message: error instanceof Error ? error.message : "附件上传失败"}}
        throw error
      }
    },
    async remove(attachment) {
      try {
        await remove(attachment.id)
      } catch (error) {
        onError?.(error)
        throw error
      }
    },
    async retry(attachmentId) {
      onError?.(null)
      try {
        onChange(await retry(attachmentId))
      } catch (error) {
        onError?.(error)
        throw error
      }
    },
    async send(attachment) {
      return {...attachment, status: {type: "complete"}, content: []}
    },
  }
}

export function dshMessageRepository(sessionId: string, events: readonly DshEvent[]) {
  const messages = [...new Map(events.map((event) => [event.seq, event])).values()]
    .filter((event) => event.type === "input" || event.type === "answer")
    .sort((a, b) => a.seq - b.seq)
  const id = (seq: number) => `${sessionId}:native:${seq}`
  return ExportedMessageRepository.fromBranchableArray(messages.map((event, index) => ({
    parentId: index ? id(messages[index - 1].seq) : null,
    message: {
      id: id(event.seq),
      role: event.type === "input" ? "user" as const : "assistant" as const,
      content: event.display.text ?? event.display.summary,
      createdAt: new Date(event.time),
      metadata: {custom: {native: {seq: event.seq, summary: event.display.summary}}},
      ...(event.type === "answer" ? {status: {type: "complete" as const, reason: "stop" as const}} : {}),
    },
  })), {headId: messages.length ? id(messages.at(-1)!.seq) : null})
}

export function textFromAssistantMessage(content: string | readonly {type: string; text?: string}[]) {
  return typeof content === "string"
    ? content
    : content.map((part) => part.type === "text" ? part.text ?? "" : "").join("")
}

type ChatThreadListAdapterOptions = {
  threadId?: string
  sessions: readonly ChatSessionSummary[]
  archived: boolean
  onCreate: () => Promise<void> | void
  onSelect: (sessionId: string) => Promise<void> | void
  onRename: (sessionId: string, title: string) => Promise<void> | void
  onPin: (sessionId: string, pinned: boolean) => Promise<void> | void
  onArchive: (sessionId: string, archived: boolean) => Promise<void> | void
  onDelete: (sessionId: string) => Promise<void> | void
}

export function chatThreadListAdapter({
  threadId,
  sessions,
  archived,
  onCreate,
  onSelect,
  onRename,
  onPin,
  onArchive,
  onDelete,
}: ChatThreadListAdapterOptions): ExternalStoreThreadListAdapter {
  const threads: ExternalStoreThreadData<"regular">[] = sessions.map((session) => ({
    id: session.id,
    status: "regular",
    title: session.title,
    custom: {pinned: session.pinned, archived: session.archived, messageCount: session.message_count},
  }))

  return {
    threadId,
    threads: archived ? [] : threads,
    archivedThreads: archived ? sessions.map((session) => ({...threads.find((item) => item.id === session.id)!, status: "archived" as const})) : [],
    onSwitchToNewThread: () => {
      const active = threadId ? sessions.find((session) => session.id === threadId) : undefined
      const reusable = active && !active.archived && active.message_count === 0
        ? active
        : sessions.find((session) => !session.archived && session.message_count === 0)
      if (reusable) return reusable.id === threadId ? undefined : onSelect(reusable.id)
      return onCreate()
    },
    onSwitchToThread: onSelect,
    onRename,
    onUpdateCustom: (sessionId, custom) => {
      if (typeof custom?.pinned === "boolean") return onPin(sessionId, custom.pinned)
    },
    onArchive: (sessionId) => onArchive(sessionId, true),
    onUnarchive: (sessionId) => onArchive(sessionId, false),
    onDelete,
  }
}
