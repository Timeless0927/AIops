import { useEffect, useRef, useState } from "react"
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"

import { ApiError, newClientId } from "@/api/transport"
import { getActor } from "@/auth/auth-client"
import { listChatAttachments, type ChatAttachment, type ChatHandoffTarget } from "@/chat/chat-client"
import { createDshChatHandoff, type DshEvent, type DshHandoffRef } from "@/chat/dsh-client"
import type { DshController } from "@/chat/dsh-controller"
import { listIncidents } from "@/incidents/incident-client"

const sameRef = (a: DshHandoffRef, b: DshHandoffRef) => a.seq === b.seq && a.input_id === b.input_id && a.role === b.role
const denied = (error: unknown) => error instanceof ApiError && [401, 403, 404].includes(error.status)

export function selectedDshEvents(events: DshEvent[], selection: DshHandoffRef[]) {
  const result = new Map<number, DshEvent>()
  for (const event of events) {
    if ((event.type === "input" || event.type === "answer") && event.handoff
      && selection.some((ref) => sameRef(ref, event.handoff!))) result.set(event.seq, event)
  }
  return [...result.values()].sort((a, b) => a.seq - b.seq)
}

export function selectedDshAttachments(sessionId: string, selection: DshHandoffRef[], attachments: ChatAttachment[]) {
  const inputs = new Set(selection.filter((ref) => ref.role === "user").map((ref) => ref.input_id))
  return [...new Map(attachments.filter((item) => item.session_id === sessionId && item.input_id && inputs.has(item.input_id))
    .map((item) => [item.id, item])).values()]
}

const errors: Record<string, string> = {
  forbidden: "当前无权转交事件调查，请刷新并核对权限。",
  unauthorized: "登录已失效，请重新登录后明确选择转交内容。",
  csrf_required: "会话校验已失效，请刷新后重新确认。",
  chat_not_found: "来源对话不存在、已过期或无权访问。",
  chat_message_not_found: "所选原生内容不存在或不可访问，请刷新历史重新选择。",
  handoff_target_not_found: "目标 Incident 不存在或无权访问。",
  handoff_source_not_completed: "所选回合尚未完整完成或无法核实，请刷新历史重新选择。",
  image_delivery_incomplete: "所选回合的图片投递不完整，不能转交。",
  investigation_terminal: "目标 Investigation 已结束，不能接收 Human Input。",
  resource_not_bound: "所选资源未绑定到有效 Service，不能创建事件。",
  scope_changed: "资源绑定已变化，请重新选择真实资源。",
  chat_scope_changed: "来源范围已变化，请刷新历史并核对目标。",
  attachment_not_ready: "所选用户输入的附件尚未就绪或已不可保留，请刷新核对。",
  idempotency_conflict: "此转交请求与已有回执冲突，请核对原目标与选择。",
  handoff_too_large: "所选内容超过转交大小限制，请减少选择后重新确认。",
  history_capacity_exceeded: "历史超过当前可读取范围，无法核实此次转交。",
  history_unavailable: "历史暂不可读，请只读刷新核对后重试。",
  runtime_unavailable: "历史服务暂不可用，请稍后重试同一转交。",
  invalid_runtime_response: "无法验证所选内容来源，本次未完成转交。",
  invalid_handoff: "转交选择无效，请核对后重新选择。",
  engine_mismatch: "所选内容与对话引擎不符，请刷新历史。",
}

export function dshHandoffError(error: unknown) {
  if (!error) return null
  return error instanceof ApiError ? errors[error.code] ?? "转交未完成，请核对状态；系统不会自动重试。"
    : "未能确认转交结果。可重试同一选择与目标，系统不会自动提交。"
}

