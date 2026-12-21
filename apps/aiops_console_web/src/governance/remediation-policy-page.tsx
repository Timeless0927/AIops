import { useLayoutEffect, useRef, useState } from "react"
import { useQuery, useQueryClient } from "@tanstack/react-query"
import { Link, useParams, useSearchParams } from "react-router"

import { reauthenticate } from "@/auth/auth-client"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Textarea } from "@/components/ui/textarea"
import { Dialog, DialogContent, DialogDescription, DialogTitle } from "@/components/ui/dialog"
import { ApiError, newClientId } from "@/api/transport"
import { Badge } from "@/components/ui/badge"
import {
  getRemediationPolicy, listRemediationPolicies, approveRemediationPolicy, revokeRemediationPolicyApproval,
  type PolicyListResponse, type PolicyReadResponse, type PolicyApprovalResponse,
} from "./remediation-policy-client"

const route = "/governance/remediation-policies"
const stateLabels: Record<string, string> = {draft: "草稿", enabled: "已启用", disabled: "已停用", revoked: "已撤销"}

function Text({value}: {value: unknown}) {
  const text = value == null ? "未提供" : typeof value === "string" ? value : JSON.stringify(value, null, 2)
  return <span className="min-w-0 whitespace-pre-wrap break-all">{text}</span>
}

function Field({label, value}: {label: string; value: unknown}) {
  return <div className="min-w-0"><dt className="text-muted-foreground">{label}</dt><dd><Text value={value} /></dd></div>
}

function FullRecord({label, value}: {label: string; value: unknown}) {
  return <details className="min-w-0 rounded-md border p-3">
    <summary className="cursor-pointer rounded-sm font-medium focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring">{label}</summary>
    <pre className="mt-2 min-w-0 whitespace-pre-wrap break-all font-mono text-xs"><Text value={value} /></pre>
  </details>
}

type Response = PolicyListResponse | PolicyReadResponse
type ViewProps = {data?: Response; loading?: boolean; error?: unknown; policyId?: string; revision?: number}

