import { useEffect, useState } from "react"
import { ArrowRight, X } from "lucide-react"

import type { ChatHandoff, ChatHandoffTarget } from "@/chat/chat-client"
import type { DshEvent } from "@/chat/dsh-client"
import type { DshHandoffController } from "@/chat/dsh-handoff"
import { Button } from "@/components/ui/button"
import { Checkbox } from "@/components/ui/checkbox"
import { Dialog, DialogClose, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { Textarea } from "@/components/ui/textarea"
import { projectResourceDisplay, type DisplayResourceType } from "@/resources/resource-display"
import type { ResourceWorkspace } from "@/resources/resource-client"

export function HandoffSuccessContent({handoff, onOpenInvestigation = () => undefined}: {
  handoff: ChatHandoff
  onOpenInvestigation?: (incidentId: string) => void
}) {
  return <>
    <DialogHeader>
      <DialogTitle>已转交事件调查</DialogTitle>
      <DialogDescription>{handoff.idempotent ? "重复请求已安全返回相同结果。" : "选定内容已作为 Human Input 复制到事件调查。"}</DialogDescription>
    </DialogHeader>
    <div className="grid gap-2 rounded-md border p-3 text-sm">
      <p className="break-all">Incident：{handoff.incident_id}</p>
      <p className="break-all">Investigation：{handoff.investigation_id}</p>
      <p className="text-muted-foreground">这些材料不会自动成为 Evidence、Approval 或执行授权。</p>
      {"execution_policy" in handoff && handoff.execution_policy === "human_input_only" ? <p>此次转交不会启动模型或查询资源。{handoff.target_type === "user_created_incident" ? "新事件正在等待显式开始分析。附件已保留，不会自动送入模型。" : ""}</p> : null}
    </div>
    <DialogFooter>
      <DialogClose render={<Button type="button" variant="outline" />}>留在 AI 对话</DialogClose>
      <Button type="button" onClick={() => onOpenInvestigation(handoff.incident_id)}><ArrowRight />进入事件调查</Button>
    </DialogFooter>
  </>
}

export function DshHandoffSelection({event, controller}: {
  event: DshEvent; controller: Pick<DshHandoffController, "available" | "busy" | "refs" | "selected" | "toggle">
}) {
  if (event.type !== "input" && event.type !== "answer") return null
  if (!controller.available || !event.handoff) return <p className="mt-2 text-xs text-muted-foreground">此内容当前不可转交</p>
  const checked = controller.selected(event)
  return <label className="mt-2 inline-flex cursor-pointer items-center gap-2 rounded p-1 text-xs focus-within:ring-2 focus-within:ring-ring">
    <Checkbox aria-label={`选择${event.handoff.role === "user" ? "用户输入" : "回答"} #${event.seq} 用于转交`}
      checked={checked} disabled={controller.busy || (!checked && controller.refs.length >= 20)}
      onCheckedChange={(value) => controller.toggle(event, value === true)} />
    作为 Human Input 转交
  </label>
}

export function handoffResourceScope(resource: ResourceWorkspace["resource_targets"][number]) {
  return resource.resource_type === "k8s.deployment@1" && resource.identity.cluster_id
    ? {cluster_id: resource.identity.cluster_id, deployment_target_id: resource.target_id} : null
}

export function DshHandoffBar({controller, resources, resourceTypes = [], onOpenInvestigation}: {
  controller: DshHandoffController
  resources: ResourceWorkspace["resource_targets"]
  resourceTypes?: readonly DisplayResourceType[]
  onOpenInvestigation: (incidentId: string) => void
}) {
  const [type, setType] = useState<ChatHandoffTarget["type"]>("existing_incident")
  const [incidentId, setIncidentId] = useState("")
  const [resourceId, setResourceId] = useState("")
  const [summary, setSummary] = useState("")
  const targets = resources.filter((item) => handoffResourceScope(item) !== null)
  const resource = targets.find((item) => item.target_id === resourceId)
  const scope = resource ? handoffResourceScope(resource) : null
  const incident = controller.incidents.find((item) => item.id === incidentId)
  const canSubmit = controller.ready && (type === "existing_incident" ? Boolean(incident) && !controller.targetsLoading
    : Boolean(summary.trim() && summary.length <= 2000 && scope))
  useEffect(() => {
    setIncidentId(""); setResourceId(""); setSummary(""); setType("existing_incident")
  }, [controller.sessionId, controller.available])

  function submit() {
    if (!canSubmit) return
    const target: ChatHandoffTarget = type === "existing_incident" ? {type, incident_id: incidentId} : {
      type, problem_summary: summary.trim(), scope: scope!,
    }
    void controller.submit(target)
  }
  return <>
    {controller.error && !controller.open ? <p role="alert" className="break-words text-sm text-destructive">{controller.error}</p> : null}
    {controller.refs.length ? <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border bg-background p-3" aria-label="已选择的原生内容">
      <p className="text-sm">已选择 {controller.refs.length} 条内容和 {controller.attachments.length} 个附件（最多 20 条）</p>
      <div className="flex items-center gap-1">
        <Button type="button" variant="ghost" size="icon-sm" aria-label="取消原生内容选择" disabled={controller.busy} onClick={controller.clear}><X /></Button>
        <Button type="button" size="sm" disabled={controller.busy} onClick={() => controller.setOpen(true)}>转交事件调查</Button>
      </div>
    </div> : null}
    <Dialog open={controller.open && controller.available} onOpenChange={controller.setOpen}>
      <DialogContent className="max-h-[90dvh] max-w-xl overflow-y-auto">
        <DialogHeader><DialogTitle>转交事件调查</DialogTitle><DialogDescription>仅复制选中的已完成内容作为 Human Input。对话内容和附件不会成为 Evidence、Approval 或执行授权；转交不会启动分析或查询资源。</DialogDescription></DialogHeader>
        <div className="grid min-w-0 gap-4">
          <label className="grid gap-2 text-sm">转交方式
            <Select value={type} onValueChange={(value) => { if (value) setType(value as typeof type) }} disabled={controller.busy}>
              <SelectTrigger aria-label="原生内容转交目标类型" className="w-full"><SelectValue>{type === "existing_incident" ? "已有 Incident" : "用户创建事件"}</SelectValue></SelectTrigger>
              <SelectContent><SelectItem value="existing_incident">已有 Incident</SelectItem><SelectItem value="user_created_incident">用户创建事件</SelectItem></SelectContent>
            </Select>
          </label>
          {type === "existing_incident" ? <label className="grid gap-2 text-sm">目标 Incident
            <Select value={incidentId || null} onValueChange={(value) => setIncidentId(value ?? "")} disabled={controller.busy || controller.targetsLoading}>
              <SelectTrigger aria-label="原生内容目标事件" className="w-full"><SelectValue>{incident?.title ?? "请选择 Incident"}</SelectValue></SelectTrigger>
              <SelectContent>{controller.incidents.map((item) => <SelectItem key={item.id} value={item.id}>{item.title}</SelectItem>)}</SelectContent>
            </Select>
            {!controller.targetsLoading && !controller.incidents.length ? <span>当前没有可访问的 Incident，可选择创建有真实资源范围的事件。</span> : null}
          </label> : <>
            <label className="grid gap-2 text-sm">真实资源
              <Select value={resourceId || null} onValueChange={(value) => setResourceId(value ?? "")} disabled={controller.busy}>
                <SelectTrigger aria-label="新事件真实资源" className="w-full"><SelectValue>{resource ? projectResourceDisplay(resource, resourceTypes).title : "请选择真实资源"}</SelectValue></SelectTrigger>
                <SelectContent>{targets.map((item) => <SelectItem key={item.target_id} value={item.target_id}>{projectResourceDisplay(item, resourceTypes).title}</SelectItem>)}</SelectContent>
              </Select>
            </label>
            <label className="grid gap-2 text-sm">问题摘要<Textarea aria-label="新事件问题摘要" maxLength={2000} value={summary} disabled={controller.busy} onChange={(event) => setSummary(event.target.value)} placeholder="描述需要正式调查的问题" /></label>
            <p className="text-xs text-muted-foreground">新事件将等待你在调查页显式开始分析。已保留的附件不会自动送入模型。</p>
          </>}
          <section className="min-w-0 space-y-2 rounded-lg border p-3 text-sm" aria-label="核对原生转交内容">
            <h3 className="font-medium">核对转交内容</h3>
            <ol className="max-h-52 space-y-3 overflow-y-auto">{controller.selectedEvents.map((event) => <li key={event.seq}>
              <p className="text-xs text-muted-foreground">{event.handoff?.role === "user" ? "用户输入" : "回答"} #{event.seq}</p>
              <p className="whitespace-pre-wrap break-words">{event.display.text ?? event.display.summary}</p>
            </li>)}</ol>
            <p>随所选用户输入保留的附件：{controller.attachments.length} 个</p>
            <ul className="space-y-1">{controller.attachments.map((item) => <li key={item.id} className="break-words">{item.filename} · {item.status === "ready" ? "已就绪" : "尚未就绪，不能确认"}</li>)}</ul>
            <p className="break-words">目标：{type === "existing_incident" ? incident?.title ?? "尚未选择" : summary.trim() || "尚未填写摘要"}</p>
          </section>
          {controller.error ? <p role="alert" className="break-words text-sm text-destructive">{controller.error}</p> : null}
        </div>
        <DialogFooter><DialogClose render={<Button type="button" variant="outline" disabled={controller.busy} />}>取消</DialogClose><Button type="button" disabled={!canSubmit} onClick={submit}>{controller.busy ? "正在转交…" : "确认转交"}</Button></DialogFooter>
      </DialogContent>
    </Dialog>
    <Dialog open={Boolean(controller.result)} onOpenChange={(open) => { if (!open) controller.dismiss() }}>
      {controller.result ? <DialogContent><HandoffSuccessContent handoff={controller.result} onOpenInvestigation={onOpenInvestigation} /></DialogContent> : null}
    </Dialog>
  </>
}