export function useDshHandoff(sessionId: string, enabled: boolean, dsh: DshController) {
  const client = useQueryClient()
  const [selection, setSelection] = useState<DshHandoffRef[]>([])
  const [open, setOpen] = useState(false)
  const activeSession = useRef(sessionId)
  activeSession.current = sessionId
  const inFlight = useRef<{sourceId: string} | null>(null)
  const intent = useRef<{fingerprint: string; key: string} | null>(null)
  const actor = useQuery({queryKey: ["actor"], queryFn: getActor, enabled, retry: false})
  const attachments = useQuery({
    queryKey: ["chat-attachments", sessionId], queryFn: () => listChatAttachments(sessionId),
    enabled: enabled && Boolean(dsh.analysis), retry: false, refetchOnWindowFocus: false,
  })
  const mutation = useMutation({
    mutationKey: ["dsh-handoff", sessionId],
    mutationFn: ({sourceId, refs, target, key}: {sourceId: string; refs: DshHandoffRef[]; target: ChatHandoffTarget; key: string}) => createDshChatHandoff(sourceId, refs, target, key),
    retry: false,
    onSuccess: (_result, variables) => {
      if (activeSession.current !== variables.sourceId) return
      setSelection([])
      setOpen(false)
      intent.current = null
      void client.invalidateQueries({queryKey: ["incidents"]})
      void client.invalidateQueries({queryKey: ["chat-session", sessionId]})
    },
  })
  const currentMutation = mutation.variables?.sourceId === sessionId
  const mutationError = currentMutation ? mutation.error : null
  const available = enabled && Boolean(dsh.analysis?.chat_session_id === sessionId) && !actor.isError
    && Boolean(actor.data?.capabilities.includes("manage_investigation"))
    && !dsh.error && !dsh.history.error && !denied(mutationError) && !denied(attachments.error)
  const events = available ? dsh.history.events : []
  const selectedEvents = selectedDshEvents(events, selection)
  // Always submit the current authorized history descriptor, never a display ID or copied text.
  const refs = selectedEvents.map((event) => event.handoff!)
  const selectedAttachments = selectedDshAttachments(sessionId, refs, !attachments.isError ? attachments.data ?? [] : [])
  const incidents = useQuery({queryKey: ["incidents"], queryFn: listIncidents, enabled: available && open, retry: false})
  const busy = currentMutation && mutation.isPending
  const ready = available && refs.length > 0 && refs.length <= 20 && !busy
    && !dsh.history.fetching && !attachments.isFetching && !attachments.isError
    && selectedAttachments.every((item) => item.status === "ready")

  useEffect(() => {
    setSelection([])
    setOpen(false)
    intent.current = null
    mutation.reset()
  }, [sessionId])
  useEffect(() => {
    if (!available) { setSelection([]); setOpen(false) }
  }, [available])
  useEffect(() => {
    if (dsh.history.fetching || dsh.history.loading) return
    setSelection((current) => {
      const valid = selectedDshEvents(events, current).map((event) => event.handoff!)
      return valid.length === current.length && valid.every((ref, index) => sameRef(ref, current[index])) ? current : valid
    })
  }, [events, dsh.history.fetching, dsh.history.loading])

  return {
    sessionId, available, events: enabled && dsh.analysis ? dsh.history.events : [], selectedEvents, refs, attachments: selectedAttachments,
    incidents: incidents.isError ? [] : incidents.data ?? [],
    targetsLoading: incidents.isFetching,
    error: dshHandoffError(mutationError ?? attachments.error ?? incidents.error),
    busy, ready, open,
    result: available && currentMutation && mutation.data?.chat_session_id === sessionId ? mutation.data : null,
    selected: (event: DshEvent) => refs.some((ref) => event.handoff && sameRef(ref, event.handoff)),
    toggle: (event: DshEvent, checked: boolean) => {
      if (!available || busy || !event.handoff || !events.includes(event) || !["input", "answer"].includes(event.type)) return
      const ref = event.handoff
      setSelection(checked ? refs.length < 20 ? [...refs.filter((item) => item.seq !== ref.seq), ref] : refs : refs.filter((item) => item.seq !== ref.seq))
    },
    clear: () => { if (!busy) { setSelection([]); setOpen(false) } },
    setOpen: (value: boolean) => { if (!busy) setOpen(value && available && refs.length > 0) },
    dismiss: () => mutation.reset(),
    submit: async (target: ChatHandoffTarget) => {
      if (!ready || inFlight.current?.sourceId === sessionId || new Set(refs.map((ref) => ref.seq)).size !== refs.length) return
      const fingerprint = JSON.stringify({sessionId, refs, target})
      if (intent.current?.fingerprint !== fingerprint) intent.current = {fingerprint, key: newClientId()}
      const flight = {sourceId: sessionId}
      inFlight.current = flight
      try { await mutation.mutateAsync({sourceId: sessionId, refs, target, key: intent.current.key}) } catch {
        // The visible error keeps the same intent/key available for an explicit retry.
      } finally { if (inFlight.current === flight) inFlight.current = null }
    },
  }
}

export type DshHandoffController = ReturnType<typeof useDshHandoff>