/** Read-only projection. Policy records never supply current Approval Authority. */
export function RemediationPolicyView({data, loading, error, policyId, revision}: ViewProps) {
  const policy = data && "remediation_policy" in data ? data.remediation_policy : undefined
  const selected = policy?.revisions?.find((item) => item.revision === policy.revision)
  const content = selected?.content_json
  const registration = data?.registered_actions?.find((item) => item.policy_id === policy?.id && item.revision === selected?.revision)
  const display = registration?.action_display
  const policies = data && "remediation_policies" in data ? data.remediation_policies : undefined
  return <main className="mx-auto grid w-full min-w-0 max-w-5xl gap-5 p-3 text-sm sm:p-6">
    <header className="grid min-w-0 gap-2">
      <h1 className="text-xl font-semibold">修复策略</h1>
      <p className="text-muted-foreground">核阅策略内容与历史记录；批准由 Gateway 裁决当前权限，不启用策略，也不触发执行。</p>
    </header>
    {loading ? <p role="status">正在读取修复策略</p> : error ? <div role="alert" className="grid min-w-0 gap-2 text-destructive">
      <p>{error instanceof ApiError && error.status === 404 ? "策略或 revision 不存在，或当前不可见"
        : error instanceof ApiError && [401, 403].includes(error.status) ? "当前身份无法读取修复策略" : "无法读取修复策略"}</p>
      <Text value={error instanceof ApiError ? `${error.code} · Request ID: ${error.requestId ?? "未提供"}` : "请重新载入页面"} />
    </div> : data ? <>
      <section aria-label="自动执行状态" className="grid min-w-0 gap-2 rounded-md border p-3">
        <p className="font-medium">{data.automation?.execution_available === false ? "自动执行关闭" : "自动执行状态未提供"}</p>
        <dl className="grid min-w-0 gap-2 sm:grid-cols-2">
          <Field label="平台硬限" value={data.automation?.platform_limits} />
          <Field label="实际用量" value={data.automation?.usage} />
          <Field label="自动执行说明" value={data.automation?.reason} />
        </dl>
      </section>
      {!policyId ? <section aria-label="策略列表" className="grid min-w-0 gap-3">
        <h2 className="font-semibold">可见策略</h2>
        {!policies?.length ? <p>暂无可见修复策略</p> : <ul className="grid min-w-0 gap-3">
          {policies.map((item) => {
            const current = item.revisions?.find((entry) => entry.revision === item.revision)
            return <li key={item.id} className="grid min-w-0 gap-2 rounded-md border p-3">
              <Link className="min-w-0 break-all underline underline-offset-4 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring" to={`${route}/${encodeURIComponent(item.id)}`}><Text value={item.id} /></Link>
              <dl className="grid min-w-0 gap-2 sm:grid-cols-2">
                <Field label="当前 revision" value={item.revision} /><Field label="当前生命周期" value={stateLabels[item.state] ?? item.state} />
                <Field label="生效时间" value={current?.content_json?.valid_from} /><Field label="到期时间" value={current?.content_json?.expires_at} />
              </dl>
            </li>
          })}
        </ul>}
      </section> : policy ? <>
        <section aria-label="策略 revision" className="grid min-w-0 gap-3">
          <h2 className="break-all font-semibold"><Text value={policy.id} /></h2>
          <nav aria-label="策略版本" className="flex min-w-0 flex-wrap gap-3">
            <Link className="rounded-sm underline focus-visible:ring-2 focus-visible:ring-ring" to={`${route}/${encodeURIComponent(policy.id)}`} aria-current={revision === undefined ? "page" : undefined}>当前版本</Link>
            {policy.revisions?.map((item) => <Link key={item.revision} className="rounded-sm underline focus-visible:ring-2 focus-visible:ring-ring"
              to={`${route}/${encodeURIComponent(policy.id)}?revision=${item.revision}`} aria-current={revision === item.revision ? "page" : undefined}>revision {item.revision}</Link>)}
          </nav>
          {revision !== undefined ? <p>正在查看指定 revision {revision}；以下生命周期与 seq 是当前值，不是该 revision 当时的状态。</p> : null}
          <Badge variant="outline" className="h-auto w-fit max-w-full whitespace-normal break-all">当前生命周期：{stateLabels[policy.state] ?? policy.state}</Badge>
          <dl className="grid min-w-0 gap-3 sm:grid-cols-2">
            <Field label="所读 revision" value={policy.revision} /><Field label="当前生命周期 seq" value={policy.seq} />
            <Field label="策略 content_hash" value={selected?.content_hash} /><Field label="策略创建人" value={policy.created_by} />
            <Field label="策略创建时间" value={policy.created_at} /><Field label="revision 起草人" value={selected?.created_by} />
            <Field label="revision 起草时间" value={selected?.created_at} /><Field label="revision 原因" value={selected?.reason} />
          </dl>
        </section>
        <section aria-label="策略内容" className="grid min-w-0 gap-3">
          <h2 className="font-semibold">策略内容</h2>
          <dl className="grid min-w-0 gap-3 sm:grid-cols-2">
            <Field label="资源类型 revision" value={content?.target_selector?.resource_type} /><Field label="Environment" value={content?.target_selector?.environment} />
            <Field label="资源 selector" value={content?.target_selector?.match} />
            <Field label="对象范围" value={content?.target_selector?.match?.workload_name === null && content.target_selector.match.workload_kind === "Deployment" ? "该 namespace 内 Deployment" : null} />
            <Field label="动作 revision" value={content?.action?.tool_revision} /><Field label="参数" value={content?.action?.arguments} />
            <Field label="告警触发条件" value={content?.trigger} /><Field label="证据条件（全部成立）" value={content?.conditions} />
            <Field label="证据最大年龄（秒）" value={content?.evidence_max_age_seconds} /><Field label="策略自身限额" value={content?.limits} />
            <Field label="生效时间" value={content?.valid_from} /><Field label="到期时间" value={content?.expires_at} />
          </dl>
          <FullRecord label="展开完整策略内容" value={content} />
          <FullRecord label="展开完整 revision 记录" value={selected} />
        </section>
        <section aria-label="登记动作说明" className="grid min-w-0 gap-3">
          <h2 className="font-semibold">登记动作说明</h2>
          <dl className="grid min-w-0 gap-3 sm:grid-cols-2">
            <Field label="操作名称" value={display?.label} /><Field label="操作说明" value={display?.description} />
            <Field label="参数显示说明" value={display?.argument_fields} /><Field label="预期影响（模板原文）" value={display?.impact_template} />
            <Field label="检查说明" value={display?.post_check} />
            <Field label="风险 / 可逆性 / 回滚（结构化资料）" value={registration?.constraints} />
          </dl>
        </section>
        <section aria-label="可见生命周期事件" className="grid min-w-0 gap-3">
          <h2 className="font-semibold">可见生命周期事件</h2>
          {policy.events?.length ? policy.events.map((item) => <FullRecord key={item.seq} label={`事件 seq ${item.seq} · revision ${item.revision}`} value={item} />) : <p>未提供事件记录</p>}
        </section>
        <section aria-label="人类批准历史记录" className="grid min-w-0 gap-3">
          <h2 className="font-semibold">人类批准历史记录</h2>
          <p>以下为历史批准与撤销记录；不证明批准人的当前 Authority，不表示策略可执行。</p>
          {policy.approvals?.length ? policy.approvals.map((item) => <FullRecord key={item.id} label={`批准记录 ${item.id} · revision ${item.revision}`} value={item} />) : <p>未提供批准记录</p>}
        </section>
      </> : <p role="alert">策略详情未提供</p>}
      <p className="min-w-0 break-all text-xs text-muted-foreground">Request ID: <Text value={data.request_id} /></p>
    </> : <p role="alert">策略读取结果未提供</p>}
  </main>
}

