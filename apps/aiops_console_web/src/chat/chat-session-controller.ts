import { useEffect, useRef, useState } from "react"
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"

import {
  createChatSession,
  deleteChatAttachment,
  deleteChatSession,
  getChatSession,
  listChatAttachments,
  listChatSessions,
  reserveChatAttachment,
  retryChatAttachment,
  updateChatSession,
  uploadChatAttachment,
  type ChatAttachment,
  type ChatSession,
  type ChatSessionFilter,
  type ChatSessionSummary,
} from "@/chat/chat-client"
import { ApiError, newClientId } from "@/api/transport"
import { chatAttachmentAdapter, type ChatAttachmentAdapter } from "@/chat/chat-runtime"
import { listResourceTypes, listResourceWorkspace, type ResourceTypes, type ResourceWorkspace } from "@/resources/resource-client"

type ChatSessionControllerOptions = {
  sessionId?: string
  query: string
  filter: ChatSessionFilter
}

export type ChatSessionController = {
  state: {
    sessions: ChatSessionSummary[]
    session: ChatSession | null
    attachments: ChatAttachment[]
    attachmentPending: boolean
    resources: ResourceWorkspace["resource_targets"]
    resourceTypes: ResourceTypes
    loading: boolean
    busy: boolean
    actionBusy: boolean
    attachmentBusy: boolean
    creating: boolean
  }
  errors: {action: unknown; attachment: unknown; query: unknown; create: unknown}
  attachmentAdapter?: ChatAttachmentAdapter
  actions: {
    create: (engine?: "dsh") => Promise<ChatSession>
    update: (sessionId: string, changes: {title?: string; pinned?: boolean; archived?: boolean}) => void
    remove: (sessionId: string) => Promise<string>
    removeAttachment: (attachmentId: string) => Promise<void>
    retryAttachment: (attachmentId: string) => Promise<void>
  }
}

