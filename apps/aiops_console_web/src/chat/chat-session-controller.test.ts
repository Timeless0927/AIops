import { beforeEach, describe, expect, it, vi } from "vitest"

const reactState = vi.hoisted(() => ({index: 0, values: [] as unknown[]}))
const reactRefs = vi.hoisted(() => ({index: 0, values: [] as {current: unknown}[]}))
const mutationState = vi.hoisted(() => ({index: 0, errors: [] as unknown[]}))

vi.mock("react", async (importOriginal) => ({
  ...await importOriginal<typeof import("react")>(),
  useEffect: () => undefined,
  useRef: <T>(value: T) => {
    const index = reactRefs.index++
    return reactRefs.values[index] ?? (reactRefs.values[index] = {current: value})
  },
  useState: <T>(value: T) => {
    const index = reactState.index++
    if (!(index in reactState.values)) reactState.values[index] = value
    return [reactState.values[index] as T, (next: T) => { reactState.values[index] = next }] as const
  },
}))

vi.mock("@tanstack/react-query", () => ({
  useMutation: vi.fn(),
  useQuery: vi.fn(),
  useQueryClient: vi.fn(),
}))

vi.mock("@/chat/chat-client", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/chat/chat-client")>(),
  createChatSession: vi.fn(),
  deleteChatAttachment: vi.fn(),
  deleteChatSession: vi.fn(),
  getChatSession: vi.fn(),
  listChatAttachments: vi.fn(),
  listChatSessions: vi.fn(),
  reserveChatAttachment: vi.fn(),
  retryChatAttachment: vi.fn(),
  updateChatSession: vi.fn(),
  uploadChatAttachment: vi.fn(),
}))

vi.mock("@/incidents/incident-client", () => ({listIncidents: vi.fn()}))
vi.mock("@/resources/resource-client", () => ({listResourceWorkspace: vi.fn(), listResourceTypes: vi.fn()}))

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import {
  createChatSession,
  deleteChatAttachment,
  deleteChatSession,
  reserveChatAttachment,
  retryChatAttachment,
  uploadChatAttachment,
  type ChatAttachment,
  type ChatSession,
} from "@/chat/chat-client"
import { useChatSessionController } from "@/chat/chat-session-controller"

const session: ChatSession = {
  id: "chat-1", engine: "dsh", title: "新对话", created_at: 1, updated_at: 1, expires_at: null, message_count: 0,
  selected_scope: null, pinned: false, archived: false, title_manual: false,
}

const readyAttachment: ChatAttachment = {
  id: "attachment-1", session_id: "chat-1", filename: "incident.log", content_type: "text/plain", size: 3,
  sha256: "a".repeat(64), status: "ready", parse_state: "ready", extraction_sha256: "a".repeat(64),
  model_use_status: "not_used", rejection_code: null, message_id: null, input_id: null, created_at: 1, updated_at: 2,
}

function setup(attachments: ChatAttachment[], current: ChatSession = session, status: {isSuccess?: boolean; isFetchedAfterMount?: boolean; isFetching?: boolean; error?: unknown} = {}) {
  const queryClient = {
    getQueryData: vi.fn(),
    setQueryData: vi.fn(),
    invalidateQueries: vi.fn(),
    removeQueries: vi.fn(),
  }
  vi.mocked(useQueryClient).mockReturnValue(queryClient as never)
  vi.mocked(useQuery).mockImplementation((({queryKey}: {queryKey: readonly unknown[]}) => {
    const key = queryKey[0]
    const data = key === "chat-sessions" ? [current]
      : key === "chat-session" ? current
        : key === "chat-attachments" ? attachments
          : key === "resource-workspace" ? {request_id: "workspace-test", can_administer: false,
            clusters: [], services: [], resource_targets: [], resource_candidates: []}
            : []
    return {data, error: null, isLoading: false, isSuccess: true, isFetchedAfterMount: true, isFetching: false, ...(key === "chat-session" ? status : {})}
  }) as never)
  vi.mocked(useMutation).mockImplementation(((options: {
    mutationFn: (variables?: never) => unknown
    onMutate?: (variables: never) => void
    onError?: (error: unknown, variables: never) => void
    onSuccess?: (value: unknown, variables: never) => void
    onSettled?: () => void
  }) => {
    const index = mutationState.index++
    const run = async (variables?: never) => {
      mutationState.errors[index] = null
      options.onMutate?.(variables as never)
      try {
        const value = await options.mutationFn(variables)
        options.onSuccess?.(value, variables as never)
        return value
      } catch (error) {
        mutationState.errors[index] = error
        options.onError?.(error, variables as never)
        throw error
      } finally {
        options.onSettled?.()
      }
    }
    return {
      data: undefined,
      error: mutationState.errors[index] ?? null,
      isPending: false,
      mutate: (variables?: never) => { void run(variables) },
      mutateAsync: run,
      reset: vi.fn(),
    }
  }) as never)
  return queryClient
}