type Approval = PolicyReadResponse["remediation_policy"]["approvals"][number]
type Intent = {kind: "approve" | "revoke"; approval?: Approval; reason: string; key: string}

function completeConstraints(value: PolicyReadResponse["registered_actions"][number]["constraints"] | undefined) {
  return value?.risk === "mutate" && value.reversible === false && value.rollback === "none" && value.post_check === "annotation_and_rollout"
}

/** Only transient confirmation state. Gateway owns every authorization and durable result. */
function PolicyInteraction({data, historical, refresh, reading}: {data: PolicyReadResponse; historical: boolean; refresh: () => Promise<unknown>; reading: boolean}) {
  const policy = data.remediation_policy
  const selected = policy.revisions.find((r) => r.revision === policy.revision)!
  const registration = data.registered_actions.find((r) => r.policy_id === policy.id && r.revision === selected?.revision && r.tool_revision === selected?.content_json.action.tool_revision)
  const [kind, setKind] = useState<"approve" | "revoke" | null>(null)
  const [approval, setApproval] = useState<Approval>()
  const [reason, setReason] = useState("")
  const [password, setPassword] = useState("")
  const [pending, setPending] = useState(false)
  const [error, setError] = useState<unknown>()
  const [receipt, setReceipt] = useState<PolicyApprovalResponse>()
  const [mustRead, setMustRead] = useState(false)
  const [unresolved, setUnresolved] = useState(false)
  const [revisionChanged, setRevisionChanged] = useState(false)
  const intent = useRef<Intent | null>(null)
  const active = useRef(true)
  const submitting = useRef(false)
  const dispatched = useRef(false)
  const cancellation = useRef<AbortController | null>(null)
  const generation = useRef(0)
  useLayoutEffect(() => {active.current = true; return () => {active.current = false; cancellation.current?.abort()}}, [])
  const close = () => {
    const inFlightWrite = submitting.current && dispatched.current
    const uncertain = unresolved || mustRead || inFlightWrite
    cancellation.current?.abort(); generation.current++; submitting.current = false
    setPending(false); setKind(null); setPassword(""); setReason("")
    if (uncertain) {setUnresolved(true); if (inFlightWrite) setMustRead(true)}
    else {setError(undefined); intent.current = null}
  }
  const open = (operation: "approve" | "revoke", record?: Approval) => {
    if (unresolved && intent.current) {
      setKind(operation); setApproval(record); setPassword("")
      setReason(intent.current.kind === operation && intent.current.approval?.id === record?.id ? intent.current.reason : "")
      return
    }
    setKind(operation); setApproval(record); setReason(""); setPassword(""); setError(undefined)
    setReceipt(undefined); setMustRead(false); setRevisionChanged(false); intent.current = null
  }
  const reread = async () => {
    try {await refresh(); if (active.current) setMustRead(false)}
    catch (e) {if (active.current) setError(e)}
  }
  const submit = async () => {
    if (submitting.current || !kind || !password || !reason.trim() || reading || mustRead || revisionChanged) return
    const controller = new AbortController()
    cancellation.current = controller
    const attempt = generation.current
    const current = () => active.current && generation.current === attempt
    submitting.current = true; dispatched.current = false; setPending(true); setError(undefined)
    const fixed = intent.current?.kind === kind && intent.current.approval?.id === approval?.id && intent.current.reason === reason
      ? intent.current : {kind, approval, reason, key: newClientId()}
    intent.current = fixed
    const secret = password; setPassword("")
    try {
      await reauthenticate(secret, controller.signal)
      if (!current()) return
      dispatched.current = true
      const body = {reason: fixed.reason, idempotency_key: fixed.key}
      const result = fixed.kind === "approve"
        ? await approveRemediationPolicy(policy.id, selected.revision, {...body, content_hash: selected.content_hash}, controller.signal)
        : await revokeRemediationPolicyApproval(fixed.approval!.id, body, controller.signal)
      if (!current()) return
      setReceipt(result); setKind(null); setReason(""); intent.current = null; setUnresolved(false); setMustRead(false)
      await refresh()
    } catch (e) {
      if (!current()) return
      setError(e)
      if (e instanceof ApiError && e.code === "policy_revision_changed") setRevisionChanged(true)
      if (!(e instanceof ApiError) || e.status >= 500) {setMustRead(true); if (dispatched.current) setUnresolved(true)}
      if (e instanceof ApiError && e.status === 401) {setKind(null); setReason(""); intent.current = null; setUnresolved(false)}
    } finally {
      if (current()) {submitting.current = false; setPending(false); setPassword("")}
    }
  }
  const sameIntent = intent.current?.kind === kind && intent.current.approval?.id === approval?.id && intent.current.reason === reason
  const target = approval && kind === "revoke" ? policy.revisions.find((r) => r.revision === approval.revision) : selected
  const targetRegistration = data.registered_actions.find((r) => r.policy_id === policy.id && r.revision === target?.revision && r.tool_revision === target.content_json.action.tool_revision)
  return <section aria-label="策略批准与撤销" className="mx-auto grid w-full min-w-0 max-w-5xl gap-3 px-3 pb-6 text-sm sm:px-6">
    <p>提交请求由 Gateway 核验当前 Authority；平台管理员身份和历史 Authority 引用不代表当前批准权。批准不启用、不执行。</p>
    {!historical && selected && completeConstraints(registration?.constraints) && policy.state !== "revoked" ?
      <Button className="w-fit max-w-full whitespace-normal" disabled={reading || pending} onClick={() => open("approve")}>核阅并批准本 revision</Button>
      : <p>{historical ? "历史 revision 仅供核阅，请返回当前版本发起批准。" : "完整登记约束未提供或策略已撤销，无法核阅批准。"}</p>}
    {policy.approvals.filter((a) => a.revoked_at === null).map((a) => <Button key={a.id} variant="outline" className="h-auto w-fit max-w-full whitespace-normal break-all" disabled={reading || pending} onClick={() => open("revoke", a)}>撤销批准记录 {a.id}</Button>)}
    {receipt ? <div role="status"><p>Gateway 已返回批准记录；执行状态仍由服务端决定。</p><FullRecord label="Gateway 批准记录回执" value={receipt} /></div> : null}
    {error && !kind ? <p role="alert">{error instanceof ApiError ? `${error.code} · Request ID: ${error.requestId ?? "未提供"}` : "结果未知，请重新读取记录"}</p> : null}
    <Button variant="outline" className="w-fit" disabled={pending || reading} onClick={reread}>重新读取记录</Button>
    <Dialog open={kind !== null} onOpenChange={(value) => {if (!value) close()}}>
      <DialogContent>
        <DialogTitle>{kind === "revoke" ? "核阅并撤销此批准记录" : "核阅并批准此策略 revision"}</DialogTitle>
        <DialogDescription>这是有界策略批准来源，不是具体动作执行授权。请使用与起草不同的另一次本人密码认证。Gateway 最终裁决。</DialogDescription>
        <dl className="grid min-w-0 gap-2">
          <Field label="策略 ID" value={policy.id} /><Field label="批准记录 ID" value={kind === "revoke" ? approval?.id : "本次显式批准"} />
          <Field label="确认 revision" value={target?.revision} /><Field label="确认 content_hash" value={target?.content_hash ?? approval?.content_hash} />
          <Field label="范围与 Environment" value={target?.content_json.target_selector} />
          <Field label="登记操作" value={targetRegistration?.action_display} /><Field label="全部参数" value={target?.content_json.action.arguments} />
          <Field label="风险 / 可逆性 / 回滚 / post-check" value={targetRegistration?.constraints} />
          <Field label="触发与证据条件" value={target ? {trigger: target.content_json.trigger, conditions: target.content_json.conditions, evidence_max_age_seconds: target.content_json.evidence_max_age_seconds} : undefined} />
          <Field label="生效 / 到期" value={target ? {valid_from: target.content_json.valid_from, expires_at: target.content_json.expires_at} : approval} />
          <Field label="策略限额" value={target?.content_json.limits} />
        </dl>
        <label className="grid gap-2">操作理由<Textarea aria-label="操作理由" value={reason} maxLength={1000} disabled={pending || mustRead} onChange={(e) => setReason(e.target.value)} /></label>
        <label className="grid gap-2">本人密码（另一次 fresh-auth）<Input aria-label="本人密码" type="password" autoComplete="current-password" value={password} disabled={pending} onChange={(e) => setPassword(e.target.value)} /></label>
        {error ? <div role="alert" className="min-w-0 break-all"><p>{error instanceof ApiError ? `${error.code} · Request ID: ${error.requestId ?? "未提供"}` : "结果未知，不能确认成功"}</p>
          {mustRead ? <p>请求结果未知；请先重新读取记录，再决定是否以同一意图重试。</p> : null}
          {revisionChanged ? <p>revision 或 hash 已改变，请重新读取并重新核阅。</p> : null}
        </div> : null}
        {unresolved ? <p>原请求结果仍未知；相同意图重试保留原提交标识。更改理由或操作将提交新意图，不会取消原请求。</p> : null}
        <div className="flex flex-wrap gap-2">
          <Button disabled={pending || reading || !password || !reason.trim() || mustRead || revisionChanged} onClick={submit}>{pending ? "正在提交" : sameIntent ? "使用同一意图重新认证并提交" : unresolved ? "本人认证并确认新意图" : "本人认证并确认提交"}</Button>
          <Button variant="outline" disabled={pending || reading} onClick={reread}>重新读取记录</Button>
          <Button variant="outline" onClick={close}>取消</Button>
        </div>
      </DialogContent>
    </Dialog>
  </section>
}

