import { useRef, useState } from "react"

import { ApiError, newClientId } from "@/api/transport"
import { reauthenticate } from "@/auth/auth-client"
import { Button } from "@/components/ui/button"
import { Checkbox } from "@/components/ui/checkbox"
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { Field, FieldLabel } from "@/components/ui/field"
import { Input } from "@/components/ui/input"
import { Textarea } from "@/components/ui/textarea"
import { resolveUserIncident, type ManualResolutionRequest, type Workbench } from "@/incidents/incident-client"

// Call from the Incident page scope so read-error views cannot discard an unknown command.
export function useManualResolution(incidentId: string, workbench: Workbench | undefined, refresh: () => Promise<unknown>) {
  const incident = workbench?.incident
  const eligible = incident?.status === "active" && incident.origin === "user" && incident.signal_count === 0 && workbench?.alert_signals.length === 0
  const [open, setOpen] = useState(false)
  const [reason, setReason] = useState("")
  const [refs, setRefs] = useState<string[]>([])
  const [submitted, setSubmitted] = useState<ManualResolutionRequest | null>(null)
  const [pending, setPending] = useState(false)
  const inFlight = useRef(false)
  const [needsAuth, setNeedsAuth] = useState(false)
  const [password, setPassword] = useState("")
  const [rejected, setRejected] = useState(false)
  const [message, setMessage] = useState("")
  const [completed, setCompleted] = useState(false)
  const availableRefs = [...new Set(workbench?.evidence_steps.flatMap((step) => [step.id, ...step.evidence_references]) ?? [])]
  const refreshState = async () => {
    try { await refresh(); return true }
    catch { setMessage("无法刷新当前状态，请显式刷新后再继续。"); return false }
  }
  const submit = async () => {
    if (inFlight.current || rejected || completed || needsAuth || (!submitted && (!eligible || !reason.trim()))) return
    const body = submitted ?? (incident ? {reason: reason.trim(), expected_revision: incident.revision, idempotency_key: newClientId(), evidence_refs: [...refs]} : null)
    if (!body) return
    setSubmitted(body)
    inFlight.current = true
    setPending(true)
    setMessage("")
    try {
      // Bound the wait; an aborted response can still have committed at Gateway.
      await resolveUserIncident(incidentId, body, AbortSignal.timeout(30_000))
      setCompleted(true)
      setMessage("人工解决结果已确认。正在刷新当前事件和报告状态。")
      await refreshState()
    } catch (error) {
      if (error instanceof ApiError && error.code === "fresh_auth_required") {
        setNeedsAuth(true)
        setMessage("需要五分钟内的重新认证。认证后请显式重取原请求结果。")
      } else if (error instanceof ApiError && error.status === 403) {
        setRejected(true)
        setMessage(error.code === "csrf_required" ? "安全校验未通过，请刷新当前状态。" : "当前用户无精确目标的人工解决权限；平台管理员或 SRE 身份不隐含此权限。")
      } else if (error instanceof ApiError && error.status === 409) {
        setRejected(true)
        if (await refreshState()) setMessage("人工解决冲突：版本、状态、信号或执行阻塞可能已变化，已刷新当前状态。请核对后重新填写。")
      } else if (error instanceof ApiError && error.status < 500) {
        setRejected(true)
        setMessage(error.status === 401 ? "当前会话已失效，请重新登录后核对当前状态。" : "请求被拒绝，请刷新并核对已有事实与输入。")
      } else {
        setMessage("结果尚不确定（请求超时或服务不可用）。已保留原请求；请重取原请求结果，将使用相同 key、原因、引用及版本，不创建新命令。")
      }
    } finally {
      inFlight.current = false
      setPending(false)
    }
  }
  const authenticate = async () => {
    if (inFlight.current || !password) return
    inFlight.current = true
    setPending(true)
    try {
      await reauthenticate(password)
      setNeedsAuth(false)
      setMessage("重新认证完成，请显式重取原请求结果；权限仍由后端校验。")
    } catch { setMessage("重新认证失败，请核对当前密码。尚未重发人工解决请求。") }
    finally { setPassword(""); inFlight.current = false; setPending(false) }
  }
  if (!workbench || (!eligible && !submitted)) return null
  return <section className="grid gap-3 border-t p-4" aria-label="人工解决事件">
    <p className="text-xs text-muted-foreground">仅适用于无告警信号的用户事件。需真实用户、近期认证及覆盖当前精确目标的 KubernetesChangeAuthority，由后端终判；入口不代表已获授权。解决不会终止在途调查或启动 Kubernetes 变更。</p>
    <Button variant="outline" onClick={() => setOpen(true)}>{submitted ? "查看人工解决请求" : "人工确认解决"}</Button>
    <Dialog open={open} onOpenChange={(next) => { if (!pending) { setOpen(next); setPassword("") } }}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>人工确认解决</DialogTitle>
          <DialogDescription>确认业务问题已解决。原因与已有事实引用将作为冻结依据；不认证 AI 结论，不终止调查。</DialogDescription>
        </DialogHeader>
        <form className="grid min-w-0 gap-4" onSubmit={(event) => { event.preventDefault(); void (needsAuth ? authenticate() : submit()) }}>
          <Field>
            <FieldLabel htmlFor="manual-resolution-reason">解决原因（必填）</FieldLabel>
            <Textarea id="manual-resolution-reason" required maxLength={2000} rows={4} value={submitted?.reason ?? reason}
              readOnly={Boolean(submitted)} onChange={(event) => setReason(event.target.value)} />
          </Field>
          <fieldset disabled={Boolean(submitted)} className="grid min-w-0 gap-2">
            <legend className="mb-2 text-sm font-medium">引用本事件已有事实（可选）</legend>
            {(submitted?.evidence_refs ?? availableRefs).map((ref) => <label key={ref} className="flex min-w-0 items-start gap-2 text-xs">
              <Checkbox className="mt-0.5" disabled={Boolean(submitted)} checked={(submitted?.evidence_refs ?? refs).includes(ref)}
                onCheckedChange={(checked) => setRefs((current) => checked ? [...current, ref] : current.filter((value) => value !== ref))} />
              <span className="break-all">{ref}</span>
            </label>)}
            {submitted && !submitted.evidence_refs?.length ? <p className="text-xs text-muted-foreground">未选择引用。</p>
              : !availableRefs.length ? <p className="text-xs text-muted-foreground">暂无可选事实；无需新增调查或取证。</p> : null}
          </fieldset>
          {needsAuth ? <Field>
            <FieldLabel htmlFor="manual-resolution-password">当前密码</FieldLabel>
            <Input id="manual-resolution-password" type="password" autoComplete="current-password" required value={password}
              onChange={(event) => setPassword(event.target.value)} />
          </Field> : null}
          {message ? <p role="status" className="break-words text-sm">{message}</p> : null}
          <DialogFooter className="flex-wrap">
            <Button type="button" variant="outline" disabled={pending} onClick={() => { setOpen(false); setPassword("") }}>关闭</Button>
            {rejected || completed ? <Button type="button" variant="outline" disabled={pending} onClick={async () => {
              if (await refreshState()) {
                if (completed) { setOpen(false); return }
                setSubmitted(null); setRejected(false); setReason(""); setRefs([]); setMessage("")
              }
            }}>{completed ? "刷新当前状态" : "刷新后重新填写"}</Button> : <Button type="submit" disabled={pending || (needsAuth ? !password : !submitted && (!eligible || !reason.trim()))}>
              {pending ? "正在处理" : needsAuth ? "重新认证" : submitted ? "重取原请求结果" : "确认人工解决"}
            </Button>}
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  </section>
}
