import { useState } from "react"
import { useQuery, useQueryClient } from "@tanstack/react-query"
import { useSearchParams } from "react-router"
import { ApiError } from "@/api/transport"
import { useAdminAction } from "@/admin/admin-action"
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card"
import { Field, FieldLabel } from "@/components/ui/field"
import { Textarea } from "@/components/ui/textarea"
import { ResourceDisplay, type DisplayResource, type DisplayResourceType } from "@/resources/resource-display"
import {
  approveResourceType, getResourceTypeRegistration, listResourceTypeRegistrations, registerResourceType,
  type ResourceTypeDraft, type ResourceTypeRegistration,
} from "./resource-type-registration-client"

const collectionKey = ["admin-resource-types"] as const
const labels = {draft: "草稿", approved: "已批准（未启用）", enabled: "已启用", disabled: "已停用", revoked: "已撤销"}
const initialDraft = JSON.stringify({type_id: "", version: 1, location: "provider", discovery: "manual",
  environment_source: "binding", identity_schema: {type: "object", properties: {}, additionalProperties: false},
  identity_key: [], fingerprint_projection: "baseline_v1", fingerprint_fields: [], instance_anchor: null,
  display: {label: "", icon: "box", category: "", title: "", subtitle: "", list_fields: [], detail_fields: []}}, null, 2)
const initialSample = JSON.stringify({identity: {}, environment: "test", context: {team_name: "", service_name: ""}}, null, 2)
const draftKeys = ["type_id", "version", "location", "discovery", "environment_source", "identity_schema", "identity_key",
  "fingerprint_projection", "fingerprint_fields", "instance_anchor", "display"]
function object(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value)
}

/** Editing checks only; authoritative schema/display admission remains in Gateway. */
export function parseResourceTypeDraft(text: string): ResourceTypeDraft {
  if (text.length > 65536) throw new Error("配置最多 65536 个字符。")
  const value: unknown = JSON.parse(text)
  if (!object(value) || Object.keys(value).length !== draftKeys.length || draftKeys.some((key) => !Object.hasOwn(value, key))) {
    throw new Error("请填写完整登记配置，不含 reason、状态或服务端字段。")
  }
  if (typeof value.type_id !== "string" || !/^[A-Za-z][A-Za-z0-9_.-]{0,199}$/.test(value.type_id)
    || !Number.isInteger(value.version) || Number(value.version) < 1 || Number(value.version) > 2147483647
    || !["cluster", "provider"].includes(String(value.location)) || !["connector", "provider", "manual"].includes(String(value.discovery))
    || !["cluster", "binding"].includes(String(value.environment_source)) || !object(value.identity_schema)
    || !Array.isArray(value.identity_key) || value.identity_key.length < 1 || value.identity_key.length > 20
    || value.identity_key.some((key) => typeof key !== "string" || !/^[A-Za-z_][A-Za-z0-9_]*$/.test(key))
    || new Set(value.identity_key).size !== value.identity_key.length || value.fingerprint_projection !== "baseline_v1"
    || !Array.isArray(value.fingerprint_fields) || value.fingerprint_fields.length !== 0
    || !(value.instance_anchor === null || typeof value.instance_anchor === "string") || !object(value.display)) {
    throw new Error("请核对类型 ID、整数 version、身份键和正式登记字段；新 revision 使用 baseline_v1。")
  }
  return value as ResourceTypeDraft
}

