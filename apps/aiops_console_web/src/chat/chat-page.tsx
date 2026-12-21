import { useEffect, useMemo, useState } from "react"
import { useNavigate, useParams, useSearchParams } from "react-router"
import { ArrowDown, ArrowUp, Menu, Paperclip, PanelLeftOpen } from "lucide-react"
import {
  AssistantRuntimeProvider,
  ComposerPrimitive,
  ThreadPrimitive,
  type ThreadMessage,
  useExternalStoreRuntime,
} from "@assistant-ui/react"

import { ApiError, newClientId } from "@/api/transport"
import { DshHandoffBar } from "@/chat/chat-handoff"
import { useDshHandoff, type DshHandoffController } from "@/chat/dsh-handoff"
import { chatThreadListAdapter, dshMessageRepository, textFromAssistantMessage } from "@/chat/chat-runtime"
import { ChatComposerAttachments, ChatSentAttachments } from "@/chat/chat-attachments"
import { useChatSessionController, type ChatSessionController } from "@/chat/chat-session-controller"
import { ChatThreadList } from "@/chat/chat-thread-list"
import { DshAnalysisPanel, DshAnalysisView } from "@/chat/dsh-analysis"
import { DshConversationMessage, DshConversationStatus } from "@/chat/dsh-conversation"
import { useDshAnalysisController, type DshController } from "@/chat/dsh-controller"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Sheet, SheetContent, SheetDescription, SheetHeader, SheetTitle, SheetTrigger } from "@/components/ui/sheet"
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip"

type ChatViewProps = {
  controller: ChatSessionController
  dsh?: DshController
  nativeHandoff?: DshHandoffController
  deploymentMode?: boolean
  navigation: {
    create: (engine?: "dsh") => void
    select: (sessionId: string) => void
    remove: (sessionId: string) => void
    openInvestigation: (incidentId: string) => void
  }
  selectedTargetId: string
  query: string
  filter: "all" | "normal" | "pinned" | "archived"
  onQueryChange: (query: string) => void
  onFilterChange: (filter: "all" | "normal" | "pinned" | "archived") => void
  onScopeChange: (targetId: string) => void
}

const chatErrorLabels: Record<string, string> = {
  forbidden: "无权执行此 AI 对话操作。",
  handoff_target_not_found: "目标 Incident 不存在或无权访问。",
  resource_not_bound: "所选资源未绑定到有效 Service。",
  investigation_terminal: "目标 Investigation 已结束，不能接收 Human Input。",
  attachment_not_ready: "所选消息包含尚未通过安全检查的附件。",
}

export function chatErrorMessage(failure: unknown): string | null {
  if (failure instanceof ApiError) {
    return chatErrorLabels[failure.code] ?? (failure.status === 404 ? "AI 对话会话不存在或无权访问。" : failure.message)
  }
  return failure ? "AI 对话暂时不可用。" : null
}

