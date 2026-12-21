import { renderToStaticMarkup } from "react-dom/server"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { describe, expect, it } from "vitest"
import { DshConversationStatus } from "./dsh-conversation"
import type { DshController } from "./dsh-controller"
describe("General Chat fact display", () => {
  it("keeps original historical origin and missing payload in analysis details", () => {
    const context = {input_operation_id: "latest", references: [{fact_id: "old-fact", origin_input_id: "original", observed_at: null, relation: "historical" as const}]}
    const controller = {analysis: {chat_session_id: "general-chat", execution: "unknown", result: {text: "not a fact", fact_refs: ["old-fact"], fact_context: context}}, history: {events: [], loading: false}, trace: {open: false}, actions: {}, model: {ready: false}} as unknown as DshController
    const html = renderToStaticMarkup(<QueryClientProvider client={new QueryClient()}><DshConversationStatus controller={controller} /></QueryClientProvider>)
    for (const text of ["分析详情", "old-fact", "历史复用", "original", "未获取展示数据", "已暂停新输入"]) expect(html).toContain(text)
    expect(html).not.toContain("本轮采集"); expect(html).not.toContain("工具 revision")
  })
})
