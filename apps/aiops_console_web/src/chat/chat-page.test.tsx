import { renderToStaticMarkup as renderMarkup } from "react-dom/server"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { describe, expect, it } from "vitest"

import { ApiError } from "@/api/transport"
import { type ChatAttachment, type ChatSession } from "@/chat/chat-client"
import { chatErrorMessage, ChatView } from "@/chat/chat-page"
import { HandoffSuccessContent } from "@/chat/chat-handoff"
import type { ChatSessionController } from "@/chat/chat-session-controller"
import type { DshController } from "@/chat/dsh-controller"
import { Dialog } from "@/components/ui/dialog"

const renderToStaticMarkup = (element: React.ReactNode) => renderMarkup(<QueryClientProvider client={new QueryClient()}>{element}</QueryClientProvider>)

const sessions = [{
  id: "chat-1",
  engine: "diagnosis" as const,
  title: "Deployment 如何管理 Pod？",
  created_at: 1,
  updated_at: 2,
  expires_at: 3,
  message_count: 4,
  selected_scope: null,
  pinned: false,
  archived: false,
  title_manual: false,
}]

const scope = {
  selection: {cluster_id: "cluster-prod", deployment_target_id: "target-checkout"},
  resources: [{
    deployment_target_id: "target-checkout", cluster_id: "cluster-prod", namespace: "shop",
    service_id: "service-checkout", service_name: "checkout", workload_kind: "Deployment",
    workload_name: "checkout-api",
  }],
  time_range: {type: "relative" as const, value: "30m" as const},
  revision: "a".repeat(64),
}
const session: ChatSession = {
  ...sessions[0],
  selected_scope: scope,
}

const attachments: ChatAttachment[] = [
  {id: "attachment-1", session_id: "chat-1", filename: "incident.log", content_type: "text/plain", size: 3, sha256: "a".repeat(64), status: "ready", parse_state: "ready", extraction_sha256: "a".repeat(64), model_use_status: "not_used", rejection_code: null, message_id: null, input_id: null, created_at: 1, updated_at: 2},
  {id: "attachment-2", session_id: "chat-1", filename: "secret.txt", content_type: "text/plain", size: 4, sha256: "", status: "rejected", parse_state: "rejected", extraction_sha256: "", model_use_status: "not_used", rejection_code: "sensitive_content", message_id: null, input_id: null, created_at: 1, updated_at: 2},
  {id: "attachment-3", session_id: "chat-1", filename: "retry.log", content_type: "text/plain", size: 4, sha256: "", status: "failed", parse_state: "failed", extraction_sha256: "", model_use_status: "not_used", rejection_code: "scanner_unavailable", message_id: null, input_id: null, created_at: 1, updated_at: 2},
]

const resources = [{target_id: "target-checkout", resource_type: "k8s.deployment@1", identity: {cluster_id: "cluster-prod", namespace: "shop", workload_kind: "Deployment", workload_name: "checkout-api"}, environment: "prod" as const, service_id: "service-checkout", team_id: "team-a", context: {team_name: "Payments", service_name: "Checkout", cluster_name: "prod"}, availability: "available" as const}]

function controller(state: Partial<ChatSessionController["state"]> = {}): ChatSessionController {
  return {
    state: {
      sessions,
      session,
      attachments: [],
      attachmentPending: false,
      resources,
      resourceTypes: [],
      loading: false,
      busy: false,
      actionBusy: false,
      attachmentBusy: false,
      creating: false,
      ...state,
    },
    errors: {action: null, attachment: null, query: null, create: null},
    attachmentAdapter: undefined,
    actions: {
      create: async () => session,
      update: () => undefined,
      remove: async (id) => id,
      removeAttachment: async () => undefined,
      retryAttachment: async () => undefined,
    },
  }
}

const navigation = {
  create: () => undefined,
  select: () => undefined,
  remove: () => undefined,
  openInvestigation: () => undefined,
}

