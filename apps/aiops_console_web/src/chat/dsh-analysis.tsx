import { FactCards } from "@/resources/fact-display"
import { chatFactSelections, FactReadControls, useAcceptedToolFacts } from "@/resources/tool-facts"
import { useState } from "react"

import { ApiError, newClientId } from "@/api/transport"
import { useDshAnalysisController, type DshController } from "@/chat/dsh-controller"
import type { DshAnalysis } from "@/chat/dsh-client"
import { DshHandoffBar, DshHandoffSelection } from "@/chat/chat-handoff"
import type { DshHandoffController } from "@/chat/dsh-handoff"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Dialog, DialogClose, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { Textarea } from "@/components/ui/textarea"
import { ResourceDisplay, projectResourceDisplay, type DisplayResourceType } from "@/resources/resource-display"
import type { ResourceWorkspace } from "@/resources/resource-client"

const executionLabels = {
  not_started: "尚未开始", running: "分析中", completed: "已完成",
  interrupted: "已中断", failed: "分析失败", unknown: "状态待核对",
}
const eventLabels = {input: "输入", tool_call: "工具调用", tool_result: "工具结果", answer: "回答", status: "进度"}
const admissionLabels = {reserved: "提交处理中", submitted: "已接受", rejected: "已拒绝", uncertain: "提交结果待核对"}
const errorLabels: Record<string, string> = {
  stale_cursor: "进度已变化，请刷新状态后重新确认。",
  scope_changed: "目标绑定已变化，无法继续此诊断。",
  input_in_progress: "当前输入仍在处理中，请只读刷新查看进展。",
  cluster_not_ready: "Connector 尚未验证或已离线，无法读取新数据；已有历史仍可查看。",
  resource_read_failed: "读取 Deployment 状态失败，未获得新的有效事实。",
  runtime_unavailable: "分析服务暂不可用，请稍后只读刷新；不会自动继续。",
  history_unavailable: "原生历史暂不可用，不会通过执行任务恢复历史。",
  runtime_busy: "分析服务繁忙，本次输入不会自动重试。",
  dispatch_uncertain: "提交结果不明，请先刷新并核对原生历史；不会自动重发。",
  plugin_not_admitted: "当前运行配置未获管理员准入，无法提交新输入。",
  profile_mismatch: "运行配置已变化，请联系管理员核对。",
  engine_mismatch: "当前会话引擎不支持此操作。",
  provider_not_ready: "模型尚未就绪，请联系管理员核对现有模型设置并显式测试；已有历史仍可查看。",
  model_revision_mismatch: "模型版本已变化，请先刷新状态，再明确发起新的输入；不会自动重发。",
  model_target_not_allowed: "模型地址尚未获部署准入，请联系管理员核对现有模型设置。",
  owner_unavailable: "模型配置服务暂不可用，请只读刷新；已有历史仍可查看。",
  native_input_too_large: "本次发送内容超过 8MiB，未发送。请移除或缩小附件后重新点击发送；上传成功不代表符合发送限制。",
  image_input_unsupported: "当前模型不支持图片，或图片能力尚未通过验证，本次未发送。请移除待发送图片；已有图片的对话请恢复已验证的图片模型，或显式新建对话。",
  model_request_too_large: "本轮模型请求超过 4MiB 上限，本轮未完成图片分析。已接受的输入与附件绑定会保留，不会自动重发；请缩减图片后显式新建对话。",
  image_delivery_incomplete: "图片未完整提交给模型，本轮未完成图片分析。请只读刷新核对，或显式新建对话；不会自动忽略图片继续或重发。",
  attachment_not_ready: "附件尚未就绪。请等待安全检查完成，或移除后重新点击发送。",
  attachment_already_bound: "附件已绑定到之前的提交。请先刷新并核对，不会自动再次发送。",
}

export function dshErrorMessage(error: unknown): string | null {
  if (!error) return null
  if (!(error instanceof ApiError)) return "诊断请求失败，请只读刷新状态后核对。"
  return errorLabels[error.code] ?? ([401, 403, 404].includes(error.status)
    ? "会话或目标不存在、登录已失效或当前无权访问。"
    : "诊断请求未完成，请只读刷新状态后核对。")
}