function renderController() {
  reactState.index = 0
  reactRefs.index = 0
  mutationState.index = 0
  return useChatSessionController({sessionId: "chat-1", query: "", filter: "all"})
}

describe("useChatSessionController", () => {
  beforeEach(() => {
    vi.clearAllMocks()
    reactState.index = 0
    reactState.values = []
    reactRefs.index = 0
    reactRefs.values = []
    mutationState.index = 0
    mutationState.errors = []
    vi.mocked(createChatSession).mockResolvedValue({...session, engine: "dsh"})
    vi.mocked(deleteChatSession).mockResolvedValue({request_id: "delete"} as never)
    vi.mocked(deleteChatAttachment).mockResolvedValue({request_id: "delete-attachment"} as never)
    vi.mocked(reserveChatAttachment).mockResolvedValue({...readyAttachment, status: "pending", parse_state: "pending"})
    vi.mocked(uploadChatAttachment).mockResolvedValue(readyAttachment)
    vi.mocked(retryChatAttachment).mockResolvedValue(readyAttachment)
  })



  it("retains metadata removal and explicit dsh creation for unavailable legacy sessions without reading their attachments", async () => {
    setup([readyAttachment], {...session, engine: "diagnosis"})
    const controller = renderController()
    expect(controller.state.session?.engine).toBe("diagnosis")
    expect(controller.state.attachments).toEqual([])
    expect(controller.attachmentAdapter).toBeUndefined()
    const queries = vi.mocked(useQuery).mock.calls.map(([options]) => options)
    expect(queries.find((query) => query.queryKey[0] === "chat-attachments")?.enabled).toBe(false)
    expect(queries.some((query) => ["incidents", "dsh"].includes(String(query.queryKey[0])))).toBe(false)
    await expect(controller.actions.removeAttachment("attachment-1")).rejects.toThrow("无权访问")
    expect(deleteChatAttachment).not.toHaveBeenCalled()
    await expect(controller.actions.create()).resolves.toMatchObject({engine: "dsh"})
    await expect(controller.actions.remove("chat-1")).resolves.toBe("chat-1")
  })

  it.each([
    {isFetchedAfterMount: false}, {isFetching: true}, {isSuccess: false, error: new Error("401")},
    {isSuccess: false, error: new Error("404")}, {isSuccess: false, error: new Error("revoked")},
  ])("requires a current successful GET before exposing cached native attachments: %j", (status) => {
    setup([readyAttachment], session, status)
    const controller = renderController()
    expect(controller.state.session).toBeNull()
    expect(controller.state.attachments).toEqual([])
    expect(controller.attachmentAdapter).toBeUndefined()
    const query = vi.mocked(useQuery).mock.calls.find(([options]) => options.queryKey[0] === "chat-attachments")?.[0]
    expect(query?.enabled).toBe(false)
    if (status.error) expect(controller.errors.query).toBe(status.error)
  })

  it("merges a pending create and retains its key after a lost receipt until an explicit click succeeds", async () => {
    setup([])
    let fail!: (error: Error) => void
    vi.mocked(createChatSession).mockImplementationOnce(() => new Promise((_resolve, reject) => { fail = reject }))
    const first = renderController().actions.create()
    const duplicate = renderController().actions.create("dsh")
    expect(duplicate).toBe(first)
    expect(createChatSession).toHaveBeenCalledTimes(1)
    const key = vi.mocked(createChatSession).mock.calls[0][1]
    expect(key).toEqual(expect.any(String))
    const failure = new Error("response lost")
    fail(failure)
    await expect(first).rejects.toBe(failure)
    const failed = renderController()
    expect(failed.errors.create).toBe(failure)
    expect(createChatSession).toHaveBeenCalledTimes(1)
    await failed.actions.create()
    expect(createChatSession).toHaveBeenLastCalledWith("dsh", key)
    await renderController().actions.create()
    expect(vi.mocked(createChatSession).mock.calls[2][1]).not.toBe(key)
  })

  it("opens Gateway attachments for dsh while blocking every legacy execution path", async () => {
    setup([readyAttachment], {...session, engine: "dsh"})
    const controller = renderController()
    await controller.actions.create("dsh")
    expect(createChatSession).toHaveBeenCalledWith("dsh", expect.any(String))
    expect(controller.state.attachments).toEqual([readyAttachment])
    expect(controller.attachmentAdapter).toBeDefined()
    await controller.actions.removeAttachment("a1")
    expect(deleteChatAttachment).toHaveBeenCalledWith("chat-1", "a1")
    const attachmentQuery = vi.mocked(useQuery).mock.calls.find(([options]) => options.queryKey[0] === "chat-attachments")?.[0]
    expect(attachmentQuery?.enabled).toBe(true)
  })

  it("keeps attachments bound to a native receipt out of the restored composer draft", () => {
    const sent = {...readyAttachment, input_id: "native-input", status: "failed" as const}
    setup([sent], {...session, engine: "dsh"})
    const controller = renderController()
    expect(controller.state.attachments).toEqual([sent])
    expect(controller.state.attachmentPending).toBe(false)
  })

  it("owns attachment readiness and the reserve/upload/retry/remove lifecycle", async () => {
    const pending = {...readyAttachment, status: "pending" as const, parse_state: "pending" as const}
    setup([readyAttachment, pending], {...session, engine: "dsh"})
    const blocked = renderController()
    expect(blocked.state.attachmentPending).toBe(true)
    setup([readyAttachment], {...session, engine: "dsh"})
    const controller = renderController()
    expect(controller.state.attachmentPending).toBe(false)

    const addition = controller.attachmentAdapter!.add({file: new File(["log"], "incident.log", {type: "text/plain"})})
    if (!(Symbol.asyncIterator in addition)) throw new Error("expected attachment lifecycle")
    for await (const _state of addition) { /* consume lifecycle */ }
    await controller.actions.retryAttachment("attachment-1")
    await controller.actions.removeAttachment("attachment-1")

    expect(reserveChatAttachment).toHaveBeenCalledWith("chat-1", expect.any(File))
    expect(uploadChatAttachment).toHaveBeenCalledWith("chat-1", "attachment-1", expect.any(File))
    expect(retryChatAttachment).toHaveBeenCalledWith("chat-1", "attachment-1")
    expect(deleteChatAttachment).toHaveBeenCalledWith("chat-1", "attachment-1")
  })

  it("clears an upload failure after retrying the attachment successfully", async () => {
    const uploadFailure = new Error("upload failed")
    setup([])
    vi.mocked(uploadChatAttachment).mockRejectedValueOnce(uploadFailure)
    let controller = renderController()
    const addition = controller.attachmentAdapter!.add({file: new File(["log"], "incident.log", {type: "text/plain"})})
    if (!(Symbol.asyncIterator in addition)) throw new Error("expected attachment lifecycle")

    await expect((async () => { for await (const _state of addition) { /* consume lifecycle */ } })()).rejects.toBe(uploadFailure)
    controller = renderController()
    expect(controller.errors.attachment).toBe(uploadFailure)

    await controller.actions.retryAttachment("attachment-1")
    controller = renderController()
    expect(controller.errors.attachment).toBeNull()
  })
})