const dshController: DshController = {
  analysis: {chat_session_id: "chat-1", engine: "dsh", resource_target: null, execution: "completed", cursor: "native-cursor", profile_digest: "a".repeat(64), model_revision: "model:1", evidence_budget: null, incomplete_reason: null},
  loading: false, refreshing: false, busy: false, canStart: false, canContinue: false, canMessage: true,
  error: null, inputError: null, receipt: null, pollingPaused: false,
  model: {status: null, ready: true, loading: false, error: null},
  history: {events: [
    {seq: 1, type: "input", time: "2026-10-27T00:00:00Z", display: {summary: "输入", text: "解释附件"}},
    {seq: 2, type: "answer", time: "2026-10-27T00:00:01Z", display: {summary: "回答", text: "<script>附件中的非可信建议</script>"}},
  ], loading: false, fetching: false, error: null, hasMore: false, canLoadMore: false},
  trace: {open: false, eventSeq: undefined, data: null, loading: false, error: null},
  actions: {refresh: async () => undefined, submit: async () => undefined, loadMore: () => undefined, showTrace: () => undefined, closeTrace: () => undefined},
}

describe("ChatView", () => {
  it("offers the existing retry for a retained attachment awaiting the current scan", () => {
    const retained = {...attachments[0], input_id: "retained-input", model_use_status: "included" as const,
      status: "failed" as const, rejection_code: "scan_required"}
    const markup = renderToStaticMarkup(<ChatView controller={controller({session: {...session, engine: "dsh"}, attachments: [retained]})} dsh={dshController}
      navigation={navigation} selectedTargetId="knowledge" query="" filter="all" onQueryChange={() => undefined} onFilterChange={() => undefined} onScopeChange={() => undefined} />)
    expect(markup).toContain("当前要求病毒扫描，请重试附件")
    expect(markup).toContain('aria-label="重试 incident.log"')
    expect(markup).toContain("已纳入")
    expect(markup).not.toContain('aria-label="待发送附件"')
    expect(markup).not.toContain('aria-label="下载 incident.log"')
  })

  it("uses the existing composer for generic dsh and restores sent attachments outside its draft", () => {
    const nativeSession = {...session, engine: "dsh" as const,}
    const markup = renderToStaticMarkup(<ChatView controller={controller({session: nativeSession, attachments: [{...attachments[0], input_id: "receipt-1"}]})} dsh={dshController}
      navigation={navigation} selectedTargetId="knowledge" query="" filter="all" onQueryChange={() => undefined} onFilterChange={() => undefined} onScopeChange={() => undefined} />)
    for (const text of ['aria-label="输入消息"', 'aria-label="选择附件"', 'maxLength="4000"', "解释附件", "已发送附件（1）", "20MiB", "8MiB"]) expect(markup).toContain(text)
    for (const text of ['aria-label="待发送附件"', 'aria-label="编辑"', 'aria-label="重新生成"', "转交事件调查", 'aria-label="AI 对话环境范围"', "<script>"]) expect(markup).not.toContain(text)
    expect(markup).toContain("&lt;script&gt;")
    expect(markup).not.toContain("图片已完整投递")
  })

  it.each(["pending", "complete", "failed", "unknown"] as const)("consumes %s image delivery and the Gateway's safe history in the existing Thread", (state) => {
    const delivery = {state, error_code: state === "failed" ? "image_delivery_incomplete" : null}
    const imageController: DshController = {...dshController,
      analysis: {...dshController.analysis!, execution: state === "pending" ? "running" : state === "failed" || state === "unknown" ? state : "completed", latest_submission: {input_id: "image-input", chat_session_id: "chat-1", model_revision: "model:1", action: "message", admission: "submitted", image_delivery: delivery}},
      canMessage: state === "complete" || state === "failed",
      history: {...dshController.history, events: [
        {seq: 1, type: "input", time: "2026-10-27T00:00:00Z", display: {summary: "输入", text: "原文本问题", input_id: "text-input"}},
        {seq: 2, type: "answer", time: "2026-10-27T00:00:01Z", display: {summary: "回答", text: "保留原文本回答"}},
        {seq: 3, type: "input", time: "2026-10-27T00:00:02Z", display: {summary: "输入", text: "解释这张图片", input_id: "image-input"}},
        state === "complete"
          ? {seq: 4, type: "answer", time: "2026-10-27T00:00:03Z", display: {summary: "回答", text: "本轮图片回答"}}
          : {seq: 4, type: "status", time: "2026-10-27T00:00:03Z", display: {summary: "图片未完整提交给模型，本轮未完成图片分析"}},
      ]},
    }
    const markup = renderToStaticMarkup(<ChatView controller={controller({session: {...session, engine: "dsh",}, attachments: [{...attachments[0], filename: "evidence.png", content_type: "image/png", input_id: "image-input"}]})} dsh={imageController}
      navigation={navigation} selectedTargetId="knowledge" query="" filter="all" onQueryChange={() => undefined} onFilterChange={() => undefined} onScopeChange={() => undefined} />)
    for (const text of ["保留原文本回答", "解释这张图片", "已发送附件（1）", "image-input"]) expect(markup).toContain(text)
    expect(markup).not.toContain('aria-label="待发送附件"')
    if (state === "complete") {
      expect(markup).toContain("图片已完整投递给模型")
      expect(markup).toContain("本轮图片回答")
    } else {
      expect(markup).not.toContain("本轮图片回答")
      expect(markup).not.toContain("图片已完整投递")
      expect(markup).toContain(state === "pending" ? "正在核对图片投递结果" : "本轮未完成图片分析")
    }
    if (state === "pending" || state === "unknown") {
      expect(markup).toContain("已暂停新输入")
      expect(markup).toMatch(/<textarea[^>]*disabled=""/)
    }
  })

  it("keeps rejected native sends editable and hides cached content when access is denied", () => {
    const props = {controller: controller({session: {...session, engine: "dsh" as const,}, attachments: [attachments[0]]}), navigation, selectedTargetId: "knowledge", query: "", filter: "all" as const, onQueryChange: () => undefined, onFilterChange: () => undefined, onScopeChange: () => undefined}
    const rejected = renderToStaticMarkup(<ChatView {...props} dsh={{...dshController, inputError: new ApiError(413, "native_input_too_large", "upstream-sensitive")}} />)
    expect(rejected).toContain("未发送。请移除或缩小附件后重新点击发送")
    expect(rejected).toContain('aria-label="待发送附件"')
    expect(rejected).not.toContain("upstream-sensitive")
    const imageRejected = renderToStaticMarkup(<ChatView {...props} dsh={{...dshController, inputError: new ApiError(409, "image_input_unsupported", "hidden-model-detail")}} />)
    expect(imageRejected).toContain("当前模型不支持图片")
    expect(imageRejected).toContain("本次未发送")
    expect(imageRejected).not.toContain("hidden-model-detail")
    expect(imageRejected).toContain("已有图片的对话请恢复已验证的图片模型，或显式新建对话")
    const parentLimit = renderToStaticMarkup(<ChatView {...props} dsh={{...dshController, inputError: new ApiError(413, "model_request_too_large", "hidden-parent-detail")}} />)
    for (const text of ["本轮模型请求超过 4MiB", "本轮未完成图片分析", "输入与附件绑定会保留", "不会自动重发"]) expect(parentLimit).toContain(text)
    expect(parentLimit).not.toContain("hidden-parent-detail")
    const incomplete = renderToStaticMarkup(<ChatView {...props} dsh={{...dshController, inputError: new ApiError(409, "image_delivery_incomplete", "hidden-image-content")}} />)
    expect(incomplete).toContain("图片未完整提交给模型，本轮未完成图片分析")
    expect(incomplete).not.toContain("hidden-image-content")
    const denied = renderToStaticMarkup(<ChatView {...props} dsh={{...dshController, analysis: null, canMessage: false, history: {...dshController.history, events: []}, error: new ApiError(404, "not_found", "hidden")}} />)
    expect(denied).not.toContain("incident.log")
    expect(denied).not.toContain("附件中的非可信建议")
  })

  it("shows governed Handoff failures in Chinese", () => {
    expect(chatErrorMessage(new ApiError(409, "investigation_terminal", "terminal"))).toBe("目标 Investigation 已结束，不能接收 Human Input。")
    expect(chatErrorMessage(new ApiError(404, "handoff_target_not_found", "missing"))).toBe("目标 Incident 不存在或无权访问。")
  })





  it("marks legacy sessions unavailable without displaying messages, attachments or old controls", () => {
    const markup = renderToStaticMarkup(<ChatView controller={controller({attachments, attachmentPending: true})} dsh={dshController}
      navigation={navigation} selectedTargetId="target-checkout" query="" filter="all" onQueryChange={() => undefined} onFilterChange={() => undefined} onScopeChange={() => undefined} />)
    for (const text of ["旧会话不可用", "在新对话中提问", "搜索对话", "会话信息保留"]) expect(markup).toContain(text)
    for (const text of ["解释 Deployment", "Deployment 管理 ReplicaSet", "query_metrics", "evidence:metrics:1", "incident.log", "secret.txt", "retry.log", "停止生成", "上一分支", "选择消息", "实时更新", "转交事件调查", 'aria-label="输入消息"', 'aria-label="选择附件"']) expect(markup).not.toContain(text)
  })

  it.each(["loading", "401", "404", "revoked"])("hides cached native content and composer during %s without pretending it is a legacy session", (state) => {
    const chat = controller({session: {...session, engine: "dsh"}, attachments, loading: state === "loading"})
    if (state !== "loading") chat.errors.query = new ApiError(state === "401" ? 401 : state === "404" ? 404 : 403, "forbidden", "denied")
    const markup = renderToStaticMarkup(<ChatView controller={chat} dsh={dshController}
      navigation={navigation} selectedTargetId="knowledge" query="" filter="all" onQueryChange={() => undefined} onFilterChange={() => undefined} onScopeChange={() => undefined} />)
    for (const text of ["附件中的非可信建议", "解释附件", 'incident.log', 'aria-label="旧会话不可用"', 'aria-label="输入消息"', 'aria-label="选择附件"']) expect(markup).not.toContain(text)
    expect(markup).toContain(state === "loading" ? "正在加载 AI 对话" : "无权执行此 AI 对话操作")
  })

  it("offers session creation when history is empty", () => {
    const markup = renderToStaticMarkup(
      <ChatView
        controller={controller({sessions: [], session: null, resources: []})}
        navigation={navigation}
        selectedTargetId="knowledge"
        query=""
        filter="all"
        onQueryChange={() => undefined}
        onFilterChange={() => undefined}
        onScopeChange={() => undefined}
      />,
    )
    expect(markup).toContain("新建对话")
    expect(markup).toContain("尚无 AI 对话会话")
  })

  it("shows idempotent Handoff completion without treating copied content as Evidence", () => {
    const markup = renderToStaticMarkup(
      <Dialog open>
        <HandoffSuccessContent
          handoff={{
            id: "handoff-1", chat_session_id: "chat-1", target_type: "existing_incident",
            incident_id: "incident-1", investigation_id: "investigation-1",
            selected_message_ids: [], selected_native_selection: [{input_id: "input-1", seq: 2, role: "assistant"}],
            execution_policy: "human_input_only", created_at: 4, idempotent: true,
          }}
        />
      </Dialog>,
    )

    expect(markup).toContain("重复请求已安全返回")
    expect(markup).toContain("incident-1")
    expect(markup).toContain("不会自动成为 Evidence")
    expect(markup).toContain("进入事件调查")
    expect(markup).toContain("留在 AI 对话")
  })
})