export function useChatSessionController({sessionId, query, filter}: ChatSessionControllerOptions): ChatSessionController {
  const queryClient = useQueryClient()
  const createKey = useRef<string | null>(null)
  const createInFlight = useRef<Promise<ChatSession> | null>(null)
  const [attachmentFailure, setAttachmentFailure] = useState<unknown | null>(null)
  const sessions = useQuery({queryKey: ["chat-sessions", query, filter], queryFn: () => listChatSessions(query, filter)})
  const session = useQuery({
    queryKey: ["chat-session", sessionId],
    queryFn: () => getChatSession(sessionId ?? ""),
    enabled: Boolean(sessionId),
  })
  // Cached data is not authorization for a newly selected or revalidating session.
  const currentSession = session.isSuccess && session.isFetchedAfterMount && !session.isFetching && session.data?.id === sessionId
    ? session.data : null
  const attachmentAccess = currentSession?.engine === "dsh"
  const attachmentSessionId = () => {
    if (!attachmentAccess) throw new ApiError(404, "not_found", "会话不存在或无权访问。")
    return sessionId ?? ""
  }
  const attachments = useQuery({
    queryKey: ["chat-attachments", sessionId],
    queryFn: () => listChatAttachments(sessionId ?? ""),
    enabled: attachmentAccess,
    retry: false,
  })
  const resources = useQuery({queryKey: ["resource-workspace"], queryFn: listResourceWorkspace})
  const resourceTypes = useQuery({queryKey: ["resource-types"], queryFn: listResourceTypes, retry: false})
  const updateAttachment = (value: ChatAttachment) => queryClient.setQueryData<ChatAttachment[]>(
    ["chat-attachments", sessionId],
    (current = []) => [...current.filter((item) => item.id !== value.id), value],
  )

  const refresh = (value: ChatSession) => {
    queryClient.setQueryData(["chat-session", value.id], value)
    queryClient.invalidateQueries({queryKey: ["chat-sessions"]})
  }
  const create = useMutation({
    mutationFn: ({engine, idempotencyKey}: {engine: "dsh"; idempotencyKey: string}) => createChatSession(engine, idempotencyKey),
    retry: false,
    onSuccess: refresh,
  })
  const removeAttachment = useMutation({
    mutationFn: (attachmentId: string) => deleteChatAttachment(attachmentSessionId(), attachmentId),
    retry: false,
    onMutate: () => setAttachmentFailure(null),
    onError: setAttachmentFailure,
    onSuccess: (_value, attachmentId) => queryClient.setQueryData<ChatAttachment[]>(
      ["chat-attachments", sessionId],
      (current = []) => current.filter((item) => item.id !== attachmentId),
    ),
    onSettled: () => queryClient.invalidateQueries({queryKey: ["chat-attachments", sessionId]}),
  })
  const reserveAttachment = useMutation({mutationFn: (file: File) => reserveChatAttachment(attachmentSessionId(), file), retry: false})
  const uploadAttachment = useMutation({mutationFn: ({attachmentId, file}: {attachmentId: string; file: File}) => uploadChatAttachment(attachmentSessionId(), attachmentId, file), retry: false})
  const retryAttachment = useMutation({
    mutationFn: (attachmentId: string) => retryChatAttachment(attachmentSessionId(), attachmentId),
    retry: false,
    onMutate: () => setAttachmentFailure(null),
    onError: setAttachmentFailure,
    onSuccess: (value) => {
      updateAttachment(value)
      setAttachmentFailure(null)
    },
    onSettled: () => queryClient.invalidateQueries({queryKey: ["chat-attachments", sessionId]}),
  })
  const update = useMutation({
    mutationFn: ({sessionId: id, changes}: {sessionId: string; changes: {title?: string; pinned?: boolean; archived?: boolean}}) =>
      updateChatSession(id, {idempotency_key: newClientId(), ...changes}),
    onSuccess: refresh,
    onSettled: () => queryClient.invalidateQueries({queryKey: ["chat-sessions"]}),
  })
  const remove = useMutation({
    mutationFn: (id: string) => deleteChatSession(id),
    onSuccess: (_value, id) => {
      queryClient.removeQueries({queryKey: ["chat-session", id]})
      queryClient.removeQueries({queryKey: ["dsh", id]})
      queryClient.invalidateQueries({queryKey: ["chat-sessions"]})
    },
  })
  useEffect(() => setAttachmentFailure(null), [sessionId])

  const attachmentItems = attachmentAccess && !attachments.error ? (attachments.data ?? []).filter((item) => item.session_id === sessionId) : []
  const composerAttachments = attachmentItems.filter((attachment) => !attachment.message_id && !attachment.input_id)
  const attachmentPending = Boolean(attachments.error) || composerAttachments.some((attachment) => attachment.status !== "ready")
  const attachmentAdapter = attachmentAccess && !attachments.error ? chatAttachmentAdapter({
    reserve: (file) => reserveAttachment.mutateAsync(file),
    upload: (attachmentId, file) => uploadAttachment.mutateAsync({attachmentId, file}),
    retry: (attachmentId) => retryAttachment.mutateAsync(attachmentId),
    remove: async (attachmentId) => { await removeAttachment.mutateAsync(attachmentId) },
    onChange: updateAttachment,
    onError: setAttachmentFailure,
  }) : undefined

  const actionError = update.error ?? remove.error
  const busy = create.isPending || update.isPending || remove.isPending || removeAttachment.isPending || retryAttachment.isPending

  const createSession = (engine: "dsh" = "dsh") => {
    if (createInFlight.current) return createInFlight.current
    const idempotencyKey = createKey.current ?? (createKey.current = newClientId())
    const request = create.mutateAsync({engine, idempotencyKey})
      .then((value) => {
        createKey.current = null
        return value
      })
      .finally(() => { createInFlight.current = null })
    createInFlight.current = request
    return request
  }

  return {
    state: {
      sessions: sessions.data ?? [],
      session: currentSession,
      attachments: attachmentItems,
      attachmentPending,
      resources: resources.isError ? [] : resources.data?.resource_targets ?? [],
      resourceTypes: resourceTypes.isError ? [] : resourceTypes.data ?? [],
      loading: sessions.isLoading || Boolean(sessionId && !session.error && !currentSession),
      busy,
      actionBusy: update.isPending || remove.isPending,
      attachmentBusy: removeAttachment.isPending || retryAttachment.isPending,
      creating: create.isPending,
    },
    errors: {
      action: actionError,
      attachment: attachmentAccess ? attachmentFailure : null,
      query: session.error ?? sessions.error ?? (attachmentAccess ? attachments.error : null),
      create: create.error,
    },
    attachmentAdapter,
    actions: {
      create: (engine) => createSession(engine),
      update: (id: string, changes: {title?: string; pinned?: boolean; archived?: boolean}) => update.mutate({sessionId: id, changes}),
      remove: async (id: string) => { await remove.mutateAsync(id); return id },
      removeAttachment: async (attachmentId: string) => { await removeAttachment.mutateAsync(attachmentId) },
      retryAttachment: async (attachmentId: string) => { await retryAttachment.mutateAsync(attachmentId) },
    },
  }
}