function previewResource(text: string, type: ResourceTypeDraft | ResourceTypeRegistration): DisplayResource {
  if (text.length > 16384) throw new Error("样例最多 16384 个字符。")
  const sample: unknown = JSON.parse(text)
  if (!object(sample) || !object(sample.identity) || !object(sample.context)
    || Object.keys(sample).some((key) => !["identity", "environment", "context"].includes(key))
    || !["prod", "staging", "dev", "test"].includes(String(sample.environment))
    || Object.values(sample.identity).some((value) => typeof value !== "string")
    || type.identity_key.some((key) => !Object.hasOwn(sample.identity as object, key))
    || typeof sample.context.team_name !== "string" || typeof sample.context.service_name !== "string"
    || (sample.context.cluster_name !== undefined && typeof sample.context.cluster_name !== "string")) {
    throw new Error("样例需包含所有身份键、Environment 和 Team/Service 名称；不会创建真实目标。")
  }
  return {target_id: "local-preview-only", resource_type: type.type_id + "@" + type.version,
    identity: sample.identity as Record<string, string>, environment: sample.environment as DisplayResource["environment"],
    team_id: "local-preview-team", service_id: "local-preview-service",
    context: sample.context as {team_name: string; service_name: string; cluster_name?: string}}
}

export function ResourceTypeRegistrationAdmin() {
  const [params, setParams] = useSearchParams()
  const selected = params.get("resource_type") ?? ""
  const queryClient = useQueryClient()
  const requestAction = useAdminAction()
  const [pending, setPending] = useState(false)
  const [needsReview, setNeedsReview] = useState(false)
  const [actionError, setActionError] = useState<string | null>(null)
  const list = useQuery({queryKey: collectionKey, queryFn: listResourceTypeRegistrations, retry: false})
  const detail = useQuery({queryKey: [...collectionKey, selected], queryFn: () => getResourceTypeRegistration(selected),
    enabled: Boolean(selected), retry: false})
  const choose = (revision: string) => setParams((previous) => {
    const next = new URLSearchParams(previous); next.set("resource_type", revision); return next
  }, {replace: true})
  const refresh = async () => {
    setPending(true)
    try {
      const results = await Promise.all([list.refetch(), ...(selected ? [detail.refetch()] : [])])
      if (results.every((result) => !result.isError)) { setNeedsReview(false); setActionError(null) }
    } finally { setPending(false) }
  }
  const act = (title: string, summary: string, work: (reason: string) => Promise<ResourceTypeRegistration>) => {
    let blocked = false
    requestAction({title, summary, run: async (reason) => {
      if (blocked) throw new Error("此动作结果须核对；请关闭对话框并只读刷新后重新发起。")
      setPending(true); setActionError(null)
      try {
        const result = await work(reason)
        queryClient.setQueryData([...collectionKey, result.type_revision], result)
        queryClient.setQueryData<ResourceTypeRegistration[]>(collectionKey, (items) => [
          ...(items ?? []).filter((item) => item.type_revision !== result.type_revision), result,
        ])
        choose(result.type_revision)
      } catch (cause) {
        if (!(cause instanceof ApiError && cause.code === "fresh_auth_required")) {
          blocked = true; setNeedsReview(true)
          setActionError((cause instanceof Error ? cause.message : "请求结果未知") + "。请只读刷新核对；不会自动重放。")
        }
        throw cause
      } finally { setPending(false) }
    }})
  }
  return <ResourceTypeRegistrationView registrations={list.data ?? []} registration={detail.data}
    selected={selected} pending={pending || list.isFetching || detail.isFetching} needsReview={needsReview}
    loading={list.isPending || (Boolean(selected) && detail.isPending)}
    error={actionError ?? (list.isError || (selected && detail.isError) ? "登记数据暂不可读，请只读刷新。" : null)}
    onSelect={choose} onRefresh={() => { void refresh() }}
    onCreate={(draft) => act("起草资源类型", "创建 " + draft.type_id + "@" + draft.version + " 的不可变草稿；不会启用或登记目标。", (reason) => registerResourceType(draft, reason))}
    onApprove={() => {
      if (!detail.data || detail.isError || needsReview) return
      const {type_revision, seq} = detail.data
      act("批准资源类型", "批准 " + type_revision + "，expected_seq=" + seq + "。需另一次 fresh-auth；批准后仍未启用。",
        (reason) => approveResourceType(type_revision, {expected_seq: seq, reason}))
    }} />
}