export function RemediationPolicyPage({actorId, actorUpdatedAt, actorValidating}: {actorId: string; actorUpdatedAt: number; actorValidating: boolean}) {
  const {policyId} = useParams()
  const [params] = useSearchParams()
  const client = useQueryClient()
  const raw = params.get("revision")
  const revision = raw === null ? undefined : Number(raw)
  const valid = raw === null || (params.getAll("revision").length === 1 && /^[1-9][0-9]{0,9}$/.test(raw) && revision! <= 2147483647)
  const query = useQuery<Response>({
    // A successful actor check starts a fresh authorized read, including same-actor revalidation.
    queryKey: ["remediation-policies", actorId, actorUpdatedAt, policyId ?? null, revision ?? null],
    queryFn: () => policyId ? getRemediationPolicy(policyId, revision) : listRemediationPolicies(),
    enabled: valid && !actorValidating, retry: false, refetchOnWindowFocus: false, refetchOnReconnect: false, refetchInterval: false,
  })
  const data = query.data && "remediation_policy" in query.data ? query.data : undefined
  const selected = data?.remediation_policy.revisions.find((r) => r.revision === data.remediation_policy.revision)
  const refresh = async () => {
    await client.invalidateQueries({queryKey: ["remediation-policies", actorId, actorUpdatedAt], refetchType: "none"})
    const result = await query.refetch()
    if (result.error) throw result.error
  }
  return <><RemediationPolicyView data={query.data} policyId={policyId} revision={revision}
    loading={valid && (actorValidating || query.isPending || query.isFetching)} error={!valid ? new ApiError(400, "invalid_revision", "revision 无效") : query.error} />
    {valid && !actorValidating && !query.isError && data && selected ? <PolicyInteraction
      key={JSON.stringify([actorId, actorUpdatedAt, policyId, revision, selected.revision, selected.content_hash])}
      data={data} historical={revision !== undefined} refresh={refresh} reading={query.isFetching} /> : null}</>
}