export function ChatView({
  controller,
  dsh,
  nativeHandoff,
  deploymentMode = false,
  navigation,
  selectedTargetId,
  query,
  filter,
  onQueryChange,
  onFilterChange,
  onScopeChange,
}: ChatViewProps) {
  const {state, actions} = controller
  const {sessions, resources, resourceTypes, busy, loading, actionBusy, attachments, attachmentBusy, attachmentPending, creating} = state
  const session = !loading && !controller.errors.query ? state.session : null
  const isDsh = session?.engine === "dsh"
  const isDeployment = isDsh && (Boolean(dsh?.analysis?.resource_target) || (deploymentMode && !dsh?.analysis?.cursor))
  const nativeReady = isDsh && dsh?.analysis?.chat_session_id === session.id
  const visibleAttachments = nativeReady ? attachments : []
  const error = chatErrorMessage(controller.errors.action ?? controller.errors.attachment ?? controller.errors.query)
  const [threadsOpen, setThreadsOpen] = useState(true)
  const responseRunning = nativeReady && dsh?.analysis?.execution === "running"
  const locked = busy || !nativeReady || !dsh?.canMessage
  const composerAttachments = visibleAttachments.filter((attachment) => !attachment.message_id && !attachment.input_id)
  const repository = useMemo(() => dshMessageRepository(session?.id ?? "", nativeReady ? dsh?.history.events ?? [] : []), [session?.id, nativeReady, dsh?.history.events])
  const threadSessions = useMemo(() => session ? [session, ...sessions.filter((item) => item.id !== session.id)] : sessions, [session, sessions])
  const threadListAdapter = useMemo(() => chatThreadListAdapter({
    threadId: session?.id,
    sessions: threadSessions,
    archived: filter === "archived",
    onCreate: navigation.create,
    onSelect: navigation.select,
    onRename: (id, title) => actions.update(id, {title}),
    onPin: (id, pinned) => actions.update(id, {pinned}),
    onArchive: (id, archived) => actions.update(id, {archived}),
    onDelete: navigation.remove,
  }), [actions, filter, navigation, session?.id, threadSessions])
  const createOrSelect = () => navigation.create()
  const runtime = useExternalStoreRuntime<ThreadMessage>({
    messageRepository: repository,
    isRunning: responseRunning,
    isDisabled: locked,
    isSendDisabled: !isDsh || attachmentPending,
    onNew: async (message) => {
      const content = textFromAssistantMessage(message.content)
      if (!isDsh || !content.trim() || attachmentPending || locked) return
      if (dsh?.analysis && content.length <= 4000) {
        await dsh.actions.submit({action: "message", idempotency_key: newClientId(), content: content.trim(), expected_cursor: dsh.analysis.cursor, attachment_ids: composerAttachments.filter((item) => item.status === "ready").map((item) => item.id)}).catch(() => undefined)
      }
    },
    onRefetchThread: async () => undefined,
    adapters: {attachments: nativeReady ? controller.attachmentAdapter : undefined, threadList: threadListAdapter},
    setMessages: () => undefined,
  })

  const threadList = (showCollapse = false) => <ChatThreadList
    sessions={sessions}
    activeId={session?.id}
    busy={busy}
    actionBusy={actionBusy}
    query={query}
    filter={filter}
    onCreate={createOrSelect}
    onCreateDsh={() => navigation.create("dsh")}
    onSelect={navigation.select}
    onQueryChange={onQueryChange}
    onFilterChange={onFilterChange}
    onRename={(id, title) => actions.update(id, {title})}
    onPin={(id, pinned) => actions.update(id, {pinned})}
    onArchive={(id, archived) => actions.update(id, {archived})}
    onDelete={navigation.remove}
    showCollapse={showCollapse}
    onCollapse={() => setThreadsOpen(false)}
  />
  return (
    <AssistantRuntimeProvider runtime={runtime}>
    <main className={`mx-auto grid h-[calc(100dvh-3.25rem)] min-h-0 w-full max-w-[1800px] min-w-0 bg-muted/30 p-2 font-['Geist_Variable','Noto_Sans_SC_Variable',sans-serif] md:pl-0 ${threadsOpen ? "md:grid-cols-[17rem_1fr]" : "md:grid-cols-[3.5rem_1fr]"}`}>
      {threadsOpen ? <aside className="hidden min-h-0 min-w-0 md:block">{threadList(true)}</aside> : <aside className="hidden md:flex md:justify-center md:p-3">
        <Tooltip><TooltipTrigger render={<Button type="button" size="icon" variant="ghost" className="rounded-full" aria-label="展开会话栏" onClick={() => setThreadsOpen(true)} />}><PanelLeftOpen /></TooltipTrigger><TooltipContent side="right">展开会话栏</TooltipContent></Tooltip>
      </aside>}

      <section className="flex min-h-0 min-w-0 flex-col overflow-hidden rounded-xl bg-background shadow-[0_1px_2px_rgba(0,0,0,0.04)]" aria-label="AI 对话消息">
        {session ? (
          <>
            <header className="flex h-12 shrink-0 items-center justify-between gap-3 px-4">
              <div className="flex min-w-0 items-center gap-2">
                <Sheet><SheetTrigger render={<Button type="button" size="icon-sm" variant="ghost" className="rounded-full md:hidden" aria-label="打开会话栏" />}><Menu /></SheetTrigger><SheetContent side="left" className="w-[min(22rem,90vw)] gap-0 p-0"><SheetHeader className="sr-only"><SheetTitle>AI 对话会话</SheetTitle><SheetDescription>搜索、筛选和切换 AI 对话会话。</SheetDescription></SheetHeader>{threadList()}</SheetContent></Sheet>
                <h2 className="truncate text-sm font-medium">{session.title}</h2>
                <Badge variant="outline" className="shrink-0">{isDsh ? "dsh" : "旧会话不可用"}</Badge>
              </div>
              <p className="shrink-0 text-xs text-muted-foreground" role="status" aria-live="polite">
                {isDsh ? "只读刷新" : "旧能力已退出"}
              </p>
            </header>
            {!isDsh ? <section className="space-y-3 border-t p-6 text-sm" aria-label="旧会话不可用">
              <p>旧会话不可用。可管理会话信息，或显式新建对话。</p>
              <p className="text-muted-foreground">历史消息和附件不会带入新对话。</p>
              <Button type="button" onClick={() => navigation.create()} disabled={creating}>{creating ? "正在创建新对话…" : "在新对话中提问"}</Button>
              {controller.errors.create ? <p role="alert" className="text-destructive">新对话创建未确认。再次点击“在新对话中提问”只恢复本次创建，不会自动发送问题。</p> : null}
            </section> : isDeployment ? dsh ? <DshAnalysisView controller={dsh} resources={resources} resourceTypes={resourceTypes} handoff={nativeHandoff} onOpenInvestigation={navigation.openInvestigation} /> : <DshAnalysisPanel key={session.id} sessionId={session.id} resources={resources} resourceTypes={resourceTypes} /> : <ThreadPrimitive.Root className="@container flex min-h-0 flex-1 flex-col" style={{["--thread-max-width" as string]: "44rem", ["--composer-radius" as string]: "1.5rem"}}>
            {isDsh && dsh ? <DshConversationStatus controller={dsh} /> : null}
            <ThreadPrimitive.Viewport turnAnchor="top" className="relative flex flex-1 flex-col overflow-x-hidden overflow-y-auto scroll-smooth px-4 pt-4" aria-live="polite">
              <div className="mb-14 flex flex-col gap-y-6 empty:hidden">
              <ThreadPrimitive.Messages>{({message}) => <DshConversationMessage message={message} handoff={nativeReady ? nativeHandoff : undefined} />}</ThreadPrimitive.Messages>
              <ChatSentAttachments attachments={visibleAttachments} busy={attachmentBusy} onRetry={(attachmentId) => { void actions.retryAttachment(attachmentId).catch(() => undefined) }} />
              </div>

              <ThreadPrimitive.ViewportFooter className="relative sticky bottom-0 mt-auto mx-auto flex w-full max-w-[44rem] flex-col gap-3 rounded-t-[1.5rem] bg-background/95 pb-4 backdrop-blur-sm md:pb-6">
                {nativeReady && nativeHandoff ? <DshHandoffBar controller={nativeHandoff} resources={resources} resourceTypes={resourceTypes} onOpenInvestigation={navigation.openInvestigation} /> : null}
                <ThreadPrimitive.ScrollToBottom asChild>
                  <Button type="button" size="icon" variant="outline" className="absolute -top-12 self-center rounded-full bg-background shadow-sm disabled:invisible" aria-label="滚动到底部"><ArrowDown /></Button>
                </ThreadPrimitive.ScrollToBottom>

                {nativeReady ? <ComposerPrimitive.Root className="relative flex w-full flex-col">
                  <ComposerPrimitive.AttachmentDropzone disabled={locked || attachmentBusy || composerAttachments.length >= 5} className="flex w-full flex-col gap-2 rounded-[1.5rem] border border-border/60 bg-muted/40 p-2 shadow-[0_4px_16px_-8px_rgba(0,0,0,0.08),0_1px_2px_rgba(0,0,0,0.04)] outline-none transition-[border-color,box-shadow] focus-within:border-border focus-within:shadow-[0_6px_24px_-8px_rgba(0,0,0,0.12),0_1px_2px_rgba(0,0,0,0.05)] data-[dragging=true]:border-dashed data-[dragging=true]:border-ring data-[dragging=true]:bg-accent/60">
                    <ChatComposerAttachments
                      attachments={visibleAttachments}
                      busy={attachmentBusy}
                      onRemove={(attachmentId) => { void actions.removeAttachment(attachmentId).catch(() => undefined) }}
                      onRetry={(attachmentId) => { void actions.retryAttachment(attachmentId).catch(() => undefined) }}
                    />
                    <ComposerPrimitive.Input aria-label="输入消息" placeholder="询问 AIOps 或 Kubernetes 知识" maxLength={4000} className="max-h-32 min-h-10 w-full resize-none bg-transparent px-2.5 py-1 text-base outline-none placeholder:text-muted-foreground/80" />
                    <div className="flex min-w-0 items-center justify-between gap-2">
                      <div className="flex min-w-0 items-center gap-1">
                        <Tooltip><TooltipTrigger render={composerAttachments.length >= 5
                          ? <Button type="button" size="icon-sm" variant="ghost" className="rounded-full" aria-label="选择附件" disabled />
                          : <ComposerPrimitive.AddAttachment multiple render={<Button type="button" size="icon-sm" variant="ghost" className="rounded-full" aria-label="选择附件" />} />
                        }><Paperclip /></TooltipTrigger><TooltipContent side="bottom">选择附件，最多 5 个</TooltipContent></Tooltip>
                        <span className="text-xs text-muted-foreground">仅知识问答与所选附件</span>
                      </div>
                      <Tooltip><TooltipTrigger render={<ComposerPrimitive.Send render={<Button type="submit" size="icon-sm" className="rounded-full" aria-label="发送" />} />}><ArrowUp /></TooltipTrigger><TooltipContent side="bottom">发送</TooltipContent></Tooltip>
                    </div>
                  </ComposerPrimitive.AttachmentDropzone>
                  <p className="px-4 pt-2 text-center text-xs text-muted-foreground">上传：每个文件最多 20MiB，最多 5 个、合计 50MiB。发送：问题和解析内容合计最多 8MiB，图片编码会增大体积；超限请调整附件再发送。</p>
                </ComposerPrimitive.Root> : null}
              </ThreadPrimitive.ViewportFooter>
            </ThreadPrimitive.Viewport>
            </ThreadPrimitive.Root>}
          </>
        ) : loading ? (
          <div className="grid flex-1 place-items-center p-6 text-center"><p className="animate-pulse text-sm text-muted-foreground motion-reduce:animate-none" role="status">正在加载 AI 对话...</p></div>
        ) : (
          <div className="grid flex-1 place-items-center p-6 text-center">
            <div><Sheet><SheetTrigger render={<Button type="button" size="sm" variant="outline" className="mb-4 rounded-full md:hidden" />}><Menu />打开会话栏</SheetTrigger><SheetContent side="left" className="w-[min(22rem,90vw)] gap-0 p-0"><SheetHeader className="sr-only"><SheetTitle>AI 对话会话</SheetTitle><SheetDescription>搜索、筛选和切换 AI 对话会话。</SheetDescription></SheetHeader>{threadList()}</SheetContent></Sheet><h2 className="text-2xl font-semibold">今天需要排查什么？</h2><p className="mt-2 text-sm text-muted-foreground">尚无 AI 对话会话。选择新建对话开始。</p><Button type="button" className="mt-5 rounded-full px-4" onClick={createOrSelect} disabled={busy}>新建对话</Button></div>
          </div>
        )}
        {error ? <p className="border-t p-3 text-sm text-destructive" role="alert">{error}</p> : null}
        {controller.errors.create && (!session || isDsh) ? <p className="border-t p-3 text-sm text-destructive" role="alert">新对话创建未确认。已保留本次请求，请再次明确点击新建按钮核对；不会自动重试或发送问题。</p> : null}
      </section>
    </main>
    </AssistantRuntimeProvider>
  )
}

