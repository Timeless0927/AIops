import { FactCards } from "@/resources/fact-display"
import { chatFactSelections, FactReadControls, useAcceptedToolFacts } from "@/resources/tool-facts"
import { MessagePrimitive, type ThreadMessage } from "@assistant-ui/react"

import { dshErrorMessage, dshImageDeliveryMessage } from "@/chat/dsh-analysis"
import { DshHandoffSelection } from "@/chat/chat-handoff"
import type { DshHandoffController } from "@/chat/dsh-handoff"
import type { DshController } from "@/chat/dsh-controller"
import { Button } from "@/components/ui/button"

const executionLabels = {not_started: "尚未开始", running: "正在回答", completed: "已完成", interrupted: "已中断", failed: "回答失败", unknown: "状态待核对"}
const admissionLabels = {reserved: "提交处理中", submitted: "已接受", rejected: "已拒绝", uncertain: "提交结果待核对"}

export function DshConversationStatus({controller}: {controller: DshController}) {
  const {analysis, history, trace, actions} = controller
  const facts = useAcceptedToolFacts(chatFactSelections(analysis, history.events), !controller.error && !history.error)
  const receipt = analysis?.latest_submission ?? controller.receipt
  const delivery = receipt?.image_delivery
  const deliveryMessage = dshImageDeliveryMessage(delivery)
  const error = dshErrorMessage(controller.error ?? controller.inputError ?? history.error)
  return <section className="space-y-2 border-y px-4 py-3 text-xs" aria-label="对话状态">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <p role="status">{controller.loading ? "正在读取对话…" : analysis ? delivery && delivery.state !== "complete" ? {pending: "图片投递待核对", failed: "本轮未完成图片分析", unknown: "图片投递状态待核对"}[delivery.state] : executionLabels[analysis.execution] : "对话暂不可读"}</p>
      <Button type="button" size="sm" variant="ghost" onClick={() => { void actions.refresh() }} disabled={controller.busy || controller.refreshing}>刷新状态与历史</Button>
    </div>
    <p className="text-muted-foreground">上传后请点击发送。上传、刷新和查看历史不会开始回答，也不会查询实时环境。</p>
    {!controller.model.ready ? <p role="status" className="text-muted-foreground">模型暂未就绪，不能发送新消息；已有历史仍可查看。</p> : null}
    {analysis?.execution === "interrupted" ? <p role="status">本轮已中断。输入新消息并点击发送才会继续，不会自动恢复。</p> : null}
    {analysis?.execution === "unknown" || receipt?.admission === "reserved" || receipt?.admission === "uncertain" ? <p role="status">提交结果尚待核对，已暂停新输入。请只读刷新；不会自动重发。</p> : null}
    {controller.pollingPaused ? <p role="status">本轮自动刷新已暂停，请手动刷新核对。</p> : null}
    {deliveryMessage ? <p role={delivery?.state === "failed" || delivery?.state === "unknown" ? "alert" : "status"}>{deliveryMessage}</p> : null}
    {error ? <p role="alert" className="break-words text-destructive">{error}</p> : null}
    {receipt ? <p className="break-all text-muted-foreground">最近提交：{admissionLabels[receipt.admission]} · {receipt.input_id}</p> : null}
    <details className="text-muted-foreground"><summary className="cursor-pointer focus-visible:ring-2 focus-visible:ring-ring">分析详情</summary>
      <p className="mt-2 break-all">最近实际接受输入的模型版本：{analysis?.model_revision ?? "尚未记录"}</p>
      {analysis?.result?.fact_refs.length ? <FactCards facts={facts.facts} ids={analysis.result.fact_refs} context={analysis.result.fact_context} currentInputId={analysis.latest_submission?.input_id} loading={facts.loading} error={facts.error} /> : null}
      {history.events.filter((event) => event.display.fact_refs?.length).map((event) => <div key={event.seq} className="min-w-0 space-y-2"><p>事件 #{event.seq} 的事实引用</p><FactCards facts={facts.facts} ids={event.display.fact_refs ?? []} context={event.fact_context} currentInputId={analysis?.latest_submission?.input_id} loading={facts.loading} error={facts.error} /></div>)}
      {analysis?.result?.fact_refs.length || history.events.some((event) => event.display.fact_refs?.length) ? <FactReadControls state={facts} /> : null}
      {history.loading ? <p role="status">正在读取历史…</p> : null}
      {history.hasMore ? <><p className="mt-2">还有更多历史，当前展示并非完整记录。</p><Button type="button" size="sm" variant="outline" disabled={history.fetching || !history.canLoadMore} onClick={actions.loadMore}>加载更多历史</Button></> : null}
      <ol className="mt-2 space-y-2">{history.events.filter((event) => event.type !== "input" && event.type !== "answer").map((event) => <li key={event.seq} className="break-words">{event.display.summary}<Button type="button" size="sm" variant="ghost" onClick={() => actions.showTrace(event.seq)}>查看事件 {event.seq} 的轨迹</Button></li>)}</ol>
      <Button type="button" size="sm" variant="ghost" disabled={!analysis?.cursor} onClick={() => actions.showTrace(null)}>查看最近轨迹</Button>
      {trace.open ? <div aria-label="原生调用轨迹" className="space-y-2 border-t pt-2">
        <Button type="button" size="sm" variant="ghost" onClick={actions.closeTrace}>关闭轨迹</Button>
        {trace.loading ? <p role="status">正在读取轨迹…</p> : null}
        {trace.error ? <p role="alert">{dshErrorMessage(trace.error)}</p> : null}
        <ol className="space-y-2">{trace.data?.nodes.map((node) => <li key={node.seq} className="whitespace-pre-wrap break-words">#{node.seq} · {node.summary}</li>)}</ol>
        {trace.data?.has_more ? <p>轨迹有省略，可从具体事件继续查看。</p> : null}
      </div> : null}
    </details>
  </section>
}

export function DshConversationMessage({message, handoff}: {message: ThreadMessage; handoff?: DshHandoffController}) {
  const native = message.metadata.custom.native as {seq?: number} | undefined
  const event = handoff?.events.find((item) => item.seq === native?.seq)
  return <MessagePrimitive.Root asChild><article data-role={message.role} className="mx-auto w-full max-w-[44rem] px-2">
    <div className={message.role === "user" ? "ml-auto w-fit max-w-[85%] rounded-xl bg-muted px-4 py-2" : "px-2 leading-relaxed"}>
      <div className="whitespace-pre-wrap break-words text-sm leading-relaxed"><MessagePrimitive.Parts /></div>
      {event && handoff ? <DshHandoffSelection event={event} controller={handoff} /> : null}
    </div>
  </article></MessagePrimitive.Root>
}