export function dshImageDeliveryMessage(delivery: NonNullable<DshAnalysis["latest_submission"]>["image_delivery"]): string | null {
  if (!delivery) return null
  if (delivery.state === "complete") return "图片已完整投递给模型。"
  if (delivery.state === "pending") return "正在核对图片投递结果，已暂停新输入。请只读刷新；不会自动重发。"
  if (delivery.state === "failed") return ["model_request_too_large", "image_delivery_incomplete"].includes(delivery.error_code ?? "")
    ? errorLabels[delivery.error_code!]
    : "图片未完整提交给模型，本轮未完成图片分析。不会自动重发。"
  const reason = errorLabels[delivery.error_code ?? ""]
  return `图片投递完整性尚无法确认，本轮未完成图片分析。已暂停新输入，请只读刷新；不会自动重发。${reason ? ` ${reason}` : ""}`
}

const modelLabels = {unconfigured: "未配置", unverified: "待验证", activating: "正在激活", ready: "已就绪", unavailable: "不可用"}
const modelReasons: Record<string, string> = {
  not_configured: "尚未配置模型。", test_required: "当前配置需要管理员显式测试。",
  configuration_changed: "模型配置已变化，需要重新验证。", authentication_failed: "模型凭据验证失败。",
  rate_limited: "模型提供方请求受限。", timeout: "模型请求超时。",
  provider_unavailable: "模型提供方暂不可用。", provider_rejected: "模型提供方拒绝了当前配置。",
  invalid_response: "模型响应无效。", owner_unavailable: "模型配置服务暂不可用。",
}

type Resources = ResourceWorkspace["resource_targets"]

export function DshAnalysisPanel({sessionId, resources, resourceTypes}: {sessionId: string; resources: Resources; resourceTypes: readonly DisplayResourceType[]}) {
  const controller = useDshAnalysisController(sessionId)
  return <DshAnalysisView controller={controller} resources={resources} resourceTypes={resourceTypes} />
}

