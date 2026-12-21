import { ApiError } from "@/api/transport"
import type { ChangeRequest } from "./change-client"

type Planning = ChangeRequest["planning"]

export function changePlanningInterval(status: string, requests: ChangeRequest[] | undefined) {
  return status === "success" && requests?.some((request) => request.planning.poll_after_ms === 1000) ? 1000 : false
}

export function canPlan(changeRequest: ChangeRequest, action: Planning["allowed_actions"][number], canManage: boolean) {
  return canManage && changeRequest.planning.allowed_actions.includes(action)
}

const executionLabel = {
  not_started: "规划尚未开始",
  running: "模型规划进行中",
  completed: "模型规划已结束",
  interrupted: "模型规划已中断",
  failed: "模型规划失败",
  unknown: "模型规划结果不明",
}

const errorMessage: Record<string, string> = {
  legacy_planning_read_only: "旧记录的模型规划只读。需要重新规划时，请在事件中显式创建新的变更请求。",
  planning_in_progress: "模型仍在规划，请等待状态更新。",
  planning_unknown: "规划投递或结果尚不确定。请刷新状态核对，系统不会自动重新提交。",
  dispatch_uncertain: "规划投递结果尚不确定。请刷新状态核对，系统不会自动重新提交。",
  runtime_busy: "规划服务正忙。请刷新状态，按当前允许的操作继续。",
  planner_unavailable: "规划服务暂不可用。请刷新状态，在已有变更请求中核对后续操作。",
  model_not_ready: "模型当前不可用。请刷新状态，在已有变更请求中核对后续操作。",
  invalid_plan: "模型输出未通过计划校验，尚未发布可审批计划。",
  planning_input_too_large: "规划输入超过限制，未重新投递。已保存的输入仍保留。",
  planning_result_too_large: "规划结果超过限制，未发布可审批计划。",
  planning_conflict: "问题版本已变化。请刷新并重新核对当前问题，再显式提交。",
  secure_input_required: "敏感值必须通过 Secure Input 提交。",
  executable_proposal_forbidden: "请描述期望结果，不要提交可执行配置或命令。",
}

export function planningWriteError(error: Error) {
  if (!(error instanceof ApiError)) return "提交回执尚未确认。请刷新变更状态核对，不会自动重新提交或更换幂等键。"
  return errorMessage[error.code] ?? "规划提交未完成。请刷新变更状态，在已有记录中核对允许的操作。"
}

// Preserve only the declared safe receipt; never display arbitrary upstream payloads.
export function planningErrorReceipt(error: Error | null) {
  if (!(error instanceof ApiError) || typeof error.payload !== "object" || error.payload === null) return null
  const payload = error.payload as Record<string, unknown>
  const submission = payload.submission
  if (typeof payload.change_request_id !== "string" || typeof submission !== "object" || submission === null) return null
  const value = submission as Record<string, unknown>
  if (value.change_request_id !== payload.change_request_id || typeof value.input_id !== "string"
    || !["submit", "input", "retry"].includes(String(value.action))
    || !["reserved", "submitted", "rejected", "uncertain"].includes(String(value.admission))
    || !(value.model_revision === null || typeof value.model_revision === "string")
    || !(value.error_code === null || typeof value.error_code === "string")) return null
  return {changeRequestId: payload.change_request_id, submission: submission as NonNullable<Planning["latest_submission"]>}
}

export function isPlanningWriteUncertain(error: Error | null) {
  if (!error) return false
  const receipt = planningErrorReceipt(error)
  if (receipt) return false
  return !(error instanceof ApiError) || error.status >= 500
}

export function ChangePlanningStatus({planning}: {planning: Planning}) {
  if (planning.engine === "diagnosis") return <p className="mt-2 text-xs text-muted-foreground">
    旧记录的模型规划只读。历史、验证、审批和执行记录保留；需要重新规划时，请在事件中创建新的变更请求。
  </p>
  return <div className="mt-2 space-y-1 text-xs text-muted-foreground" role="status" aria-label="模型规划状态">
    {planning.execution ? <p>{executionLabel[planning.execution]}</p> : null}
    {planning.execution === "unknown" ? <p>投递或结果尚不确定；只核对原输入，不会自动重新提交。</p> : null}
    {planning.execution === "completed" && !planning.result_projected && !planning.error_code ? <p>正在核对规划结果，尚未发布计划。</p> : null}
    {planning.error_code && !(planning.execution === "unknown" && ["dispatch_uncertain", "planning_unknown"].includes(planning.error_code))
      ? <p>{errorMessage[planning.error_code] ?? "规划尚未完成，请按当前状态核对允许的操作。"}</p> : null}
  </div>
}