export function ResourceTypeRegistrationView({registrations, registration, selected, pending, loading, error, needsReview,
  onSelect, onRefresh, onCreate, onApprove}: {
  registrations: ResourceTypeRegistration[]; registration?: ResourceTypeRegistration; selected: string
  pending: boolean; loading: boolean; error: string | null; needsReview: boolean
  onSelect: (revision: string) => void; onRefresh: () => void; onCreate: (draft: ResourceTypeDraft) => void; onApprove: () => void
}) {
  const [draftText, setDraftText] = useState(initialDraft)
  const [sampleText, setSampleText] = useState(initialSample)
  const [previewSource, setPreviewSource] = useState<"draft" | "selected">("draft")
  const [formError, setFormError] = useState<string | null>(null)
  const [preview, setPreview] = useState<{resource: DisplayResource; type: DisplayResourceType} | null>(null)
  const [previewError, setPreviewError] = useState<string | null>(null)
  const showPreview = () => {
    setPreview(null); setPreviewError(null)
    try {
      const type = previewSource === "draft" ? parseResourceTypeDraft(draftText) : registration
      if (!type) throw new Error("请先选择并读取一个 revision。")
      const resource = previewResource(sampleText, type)
      setPreview({resource, type: {type_revision: resource.resource_type!, location: type.location, identity_key: type.identity_key, display: type.display}})
    } catch (cause) { setPreviewError(cause instanceof Error ? cause.message : "样例不可展示") }
  }
  return <div className="grid min-w-0 gap-5">
    <div className="flex flex-wrap items-start justify-between gap-3">
      <div><h3 className="font-semibold">资源类型登记</h3><p className="text-sm text-muted-foreground">配置在起草时冻结，修改需新 version。批准不等于启用，也不授予业务操作权限。</p></div>
      <Button variant="outline" disabled={pending} onClick={onRefresh}>只读刷新登记</Button>
    </div>
    {loading ? <p role="status">正在读取登记…</p> : null}
    {error ? <Alert variant="destructive"><AlertTitle>需要核对</AlertTitle><AlertDescription>{error}</AlertDescription></Alert> : null}
    <div className="grid min-w-0 gap-5 xl:grid-cols-[minmax(12rem,1fr)_minmax(0,2fr)]">
      <Card className="min-w-0"><CardHeader><CardTitle>不可变 revisions</CardTitle></CardHeader><CardContent className="grid min-w-0 gap-2">
        {!loading && registrations.length === 0 ? <p className="text-sm text-muted-foreground">暂无资源类型登记。</p> : null}
        {registrations.map((item) => <Button key={item.type_revision} variant={selected === item.type_revision ? "secondary" : "outline"}
          className="h-auto min-w-0 justify-start whitespace-normal break-all text-left" disabled={pending}
          aria-pressed={selected === item.type_revision} onClick={() => onSelect(item.type_revision)}>{item.type_revision} · {labels[item.state]}</Button>)}
      </CardContent></Card>
      <Card className="min-w-0"><CardHeader><CardTitle>登记详情与状态事件</CardTitle></CardHeader><CardContent className="min-w-0 space-y-4">
        {registration && registration.type_revision === selected ? <>
          <div className="flex flex-wrap items-center gap-2"><span className="break-all font-mono">{registration.type_revision}</span><Badge variant="outline">{labels[registration.state]}</Badge><span>seq {registration.seq}</span></div>
          <Button disabled={pending || needsReview || Boolean(error) || registration.state !== "draft"} onClick={onApprove}>批准此 revision</Button>
          <details><summary className="cursor-pointer rounded-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring">冻结配置（只读）</summary>
            <pre className="mt-2 max-h-80 overflow-auto whitespace-pre-wrap break-all text-xs">{JSON.stringify(Object.fromEntries(draftKeys.map((key) => [key, registration[key as keyof ResourceTypeRegistration]])), null, 2)}</pre></details>
          <ol aria-label="登记状态事件" className="space-y-3 text-sm">{registration.events.map((event) => <li key={event.seq} className="min-w-0 rounded-md border p-3">
            <p>#{event.seq} · {labels[event.state]}</p><dl className="grid min-w-0 gap-1 break-all text-xs">
              <div><dt className="inline text-muted-foreground">操作者：</dt><dd className="inline">{event.actor_id}</dd></div>
              <div><dt className="inline text-muted-foreground">认证引用：</dt><dd className="inline">{event.fresh_auth_ref}</dd></div>
              <div><dt className="inline text-muted-foreground">原因：</dt><dd className="inline">{event.reason}</dd></div>
              <div><dt className="inline text-muted-foreground">时间：</dt><dd className="inline">{new Date(event.created_at * 1000).toISOString()}</dd></div>
            </dl></li>)}</ol>
        </> : <p className="text-sm text-muted-foreground">选择 revision 查看服务端配置与事件。</p>}
      </CardContent></Card>
    </div>
    <Card className="min-w-0"><CardHeader><CardTitle>起草新 revision</CardTitle></CardHeader><CardContent>
      <form className="grid min-w-0 gap-3" onSubmit={(event) => {
        event.preventDefault(); setFormError(null)
        try { onCreate(parseResourceTypeDraft(draftText)) } catch (cause) { setFormError(cause instanceof Error ? cause.message : "配置无效") }
      }}>
        <p className="text-sm text-muted-foreground">输入正式登记字段。reason 在确认时填写；Gateway 校验才是准入依据。</p>
        <Field><FieldLabel htmlFor="resource-type-draft">登记配置 JSON</FieldLabel>
          <Textarea id="resource-type-draft" value={draftText} maxLength={65536} spellCheck={false} className="min-h-64 max-h-96 resize-y overflow-auto font-mono text-xs"
            disabled={pending} onChange={(event) => { setDraftText(event.target.value); setPreview(null) }} /></Field>
        {formError ? <p role="alert" className="break-all text-sm text-destructive">{formError}</p> : null}
        <div><Button type="submit" disabled={pending || needsReview}>起草资源类型</Button></div>
      </form>
    </CardContent></Card>
    <Card className="min-w-0"><CardHeader><CardTitle>本地样例预览</CardTitle></CardHeader><CardContent className="grid min-w-0 gap-3">
      <p className="text-sm text-muted-foreground">样例预览，未持久化、未获授权；不创建真实 target、不取证。非法显示说明按同一通用渲染器回退。</p>
      <div className="flex flex-wrap gap-2"><Button variant="outline" aria-pressed={previewSource === "draft"} onClick={() => { setPreviewSource("draft"); setPreview(null) }}>预览编辑中配置</Button>
        <Button variant="outline" disabled={!registration} aria-pressed={previewSource === "selected"} onClick={() => { setPreviewSource("selected"); setPreview(null) }}>预览选中 revision</Button></div>
      <Field><FieldLabel htmlFor="resource-type-sample">样例 identity / environment / context JSON</FieldLabel>
        <Textarea id="resource-type-sample" value={sampleText} maxLength={16384} spellCheck={false} className="min-h-32 max-h-64 resize-y overflow-auto font-mono text-xs"
          onChange={(event) => { setSampleText(event.target.value); setPreview(null) }} /></Field>
      <div><Button variant="outline" onClick={showPreview}>生成本地预览</Button></div>
      {previewError ? <p role="alert" className="break-all text-sm text-destructive">{previewError}</p> : null}
      {preview ? <div className="min-w-0 rounded-md border p-3" aria-label="本地样例渲染结果"><ResourceDisplay resource={preview.resource} resourceTypes={[preview.type]} detail /></div> : null}
    </CardContent></Card>
  </div>
}