export function DshAnalysisView({controller, resources, resourceTypes = [], handoff, onOpenInvestigation = () => undefined}: {
  controller: DshController; resources: Resources; resourceTypes?: readonly DisplayResourceType[]; handoff?: DshHandoffController; onOpenInvestigation?: (incidentId: string) => void
}) {
  const {analysis, actions, history, trace, busy, refreshing, model} = controller
  const facts = useAcceptedToolFacts(chatFactSelections(analysis, history.events), !controller.error && !history.error)
  const modelStatus = model.status
  const modelReasonCodes = [...new Set([modelStatus?.verification.reason_code, modelStatus?.availability.reason_code].filter((code): code is string => Boolean(code)))]
  const [selectedTargetId, setSelectedTargetId] = useState("")
  const [content, setContent] = useState("分析该资源当前状态")
  const [confirmation, setConfirmation] = useState<{cursor: string; content: string} | null>(null)
  const targets = resources
  const selected = targets.find((resource) => resource.target_id === selectedTargetId)
  const target = analysis?.resource_target
  const displayTarget = target ?? selected
  const targetId = displayTarget?.target_id
  const isK8s = displayTarget?.resource_type === "k8s.deployment@1"
  const ready = Boolean(analysis && !busy && !refreshing && content.trim() && content.length <= 4000)
  const canStart = ready && controller.canStart && Boolean(targetId)
  const canContinue = ready && controller.canContinue
  const error = dshErrorMessage(controller.error)
  const inputError = dshErrorMessage(controller.inputError)
  const receipt = analysis?.latest_submission ?? controller.receipt

  return <div className="min-h-0 flex-1 space-y-5 overflow-y-auto p-4 md:px-6" aria-label="dsh 诊断">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <div className="flex flex-wrap items-center gap-2" role="status">
        <Badge variant="outline">dsh 原生分析</Badge>
        {analysis ? <span className="text-sm">{executionLabels[analysis.execution]}</span> : null}
        {controller.loading ? <span className="text-sm">正在读取诊断状态…</span> : null}
      </div>
      <Button type="button" size="sm" variant="outline" disabled={busy || refreshing} onClick={actions.refresh}>刷新状态与历史</Button>
    </div>
    <p className="text-xs text-muted-foreground">历史与状态刷新只读取数据。继续分析和重新取数均需手动确认；分析建议不会自动执行修改，修改仍需审批。</p>
    <section className="space-y-2 rounded-lg border p-4 text-sm" aria-label="诊断模型状态">
      <h3 className="font-medium">诊断模型</h3>
      <p>dsh 模型：{model.loading ? "正在读取状态…" : modelStatus ? modelLabels[modelStatus.runtime.state] : "状态暂不可读"}</p>
      {modelStatus ? <>
        <p className="break-all text-xs text-muted-foreground">当前配置版本：{modelStatus.configuration_revision ?? "尚未配置"}</p>
        <p className="break-all text-xs text-muted-foreground">dsh 当前激活版本：{modelStatus.runtime.active_model_revision ?? "尚未激活"}</p>
      </> : null}
      <p className="break-all text-xs text-muted-foreground">最近实际接受输入的模型版本：{analysis?.model_revision ?? (analysis?.execution === "not_started" ? "尚未接受输入" : "未记录；不以当前配置补填")}</p>
      {modelReasonCodes.map((code) => <p key={code} className="text-muted-foreground">{Object.hasOwn(modelReasons, code) ? modelReasons[code] : "模型状态暂不可用，请联系管理员核对。"}</p>)}
      {model.error ? <p role="alert" className="text-destructive">{dshErrorMessage(model.error)}</p> : null}
      {!model.ready ? <p role="status" className="text-muted-foreground">新输入暂不可用；已有历史与轨迹仍可查看。请手动刷新状态，或联系管理员核对现有模型设置。</p> : null}
    </section>
    {error ? <p role="alert" className="break-words text-sm text-destructive">{error}</p> : null}
    {controller.pollingPaused ? <p role="status" className="text-sm text-muted-foreground">本轮只读自动刷新已达上限，请点击刷新状态与历史。分析是否完成以服务端为准。</p> : null}
    {analysis ? <>
      <section className="space-y-3 rounded-lg border p-4" aria-label="读取范围与诊断输入">
        <h3 className="text-sm font-medium">{target ? "已冻结读取目标" : "选择读取目标"}</h3>
        {target ? <ResourceDisplay resource={target} resourceTypes={resourceTypes} /> : <>
          <Select value={selectedTargetId || null} onValueChange={(value) => setSelectedTargetId(value ?? "")} disabled={busy || analysis.execution !== "not_started"}>
            <SelectTrigger className="w-full" aria-label="诊断资源"><SelectValue placeholder="选择真实资源目标" /></SelectTrigger>
            <SelectContent>{targets.map((resource) => <SelectItem key={resource.target_id} value={resource.target_id}>{projectResourceDisplay(resource, resourceTypes).title}</SelectItem>)}</SelectContent>
          </Select>
          {!targets.length ? <p className="text-sm text-muted-foreground">当前没有可选择的真实资源目标。</p> : null}
        </>}
        {!target && selected ? <ResourceDisplay resource={selected} resourceTypes={resourceTypes} /> : null}
        {displayTarget ? <p className="break-words text-xs text-muted-foreground">{isK8s ? "读取副本数、版本和状态条件；不读取配置、环境变量或 Secret。" : "按已登记资源和工具范围进行分析。"}每次取数都会重新核验你的权限。</p> : null}
        <label className="grid gap-2 text-sm">诊断问题或继续说明
          <Textarea aria-label="诊断问题或继续说明" maxLength={4000} value={content} onChange={(event) => setContent(event.target.value)} disabled={busy} className="min-h-24" />
        </label>
        <div className="flex flex-wrap gap-2">
          {analysis.execution === "not_started" ? <Button type="button" disabled={!canStart} onClick={() => {
            if (canStart && targetId) void actions.submit({action: "start", idempotency_key: newClientId(), content: content.trim(), deployment_target_id: targetId, ...(isK8s ? {query_type: "k8s.deployment_status.v1" as const} : {})}).catch(() => undefined)
          }}>{isK8s ? "读取此 Deployment 状态并开始诊断" : "开始资源分析"}</Button> : <>
            <Button type="button" disabled={!canContinue} onClick={() => {
              if (canContinue && analysis.cursor) void actions.submit({action: "continue", idempotency_key: newClientId(), content: content.trim(), expected_cursor: analysis.cursor}).catch(() => undefined)
            }}>继续诊断（不重新取数）</Button>
            <Button type="button" variant="outline" disabled={!canContinue || !isK8s} onClick={() => {
              if (canContinue && isK8s && analysis.cursor) setConfirmation({cursor: analysis.cursor, content: content.trim()})
            }}>再次读取此 Deployment 状态并继续</Button>
          </>}
        </div>
        {analysis.execution === "interrupted" ? <p className="text-sm text-muted-foreground">分析已中断。读取历史不会恢复执行；点击继续才会沿用原会话与已有事实。</p> : null}
        {analysis.execution === "unknown" ? <p className="text-sm text-muted-foreground">执行状态尚不确定，已禁止新输入。请先只读刷新核对，禁止重放旧提交。</p> : null}
        {inputError ? <p role="alert" className="break-words text-sm text-destructive">{inputError}</p> : null}
        {receipt ? <p className="break-all text-xs text-muted-foreground">最近提交：{admissionLabels[receipt.admission]} · {receipt.input_id}{receipt.error_code ? ` · ${receipt.error_code}` : ""}</p> : null}
        {receipt ? <p className="break-all text-xs text-muted-foreground">该提交实际接受的模型版本：{receipt.model_revision ?? "未记录；不以当前配置补填"}</p> : null}
      </section>

      {analysis.result ? <section className="space-y-2 rounded-lg border p-4" aria-label="原生分析结果">
        <h3 className="text-sm font-medium">原生分析结果</h3>
        <p className="whitespace-pre-wrap break-words text-sm">{analysis.result.text}</p>
        {analysis.result.fact_refs.length ? <><FactCards facts={facts.facts} ids={analysis.result.fact_refs} context={analysis.result.fact_context} currentInputId={analysis.latest_submission?.input_id} loading={facts.loading} error={facts.error} /><FactReadControls state={facts} /></> : null}
      </section> : null}

      <section className="space-y-3" aria-label="原生事件历史">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h3 className="text-sm font-medium">原生事件历史</h3>
          <Button type="button" size="sm" variant="outline" disabled={!analysis.cursor || analysis.execution === "not_started"} onClick={() => actions.showTrace(null)}>查看最近轨迹</Button>
        </div>
        {history.loading ? <p role="status" className="text-sm">正在读取原生历史…</p> : null}
        {history.error ? <p role="alert" className="text-sm text-destructive">{dshErrorMessage(history.error)}</p> : null}
        {!history.loading && !history.error && !history.events.length ? <p className="text-sm text-muted-foreground">尚无可展示事件。</p> : null}
        <ol className="space-y-2">{history.events.map((event) => <li key={event.seq} className="space-y-1 rounded-lg border p-3">
          <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground"><Badge variant="outline">{eventLabels[event.type] ?? "事件"}</Badge><span>#{event.seq}</span><time dateTime={event.time}>{event.time}</time>{event.display.tool_name ? <span className="break-all">{event.display.tool_name}</span> : null}</div>
          <p className="whitespace-pre-wrap break-words text-sm">{event.display.summary}</p>
          {event.display.text ? <details><summary className="cursor-pointer text-xs focus-visible:ring-2 focus-visible:ring-ring">查看事件文本</summary><p className="mt-2 whitespace-pre-wrap break-words text-sm">{event.display.text}</p></details> : null}
          {event.display.fact_refs?.length ? <FactCards facts={facts.facts} ids={event.display.fact_refs} context={event.fact_context} currentInputId={analysis?.latest_submission?.input_id} loading={facts.loading} error={facts.error} /> : null}
          {handoff ? <DshHandoffSelection event={event} controller={handoff} /> : null}
          <Button type="button" size="sm" variant="ghost" onClick={() => actions.showTrace(event.seq)} aria-label={`查看事件 ${event.seq} 的轨迹`}>查看此事件轨迹</Button>
        </li>)}</ol>
        {!analysis.result?.fact_refs.length && history.events.some((event) => event.display.fact_refs?.length) ? <FactReadControls state={facts} /> : null}
        {history.hasMore ? <div className="space-y-2"><p className="text-xs text-muted-foreground">还有更多历史，当前展示并非完整记录。</p><Button type="button" variant="outline" disabled={history.fetching || !history.canLoadMore} onClick={actions.loadMore}>加载更多历史</Button></div> : null}
      </section>

      {handoff ? <DshHandoffBar controller={handoff} resources={resources} resourceTypes={resourceTypes} onOpenInvestigation={onOpenInvestigation} /> : null}
      {trace.open ? <section className="space-y-3 rounded-lg border p-4" aria-label="原生调用轨迹">
        <div className="flex flex-wrap items-center justify-between gap-2"><h3 className="text-sm font-medium">原生调用轨迹{typeof trace.eventSeq === "number" ? ` · 事件 #${trace.eventSeq}` : " · 最近事件"}</h3><Button type="button" size="sm" variant="ghost" onClick={actions.closeTrace}>关闭轨迹</Button></div>
        {trace.loading ? <p role="status" className="text-sm">正在读取原生轨迹…</p> : null}
        {trace.error ? <p role="alert" className="text-sm text-destructive">{dshErrorMessage(trace.error)}</p> : null}
        {trace.data ? <><ol className="space-y-2">{trace.data.nodes.map((node) => <li key={node.seq} className="space-y-1 border-l-2 pl-3 text-sm"><p className="break-words text-xs text-muted-foreground">#{node.seq} · {eventLabels[node.kind] ?? "事件"}{node.parent_seq !== null ? ` · 父事件 #${node.parent_seq}` : ""}{node.tool_name ? ` · ${node.tool_name}` : ""}</p><p className="whitespace-pre-wrap break-words">{node.summary}</p></li>)}</ol>{!trace.data.nodes.length ? <p className="text-sm text-muted-foreground">此范围暂无轨迹。</p> : null}{trace.data.has_more ? <p className="text-xs text-muted-foreground">轨迹有省略，仅展示有界范围；可从历史中的具体事件查询关联。</p> : null}</> : null}
      </section> : null}
    </> : null}
    <Dialog open={Boolean(confirmation)} onOpenChange={(open) => { if (!open) setConfirmation(null) }}>
      <DialogContent><DialogHeader><DialogTitle>确认重新读取 Deployment 状态</DialogTitle><DialogDescription>系统将按你的当前权限重新查询同一冻结目标，再把新事实交给 dsh。模型建议本身不会触发取数。</DialogDescription></DialogHeader>
        {displayTarget ? <ResourceDisplay resource={displayTarget} resourceTypes={resourceTypes} /> : null}
        <p className="text-sm">只读取此 Deployment 的副本数、版本和状态条件，不读取环境变量或 Secret；取数前会重新核验你的权限。</p>
        {confirmation && analysis?.cursor !== confirmation.cursor ? <p role="alert" className="text-sm text-destructive">进度已变化，请关闭并重新核对。</p> : null}
        <DialogFooter><DialogClose render={<Button type="button" variant="outline" />}>取消</DialogClose><Button type="button" disabled={!canContinue || analysis?.cursor !== confirmation?.cursor} onClick={() => {
          if (!confirmation || !canContinue) return
          const approved = confirmation
          setConfirmation(null)
          void actions.submit({action: "confirm_query", idempotency_key: newClientId(), content: approved.content, expected_cursor: approved.cursor, query_type: "k8s.deployment_status.v1"}).catch(() => undefined)
        }}>确认读取并继续</Button></DialogFooter>
      </DialogContent>
    </Dialog>
  </div>
}
