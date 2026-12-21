import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { renderToStaticMarkup } from "react-dom/server"
import { describe, expect, it } from "vitest"

import type { ChangeRequest } from "./change-client"
import { ChangeRequestsSection } from "./change-requests-section"
import { changePlanningInterval } from "./change-planning"

const request: ChangeRequest = {
  id: "change-1", incident_id: "incident-1", submitted_by: "user-1",
  desired_outcome: "恢复容量", context: "", status: "planning",
  active_phase: {id: "phase-1", sequence: 1, status: "planning", created_at: 1, updated_at: 1},
  active_revision: {id: "question-1", number: 1, status: "needs_input", question: "目标副本数？", plan: null, validation: null, created_at: 1, superseded_at: null},
  revisions: [], events: [], created_at: 1, updated_at: 1,
  planning: {engine: "dsh", execution: "running", latest_submission: null, result_projected: false, error_code: null, allowed_actions: [], poll_after_ms: 1000},
}
function render(value: ChangeRequest, canManage = true) {
  return renderToStaticMarkup(<QueryClientProvider client={new QueryClient()}>
    <ChangeRequestsSection incidentId="incident-1" changeRequests={[value]} canManage={canManage} showComposer={false} />
  </QueryClientProvider>)
}

describe("ChangePlan server-owned actions and progress", () => {
  it("keeps old questions readable while running or unknown without offering input or retry", () => {
    for (const execution of ["running", "unknown"] as const) {
      const markup = render({...request, planning: {...request.planning, execution, poll_after_ms: execution === "running" ? 1000 : null}})
      expect(markup).toContain("目标副本数？")
      expect(markup).not.toContain("重试规划")
      expect(markup).not.toContain("变更请求补充输入")
      expect(markup).not.toContain("执行 Change")
    }
  })

  it("only offers explicit input/retry when both the server and current view allow it", () => {
    const needsInput: ChangeRequest = {...request, status: "needs_input", planning: {...request.planning, execution: "completed", result_projected: true, allowed_actions: ["input"], poll_after_ms: null}}
    expect(render(needsInput)).toContain("变更请求补充输入")
    expect(render(needsInput, false)).not.toContain("变更请求补充输入")
    const retry: ChangeRequest = {...request, planning: {...request.planning, execution: "completed", error_code: "invalid_plan", allowed_actions: ["retry"], poll_after_ms: null}}
    expect(render(retry)).toContain("未通过计划校验")
    expect(render(retry)).toContain("重试规划")
    expect(render(retry, false)).not.toContain("重试规划")
    expect(render({...retry, status: "expired", planning: {...retry.planning, allowed_actions: []}})).not.toContain("重试规划")
  })

  it("preserves legacy history as read-only for a manager", () => {
    const markup = render({...request, status: "needs_input", planning: {engine: "diagnosis", execution: null, latest_submission: null, result_projected: null, error_code: "legacy_planning_read_only", allowed_actions: [], poll_after_ms: null}})
    expect(markup).toContain("旧记录的模型规划只读")
    expect(markup).toContain("目标副本数？")
    expect(markup).not.toContain("重试规划")
    expect(markup).not.toContain("变更请求补充输入")
  })

  it("polls only the server hint on successful detail/Workbench reads and stops on unknown, terminal or read error", () => {
    expect(changePlanningInterval("success", [request])).toBe(1000)
    expect(changePlanningInterval("success", [{...request, planning: {...request.planning, execution: "completed", result_projected: false}}])).toBe(1000)
    expect(changePlanningInterval("error", [request])).toBe(false)
    expect(changePlanningInterval("pending", undefined)).toBe(false)
    for (const execution of ["unknown", "failed", "interrupted", "completed"] as const) {
      expect(changePlanningInterval("success", [{...request, planning: {...request.planning, execution, poll_after_ms: null}}])).toBe(false)
    }
  })
})
