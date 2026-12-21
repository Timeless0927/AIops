import { ResourceDisplay, type DisplayResourceType } from "@/resources/resource-display"
import { useRef, useState } from "react"
import { AlertCircleIcon, CheckCircle2Icon, CircleHelpIcon, LoaderCircleIcon, RefreshCwIcon } from "lucide-react"

import { ApiError, newClientId } from "@/api/transport"
import { Alert, AlertDescription } from "@/components/ui/alert"
import { Button } from "@/components/ui/button"
import { Card } from "@/components/ui/card"
import { Dialog, DialogClose, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { Textarea } from "@/components/ui/textarea"
import type { InvestigationAnalysis, InvestigationAnalysisInput } from "./investigation-analysis-client"

const errors: Record<string, string> = {
  unauthorized: "请先登录后再查看分析状态。",
  not_found: "当前账号无法访问此调查分析。",
  scope_changed: "资源绑定已变化，请核对当前目标。",
  profile_mismatch: "分析配置已变化，请联系管理员核对。",
  plugin_not_admitted: "分析能力当前不可用，请联系管理员核对。",
  model_revision_mismatch: "模型配置已变化，请刷新状态后重新确认。",
  cluster_not_ready: "集群连接器尚未就绪或已离线，请恢复连接后重新确认。",
  resource_read_failed: "未能取得 Deployment 状态，请核对集群连接后重新确认。",
  human_input_context_too_large: "已保留的 Human Input 超过本次分析可接收的大小，请修正或撤回部分材料后重新确认。系统不会截断或静默遗漏内容。",
  human_input_changed: "分析依据已被修正或撤回，本次结果未发布。请核对当前材料后明确发起新分析。",
  runtime_busy: "分析服务正忙，本次操作未启动。请稍后明确重新查询。",
  runtime_unavailable: "分析服务暂不可用，请稍后刷新状态。",
  provider_not_ready: "模型服务尚未就绪，请联系管理员核对模型设置。",
  dispatch_uncertain: "提交结果尚不确定。请只读刷新状态核对，系统不会自动重放。",
  input_in_progress: "上次操作尚未确定结束，请只读刷新状态。",
  stale_cursor: "调查进度已变化，请刷新状态后重新确认。",
  idempotency_conflict: "提交与已有记录冲突，请刷新状态后核对。",
  invalid_output: "本次分析结果未通过校验，未发布新的判断或建议。",
  analysis_not_applicable: "此调查不使用告警分析操作，请沿原调查流程处理。",
  dsh_operation_not_supported: "当前调查暂不支持此操作。请使用明确的继续分析或重新查询。",
  untrusted_ingress: "告警入口尚未完成可信认证，未启动自动分析。请联系管理员核对告警接入。",
  native_interrupted: "分析执行已中断，已有记录保留；不会自动恢复。",
  native_failed: "分析执行失败，已有记录保留；不会自动重试。",
}

export function investigationAnalysisError(error: unknown) {
  const code = typeof error === "string" ? error : error instanceof ApiError ? error.code : null
  return code && errors[code] ? errors[code] : "无法确认操作结果。请只读刷新状态核对，系统不会自动重试。"
}

export function analysisActionAvailability(analysis: InvestigationAnalysis) {
  const stable = analysis.applicable && analysis.engine === "dsh" && !analysis.legacy_terminal
    && !["running", "unknown"].includes(analysis.execution)
    && !["reserved", "uncertain"].includes(analysis.latest_submission?.admission ?? "")
  return {
    canContinue: stable && Boolean(analysis.cursor) && analysis.allowed_actions.includes("continue"),
    canConfirmQuery: stable && analysis.resource_target?.resource_type === "k8s.deployment@1" && analysis.allowed_actions.includes("confirm_query"),
  }
}

const legacyStatuses: Record<NonNullable<InvestigationAnalysis["legacy_terminal"]>["execution"], string> = {
  unknown: "旧输入执行结果不明，业务结果未发布",
  completed: "模型已完成，旧格式业务结果未发布",
  failed: "模型已失败，旧格式业务结果未发布",
  interrupted: "模型已中断，旧格式业务结果未发布",
  not_dispatched: "旧输入未执行，业务结果未发布",
}
const legacyReasons: Record<string, string> = {
  legacy_result_withheld: "旧格式结果已停止发布，不会更新已有判断、证据或建议。",
  format_unproven: "无法从保留材料确认旧输入格式，执行结果仍待核对。",
}
const legacyTextUnavailable: Record<string, string> = {
  terminal_unproven: "终态尚未确认，暂不能展示原文。",
  runtime_unavailable: "原文当前不可读取，请稍后只读刷新。",
  terminal_changed: "当前执行记录与已确认终态不一致，原文暂不可展示。",
  text_digest_changed: "当前原文与已确认记录不一致，原文暂不可展示。",
  text_unavailable: "没有可展示的受控原文；原文可能为空、超出展示限制或不可用。",
}

function statusText(analysis: InvestigationAnalysis) {
  if (analysis.legacy_terminal) return legacyStatuses[analysis.legacy_terminal.execution]
  switch (analysis.execution) {
    case "not_started": return analysis.start_policy === "explicit" ? !analysis.latest_submission ? "等待显式分析" : "首次分析未开始"
      : analysis.error_code || analysis.latest_submission?.admission === "rejected" ? "首次自动分析未开始" : "等待首次自动分析"
    case "running": return analysis.start_policy === "automatic_alert" && analysis.latest_submission?.action === "start" ? "首次自动分析中" : "分析进行中"
    case "completed": return analysis.result_projected ? "分析结果已更新" : "等待分析结果发布"
    case "interrupted": return "分析中断"
    case "failed": return "分析失败"
    case "unknown": return "执行结果不明"
  }
}

const descriptions: Record<InvestigationAnalysis["execution"], string> = {
  not_started: "首次分析由已认证告警触发。页面加载或刷新只读取状态，不会启动模型或查询集群。",
  running: "正在分析已有事实。结果会发布到本页的调查事件、证据步骤与判断区域。",
  completed: "分析判断和证据通过本页原有调查区域展示；建议动作仍须经过审批。",
  interrupted: "已有调查记录仍可查看。仅在你明确选择继续后提交新输入，不会自动恢复。",
  failed: "本次分析未成功完成。已有调查记录保留，可按当前可用操作明确继续或重新查询。",
  unknown: "无法确认上次执行是否完成，已禁止新输入。请只读刷新核对；系统不会自动重放。",
}

type Props = {
  analysis: InvestigationAnalysis
  resourceTypes?: readonly DisplayResourceType[]
  submitting: boolean
  refreshing: boolean
  inputError: unknown
  pollingPaused: boolean
  onRefresh: () => void
  onSubmit: (input: InvestigationAnalysisInput) => Promise<unknown>
}

export function InvestigationAnalysisPanel({analysis, resourceTypes = [], submitting, refreshing, inputError, pollingPaused, onRefresh, onSubmit}: Props) {
  const [content, setContent] = useState("")
  const [confirmation, setConfirmation] = useState<{cursor: string | null; content: string} | null>(null)
  const submittingNow = useRef(false)
  const actions = analysisActionAvailability(analysis)
  const canContinue = actions.canContinue && !submitting && !refreshing && !inputError
  const canQuery = actions.canConfirmQuery && !submitting && !refreshing && !inputError
  const target = analysis.resource_target
  const admission = analysis.latest_submission?.admission
  const legacyTerminal = analysis.legacy_terminal
  const explicit = analysis.start_policy === "explicit"
  const firstExplicit = explicit && analysis.execution === "not_started" && !analysis.latest_submission
  const errorCode = analysis.error_code ?? analysis.latest_submission?.error_code
  const isUncertain = legacyTerminal ? legacyTerminal.execution === "unknown"
    : analysis.execution === "unknown" || admission === "uncertain" || admission === "reserved"
  const confirmedProgress = confirmation?.cursor === analysis.cursor
  const Icon = legacyTerminal ? isUncertain ? CircleHelpIcon : AlertCircleIcon
    : analysis.execution === "running" ? LoaderCircleIcon : analysis.result_projected ? CheckCircle2Icon : isUncertain ? CircleHelpIcon : AlertCircleIcon

  async function submit(action: InvestigationAnalysisInput["action"]) {
    if (submittingNow.current || (action === "continue" ? !canContinue : !canQuery)) return
    if (action === "confirm_query" && (!confirmation || !confirmedProgress)) return
    submittingNow.current = true
    const text = action === "confirm_query" ? confirmation!.content : content.trim() || "请基于已有事实继续分析。"
    const cursor = action === "confirm_query" ? confirmation!.cursor : analysis.cursor
    setConfirmation(null)
    try {
      await onSubmit({action, idempotency_key: newClientId(), content: text, expected_cursor: cursor})
      setContent("")
    } catch {
      // The query module displays the receipt/error and never replays this input.
    } finally { submittingNow.current = false }
  }

  return <Card className="gap-0 py-0">
    <section aria-labelledby="investigation-analysis-title" className="space-y-4 p-4">
      <header className="flex flex-wrap items-start gap-3">
        <Icon aria-hidden="true" className={`mt-0.5 size-4 text-muted-foreground ${!legacyTerminal && analysis.execution === "running" ? "animate-spin motion-reduce:animate-none" : ""}`} />
        <div className="min-w-0 flex-1">
          <h2 id="investigation-analysis-title" className="text-base font-semibold">{explicit ? "事件分析" : "告警分析"}</h2>
          <p className="mt-1 font-medium" role="status">{statusText(analysis)}</p>
        </div>
        <Button type="button" size="sm" variant="outline" onClick={onRefresh} disabled={refreshing}><RefreshCwIcon />刷新分析状态</Button>
      </header>
      <p className="text-sm text-muted-foreground">{legacyTerminal ? "旧输入仅供授权只读核对，不会自动重投。"
        : firstExplicit || (explicit && analysis.execution === "not_started")
        ? "已转交的内容作为 Human Input 保留。页面加载或刷新只读取状态；点击查询并开始分析才会读取资源和提交分析。附件保留不等于自动送入模型。"
        : descriptions[analysis.execution]}</p>
      <div className="min-w-0 rounded-md bg-muted/50 px-3 py-2 text-sm">固定查询目标：{target ? <ResourceDisplay resource={target} resourceTypes={resourceTypes} /> : "当前目标不可用"}</div>
      {errorCode ? <Alert><AlertCircleIcon /><AlertDescription>{investigationAnalysisError(errorCode)}</AlertDescription></Alert> : null}
      {inputError ? <Alert variant="destructive"><AlertCircleIcon /><AlertDescription>{investigationAnalysisError(inputError)}</AlertDescription></Alert> : null}
      {!legacyTerminal && admission === "reserved" ? <p role="status" className="text-sm text-muted-foreground">操作已登记，正在确认提交状态。请勿重复提交。</p> : null}
      {!legacyTerminal && admission === "uncertain" ? <p role="status" className="text-sm text-muted-foreground">提交结果尚不确定，不会自动重放。请刷新状态核对。</p> : null}
      {!legacyTerminal && admission === "submitted" && !analysis.result_projected && ["not_started", "running"].includes(analysis.execution) ? <p role="status" className="text-sm text-muted-foreground">输入已接受，等待分析结果；已接受不代表分析已完成。</p> : null}
      {legacyTerminal ? <section aria-labelledby="legacy-input-title" className="space-y-2 border-t pt-4">
        <h3 id="legacy-input-title" className="text-sm font-medium">旧输入原文（只读）</h3>
        <p className="text-sm text-muted-foreground">{legacyReasons[legacyTerminal.reason] ?? "旧输入业务结果未发布。"}</p>
        {legacyTerminal.result_text !== null
          ? <pre aria-label="旧输入原文" className="max-h-80 overflow-auto whitespace-pre-wrap break-words rounded-md bg-muted/50 p-3 text-xs">{legacyTerminal.result_text}</pre>
          : <p className="text-sm text-muted-foreground">{legacyTextUnavailable[legacyTerminal.text_unavailable_reason ?? ""] ?? "原文当前不可展示，请只读刷新核对。"}</p>}
      </section> : null}
      {!analysis.result_projected ? <p className="text-sm text-muted-foreground">本次尚未发布新结果。下方保留的判断、证据与事件属于已有记录，不能视为本次分析结论。</p> : null}
      {pollingPaused ? <p role="status" className="text-sm text-muted-foreground">自动状态刷新已暂停，请手动刷新分析状态。是否完成以服务端为准。</p> : null}
      {!legacyTerminal && !isUncertain ? <form className="space-y-3 border-t pt-4" onSubmit={(event) => { event.preventDefault(); void submit("continue") }}>
        <label className="grid gap-2 text-sm">补充说明（可选）
          <Textarea aria-label="分析补充说明" maxLength={3000} value={content} onChange={(event) => setContent(event.target.value)} disabled={submitting || (!actions.canContinue && !actions.canConfirmQuery)} placeholder="描述希望进一步核对的内容" />
        </label>
        <div className="flex flex-wrap gap-2">
          <Button type="submit" disabled={!canContinue}>继续分析（不重新查询）</Button>
          <Button type="button" variant="outline" disabled={!canQuery} onClick={() => setConfirmation({cursor: analysis.cursor, content: content.trim() || (firstExplicit ? "请查询此 Deployment 状态并结合已转交的 Human Input 开始分析。" : "请重新查询此 Deployment 状态并继续分析。")})}>{firstExplicit ? "查询资源并开始分析" : "重新查询 Deployment 状态"}</Button>
        </div>
        {!["not_started", "running"].includes(analysis.execution) && !analysis.allowed_actions.length ? <p className="text-sm text-muted-foreground">当前没有可用的继续或查询操作。仅当前具备目标读取权限的团队 SRE 可在条件满足时操作。</p> : null}
        <p className="text-xs text-muted-foreground">继续分析沿用已有事实。重新查询只在你确认后读取同一 Deployment 的副本数、版本和状态条件，不读取配置、环境变量或 Secret。每次操作重新核验权限；模型建议不构成查询或执行授权。</p>
      </form> : null}
      <p className="text-xs text-muted-foreground">{legacyTerminal
        ? isUncertain ? "终态尚未确认时不能开始新一轮调查；请只读刷新核对。" : "旧输入不能继续。新一轮调查须通过既有入口显式发起，并重新授权和取证。"
        : "本阶段暂不支持暂停、接管、终止或重新建立调查。业务反馈仅作注释，需明确继续分析才会提交模型。"}</p>
    </section>
    <Dialog open={!legacyTerminal && Boolean(confirmation)} onOpenChange={(open) => { if (!open) setConfirmation(null) }}>
      <DialogContent>
        <DialogHeader><DialogTitle>{firstExplicit ? "确认查询资源并开始分析" : "确认重新查询 Deployment 状态"}</DialogTitle><DialogDescription>{firstExplicit ? "将按你的当前权限查询固定 Deployment，并结合已转交的 Human Input 开始分析。" : "将按你的当前权限重新查询同一固定 Deployment，再用新事实继续分析。"}</DialogDescription></DialogHeader>
        {target ? <ResourceDisplay resource={target} resourceTypes={resourceTypes} /> : <p>当前目标不可用</p>}
        <p className="text-sm">只读取副本数、版本和状态条件，不读取配置、环境变量或 Secret。</p>
        {!confirmedProgress ? <p role="alert" className="text-sm text-destructive">调查进度已变化，请取消并重新核对。</p> : null}
        <DialogFooter><DialogClose render={<Button type="button" variant="outline" />}>取消</DialogClose><Button type="button" disabled={!canQuery || !confirmedProgress} onClick={() => { void submit("confirm_query") }}>{firstExplicit ? "确认查询并开始分析" : "确认查询并继续"}</Button></DialogFooter>
      </DialogContent>
    </Dialog>
  </Card>
}
