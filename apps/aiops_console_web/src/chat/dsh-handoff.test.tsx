import { renderToStaticMarkup } from "react-dom/server"
import { describe, expect, it } from "vitest"

import { ApiError } from "@/api/transport"
import type { ChatAttachment } from "@/chat/chat-client"
import { DshHandoffSelection, HandoffSuccessContent } from "@/chat/chat-handoff"
import type { DshEvent } from "@/chat/dsh-client"
import { dshHandoffError, selectedDshAttachments, selectedDshEvents } from "@/chat/dsh-handoff"
import { Dialog } from "@/components/ui/dialog"

const question: DshEvent = {seq: 1, type: "input", time: "2026-10-29T00:00:00Z", display: {summary: "输入", text: "检查发布问题", input_id: "untrusted-display-id"}, handoff: {input_id: "accepted-input", seq: 1, role: "user"}}
const answer: DshEvent = {seq: 2, type: "answer", time: question.time, display: {summary: "回答", text: "待核实的用户材料"}, handoff: {input_id: "accepted-input", seq: 2, role: "assistant"}}

describe("dsh Human Input handoff", () => {
  it("selects only the current history descriptors and never infers trust from text, type or a later completed turn", () => {
    const incomplete: DshEvent = {...question, seq: 3, handoff: undefined, display: {summary: "未完成", text: "有文本也不可选", input_id: "accepted-input"}}
    const events = [answer, incomplete, question, {...question}]
    const selected = selectedDshEvents(events, [answer.handoff!, question.handoff!, {input_id: "accepted-input", seq: 3, role: "user"}])
    expect(selected.map((event) => event.display.text)).toEqual(["检查发布问题", "待核实的用户材料"])
    expect(selected[0].handoff).toBe(question.handoff)
    expect(selected[1].handoff).toBe(answer.handoff)
    expect(selectedDshEvents(events, [{...answer.handoff!, input_id: "another-chat-input"}])).toEqual([])
    expect(selectedDshEvents([{...answer, handoff: undefined}], [answer.handoff!])).toEqual([])
  })

  it("previews only attachments of the selected user inputs, deduplicates them, and exposes unready status", () => {
    const file: ChatAttachment = {id: "file-1", session_id: "chat-1", filename: "release.log", content_type: "text/plain", size: 20, sha256: "a".repeat(64), status: "ready", parse_state: "ready", extraction_sha256: "b".repeat(64), model_use_status: "included", rejection_code: null, message_id: null, input_id: "accepted-input", created_at: 1, updated_at: 1}
    const files = [file, file, {...file, id: "draft", input_id: null}, {...file, id: "other-input", input_id: "another-input"}, {...file, id: "other-chat", session_id: "chat-2"}]
    expect(selectedDshAttachments("chat-1", [answer.handoff!], files)).toEqual([])
    expect(selectedDshAttachments("chat-1", [question.handoff!, answer.handoff!], files)).toEqual([file])
    expect(selectedDshAttachments("chat-1", [question.handoff!], [{...file, status: "failed"}])[0].status).toBe("failed")
  })

  it("shows no chooser for incomplete, revoked or tool history and caps a fresh choice at twenty", () => {
    const controller = {available: true, busy: false, refs: Array.from({length: 20}, () => answer.handoff!), selected: () => false, toggle: () => undefined}
    const completed = renderToStaticMarkup(<DshHandoffSelection event={answer} controller={controller} />)
    expect(completed).toContain('aria-label="选择回答 #2 用于转交"')
    expect(completed).toContain('disabled=""')
    for (const view of [
      <DshHandoffSelection event={{...answer, handoff: undefined}} controller={controller} />,
      <DshHandoffSelection event={answer} controller={{...controller, available: false}} />,
      <DshHandoffSelection event={{...answer, type: "tool_result"}} controller={controller} />,
    ]) expect(renderToStaticMarkup(view)).not.toContain('role="checkbox"')
  })

  it("shows a safe failed transfer without echoing upstream text or suggesting execution", () => {
    expect(dshHandoffError(new ApiError(409, "handoff_source_not_completed", "secret-path"))).toContain("尚未完整完成")
    expect(dshHandoffError(new ApiError(409, "investigation_terminal", "secret-path"))).toContain("已结束")
    expect(dshHandoffError(new ApiError(409, "image_delivery_incomplete", "secret-path"))).toContain("不能转交")
    expect(dshHandoffError(new Error("secret-path"))).toContain("不会自动提交")
    expect(dshHandoffError(new ApiError(502, "unknown", "secret-path"))).not.toContain("secret-path")
  })

  it("reports a new incident as saved Human Input waiting for explicit analysis", () => {
    const markup = renderToStaticMarkup(<Dialog open><HandoffSuccessContent handoff={{
      id: "handoff-1", chat_session_id: "chat-1", target_type: "user_created_incident", incident_id: "incident-new", investigation_id: "investigation-new",
      selected_message_ids: [], selected_native_selection: [question.handoff!], execution_policy: "human_input_only", created_at: 1, idempotent: false,
    }} /></Dialog>)
    for (const text of ["Human Input", "等待显式开始分析", "附件已保留", "不会自动送入模型", "进入事件调查"]) expect(markup).toContain(text)
  })
})