function ConnectedChatView({sessionId, ...props}: Omit<ChatViewProps, "dsh" | "nativeHandoff"> & {sessionId?: string}) {
  const session = props.controller.state.session
  const enabled = Boolean(session && session.id === sessionId && session.engine === "dsh" && !props.controller.errors.query)
  // Keep native receipt identity stable while a GET revalidates authorization.
  // The enabled flag and ChatView hide capabilities until that GET succeeds.
  const dsh = useDshAnalysisController(sessionId ?? "", enabled)
  const nativeHandoff = useDshHandoff(sessionId ?? "", enabled, dsh)
  return <ChatView {...props} dsh={dsh} nativeHandoff={nativeHandoff} />
}

export function ChatPage() {
  const {sessionId} = useParams()
  const navigate = useNavigate()
  const [search] = useSearchParams()
  const [selectedTargetId, setSelectedTargetId] = useState("knowledge")
  const [query, setQuery] = useState("")
  const [filter, setFilter] = useState<"all" | "normal" | "pinned" | "archived">("all")
  const chat = useChatSessionController({sessionId, query, filter})

  useEffect(() => {
    setSelectedTargetId(chat.state.session?.selected_scope?.selection.deployment_target_id ?? "knowledge")
  }, [sessionId, chat.state.session?.selected_scope?.revision])

  return (
    <ConnectedChatView
      key={sessionId ?? "new"}
      sessionId={sessionId}
      controller={chat}
      deploymentMode={search.get("mode") === "deployment"}
      navigation={{
        create: (engine) => { void chat.actions.create("dsh").then((created) => navigate(`/chat/${created.id}${engine === "dsh" ? "?mode=deployment" : ""}`)).catch(() => undefined) },
        select: (id) => navigate(`/chat/${id}`),
        remove: (id) => { void chat.actions.remove(id).then((removedId) => { if (sessionId === removedId) navigate("/chat") }).catch(() => undefined) },
        openInvestigation: (incidentId) => navigate(`/incidents/${incidentId}`),
      }}
      selectedTargetId={selectedTargetId}
      query={query}
      filter={filter}
      onQueryChange={setQuery}
      onFilterChange={setFilter}
      onScopeChange={setSelectedTargetId}
    />
  )
}
