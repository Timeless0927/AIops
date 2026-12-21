import { useEffect, useState } from "react"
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
import { FactCards, type AcceptedFact } from "@/resources/fact-display"
import {
  approveToolRegistration, getToolRegistration, listToolRegistrations, registerTool,
  type ToolDraft, type ToolRegistration,
} from "./tool-registration-client"

const collectionKey = ["admin-tool-registrations"] as const
const labels = {draft: "草稿", approved: "已批准（未启用）", enabled: "已启用", disabled: "已停用", revoked: "已撤销"}
const initialDraft = JSON.stringify({
  "tool_id": "ui3_status_sample",
  "version": 1,
  "provider_kind": "builtin",
  "provider_ref": {
    "adapter": "k8s.deployment_status",
    "adapter_version": 1
  },
  "input_schema": {
    "type": "object",
    "additionalProperties": false,
    "properties": {}
  },
  "input_limits": null,
  "output_schema": {
    "type": "object",
    "additionalProperties": false,
    "properties": {
      "uid": {
        "type": "string"
      },
      "resource_version": {
        "type": "string"
      },
      "generation": {
        "oneOf": [
          {
            "type": "integer"
          },
          {
            "type": "null"
          }
        ]
      },
      "observed_generation": {
        "oneOf": [
          {
            "type": "integer"
          },
          {
            "type": "null"
          }
        ]
      },
      "replicas": {
        "oneOf": [
          {
            "type": "integer"
          },
          {
            "type": "null"
          }
        ]
      },
      "updated_replicas": {
        "oneOf": [
          {
            "type": "integer"
          },
          {
            "type": "null"
          }
        ]
      },
      "ready_replicas": {
        "oneOf": [
          {
            "type": "integer"
          },
          {
            "type": "null"
          }
        ]
      },
      "available_replicas": {
        "oneOf": [
          {
            "type": "integer"
          },
          {
            "type": "null"
          }
        ]
      },
      "unavailable_replicas": {
        "oneOf": [
          {
            "type": "integer"
          },
          {
            "type": "null"
          }
        ]
      },
      "conditions": {
        "type": "array",
        "items": {
          "type": "object",
          "additionalProperties": false,
          "properties": {
            "type": {
              "type": "string"
            },
            "reason": {
              "type": "string"
            },
            "message": {
              "type": "string"
            },
            "status": {
              "type": "string",
              "enum": [
                "True",
                "False",
                "Unknown"
              ]
            },
            "last_transition_time": {
              "oneOf": [
                {
                  "type": "string"
                },
                {
                  "type": "null"
                }
              ]
            }
          },
          "required": [
            "type",
            "reason",
            "message",
            "status",
            "last_transition_time"
          ]
        }
      }
    },
    "required": [
      "uid",
      "resource_version",
      "generation",
      "observed_generation",
      "replicas",
      "updated_replicas",
      "ready_replicas",
      "available_replicas",
      "unavailable_replicas",
      "conditions"
    ]
  },
  "risk": "read",
  "resource_types": [
    "k8s.deployment@1"
  ],
  "max_result_bytes": 32768,
  "timeout_seconds": 12,
  "description": "Read status of the bound resource",
  "display": {
    "title": "状态样例",
    "sections": [
      {
        "type": "kv",
        "fields": [
          {
            "path": "data.ready_replicas",
            "label": "Ready replicas",
            "format": "number"
          }
        ]
      },
      {
        "type": "table",
        "rows": "data.conditions[]",
        "columns": [
          {
            "path": "type",
            "label": "Condition",
            "format": "text"
          },
          {
            "path": "status",
            "label": "Status",
            "format": "badge"
          }
        ],
        "severity": [
          {
            "when": {
              "path": "status",
              "op": "eq",
              "value": "False"
            },
            "level": "critical"
          }
        ]
      }
    ]
  },
  "action_display": null
}, null, 2)
const initialSample = JSON.stringify({
  "data": {
    "ready_replicas": 2,
    "conditions": [
      {
        "type": "Available",
        "reason": "Synthetic",
        "message": "local sample",
        "status": "False",
        "last_transition_time": null
      }
    ]
  },
  "gaps": [
    "本地合成样例，不是已接受事实"
  ],
  "observed_at": "2026-11-05T01:00:00Z"
}, null, 2)
const draftKeys = ["tool_id", "version", "provider_kind", "provider_ref", "input_schema", "input_limits", "output_schema", "risk", "resource_types", "max_result_bytes", "timeout_seconds", "description", "display", "action_display", "governed_action"]
const requiredKeys = draftKeys.filter((key) => !["input_limits", "action_display", "governed_action"].includes(key))
function object(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value)
}

/** Editing checks only. Gateway owns schema, Provider and display admission. */
export function parseToolDraft(text: string): ToolDraft {
  if (text.length > 65536) throw new Error("配置最多 65536 个字符。")
  const value: unknown = JSON.parse(text)
  if (!object(value) || requiredKeys.some((key) => !Object.hasOwn(value, key))
    || Object.keys(value).some((key) => !draftKeys.includes(key))) {
    throw new Error("请填写完整登记配置，不含 reason、状态或服务端字段。")
  }
  if (typeof value.tool_id !== "string" || !/^[a-z][a-z0-9_]{0,63}$/.test(value.tool_id)
    || !Number.isSafeInteger(value.version) || Number(value.version) < 1
    || !["builtin", "mcp"].includes(String(value.provider_kind)) || !object(value.provider_ref)
    || !object(value.input_schema) || !object(value.output_schema) || !object(value.display)
    || !(value.input_limits == null || object(value.input_limits))
    || !["read", "mutate"].includes(String(value.risk))
    || !Array.isArray(value.resource_types) || !value.resource_types.length
    || value.resource_types.some((type) => typeof type !== "string" || !/^[A-Za-z][A-Za-z0-9_.-]*@[1-9][0-9]*$/.test(type))
    || new Set(value.resource_types).size !== value.resource_types.length
    || !Number.isInteger(value.max_result_bytes) || Number(value.max_result_bytes) < 1 || Number(value.max_result_bytes) > 65536
    || typeof value.timeout_seconds !== "number" || !(value.timeout_seconds > 0 && value.timeout_seconds <= 12)
    || typeof value.description !== "string" || !value.description.trim() || new TextEncoder().encode(value.description).length > 512) {
    throw new Error("请核对工具 ID、version、Provider、schema、风险、资源类型与预算。")
  }
  const ref = value.provider_ref
  const names = value.provider_kind === "builtin" ? ["adapter", "adapter_version"] : ["capability", "capability_version"]
  if (Object.keys(ref).length !== 2 || names.some((key) => !Object.hasOwn(ref, key))
    || typeof ref[names[0]] !== "string" || !String(ref[names[0]]).trim()
    || (value.provider_kind === "builtin" ? !Number.isSafeInteger(ref[names[1]]) || Number(ref[names[1]]) < 1
      : typeof ref[names[1]] !== "string" || !String(ref[names[1]]).trim())) throw new Error("Provider 引用字段无效。")
  if (value.risk === "read" ? value.action_display != null || Object.hasOwn(value, "governed_action")
    : !object(value.action_display) || !object(value.governed_action)) throw new Error("请核对风险对应的动作显示与治理字段。")
  return value as ToolDraft
}

function previewFact(text: string, registration: ToolDraft | ToolRegistration): AcceptedFact {
  if (text.length > 65536) throw new Error("样例最多 65536 个字符。")
  const sample: unknown = JSON.parse(text)
  if (!object(sample) || !object(sample.data) || !Array.isArray(sample.gaps)
    || sample.gaps.some((gap) => typeof gap !== "string")
    || typeof sample.observed_at !== "string" || !/^\d{4}-\d\d-\d\dT/.test(sample.observed_at) || !Number.isFinite(Date.parse(sample.observed_at))
    || Object.keys(sample).some((key) => !["data", "gaps", "observed_at"].includes(key))) {
    throw new Error("样例只接受 data 对象、gaps 字符串列表与 observed_at 时间；来源固定为本地合成。")
  }
  const revision = registration.tool_id + "@" + registration.version
  return {tool_revision: revision, display: registration.display, fact: {
    fact_id: "local-preview-only", tool_revision: revision, resource_type: registration.resource_types[0],
    target_id: "local-preview-target", binding_fingerprint: "local-preview-no-authorization",
    observed_at: sample.observed_at, source: {provider_kind: registration.provider_kind, ref: "local-preview-synthetic"},
    gaps: ["本地样例，未取证、未获授权", ...sample.gaps], data: sample.data,
  }}
}

export function ToolRegistrationAdmin() {
  const [params, setParams] = useSearchParams()
  const selected = params.get("tool_revision") ?? ""
  const queryClient = useQueryClient()
  const requestAction = useAdminAction()
  const [pending, setPending] = useState(false)
  const [needsReview, setNeedsReview] = useState(false)
  const [actionError, setActionError] = useState<string | null>(null)
  const list = useQuery({queryKey: collectionKey, queryFn: listToolRegistrations, retry: false, refetchOnWindowFocus: false})
  const detail = useQuery({queryKey: [...collectionKey, selected], queryFn: () => getToolRegistration(selected),
    enabled: Boolean(selected), retry: false, refetchOnWindowFocus: false})
  const choose = (revision: string) => setParams((previous) => {
    const next = new URLSearchParams(previous); next.set("tool_revision", revision); return next
  }, {replace: true})
  const refresh = async () => {
    setPending(true)
    try {
      const results = await Promise.all([list.refetch(), ...(selected ? [detail.refetch()] : [])])
      if (results.every((result) => !result.isError)) { setNeedsReview(false); setActionError(null) }
    } finally { setPending(false) }
  }
  const act = (title: string, summary: string, work: (reason: string) => Promise<ToolRegistration>) => {
    let blocked = false
    requestAction({title, summary, run: async (reason) => {
      if (blocked) throw new Error("此动作结果须核对；请关闭对话框并只读刷新后重新发起。")
      setPending(true); setActionError(null)
      try {
        const result = await work(reason)
        queryClient.setQueryData([...collectionKey, result.tool_revision], result)
        queryClient.setQueryData<ToolRegistration[]>(collectionKey, (items) => [
          ...(items ?? []).filter((item) => item.tool_revision !== result.tool_revision), result,
        ])
        choose(result.tool_revision)
      } catch (cause) {
        if (!(cause instanceof ApiError && cause.code === "fresh_auth_required")) {
          blocked = true; setNeedsReview(true)
          setActionError((cause instanceof Error ? cause.message : "请求结果未知") + "。请只读刷新核对；不会自动重放。")
        }
        throw cause
      } finally { setPending(false) }
    }})
  }
  return <ToolRegistrationView registrations={list.data ?? []} registration={detail.data}
    selected={selected} pending={pending || list.isFetching || detail.isFetching} needsReview={needsReview}
    loading={list.isPending || (Boolean(selected) && detail.isPending)}
    error={actionError ?? (list.isError || (selected && detail.isError) ? "登记数据暂不可读，请只读刷新。" : null)}
    onSelect={choose} onRefresh={() => { void refresh() }}
    onCreate={(draft) => act("起草工具", "创建 " + draft.tool_id + "@" + draft.version + " 的不可变草稿；不会启用或执行。", (reason) => registerTool(draft, reason))}
    onApprove={() => {
      if (!detail.data || detail.isError || needsReview) return
      const {tool_revision, seq} = detail.data
      act("批准工具", "批准 " + tool_revision + "，expected_seq=" + seq + "。需另一次 fresh-auth；批准后仍未启用。",
        (reason) => approveToolRegistration(tool_revision, {expected_seq: seq, reason}))
    }} />
}

export function ToolRegistrationView({registrations, registration, selected, pending, loading, error, needsReview,
  onSelect, onRefresh, onCreate, onApprove}: {
  registrations: ToolRegistration[]; registration?: ToolRegistration; selected: string
  pending: boolean; loading: boolean; error: string | null; needsReview: boolean
  onSelect: (revision: string) => void; onRefresh: () => void; onCreate: (draft: ToolDraft) => void; onApprove: () => void
}) {
  const [draftText, setDraftText] = useState(initialDraft)
  const [sampleText, setSampleText] = useState(initialSample)
  const [previewSource, setPreviewSource] = useState<"draft" | "selected">("draft")
  const [formError, setFormError] = useState<string | null>(null)
  const [preview, setPreview] = useState<{key: string; fact: AcceptedFact} | null>(null)
  const previewKey = JSON.stringify([selected, registration?.tool_revision, registration?.seq, previewSource, draftText, sampleText])
  const [previewError, setPreviewError] = useState<string | null>(null)
  useEffect(() => { setPreview(null); setPreviewError(null) }, [selected])
  const showPreview = () => {
    setPreview(null); setPreviewError(null)
    try {
      const type = previewSource === "draft" ? parseToolDraft(draftText) : registration?.tool_revision === selected ? registration : undefined
      if (!type) throw new Error("请先选择并读取一个 revision。")
      setPreview({key: previewKey, fact: previewFact(sampleText, type)})
    } catch (cause) { setPreviewError(cause instanceof Error ? cause.message : "样例不可展示") }
  }
  return <div className="grid min-w-0 grid-cols-1 gap-5">
    <div className="flex flex-wrap items-start justify-between gap-3">
      <div><h3 className="font-semibold">工具登记</h3><p className="break-words text-sm text-muted-foreground">配置在起草时冻结，修改需新 version。批准不等于启用，也不授予执行权限。</p></div>
      <Button variant="outline" disabled={pending} onClick={onRefresh}>只读刷新登记</Button>
    </div>
    {loading ? <p role="status">正在读取登记…</p> : null}
    {error ? <Alert variant="destructive"><AlertTitle>需要核对</AlertTitle><AlertDescription>{error}</AlertDescription></Alert> : null}
    <div className="grid min-w-0 grid-cols-1 gap-5 xl:grid-cols-[minmax(12rem,1fr)_minmax(0,2fr)]">
      <Card className="min-w-0"><CardHeader><CardTitle>不可变 revisions</CardTitle></CardHeader><CardContent className="grid min-w-0 gap-2">
        {!loading && registrations.length === 0 ? <p className="break-words text-sm text-muted-foreground">暂无工具登记。</p> : null}
        {registrations.map((item) => <Button key={item.tool_revision} variant={selected === item.tool_revision ? "secondary" : "outline"}
          className="h-auto min-w-0 justify-start whitespace-normal break-all text-left" disabled={pending}
          aria-pressed={selected === item.tool_revision} onClick={() => onSelect(item.tool_revision)}>{item.tool_revision} · {labels[item.state]} · {item.risk}</Button>)}
      </CardContent></Card>
      <Card className="min-w-0"><CardHeader><CardTitle>登记详情与状态事件</CardTitle></CardHeader><CardContent className="min-w-0 space-y-4">
        {registration && registration.tool_revision === selected ? <>
          <div className="flex flex-wrap items-center gap-2"><span className="break-all font-mono">{registration.tool_revision}</span><Badge variant="outline">{labels[registration.state]}</Badge><Badge variant="outline">{registration.risk}</Badge><span>seq {registration.seq}</span></div>
          <Button disabled={pending || needsReview || Boolean(error) || registration.state !== "draft"} onClick={onApprove}>批准此 revision</Button>
          <details><summary className="cursor-pointer rounded-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring">冻结配置（只读）</summary>
            <pre className="mt-2 max-h-80 overflow-auto whitespace-pre-wrap break-all text-xs">{JSON.stringify(Object.fromEntries(draftKeys.map((key) => [key, registration[key as keyof ToolRegistration]])), null, 2)}</pre></details>
          <ol aria-label="登记状态事件" className="space-y-3 text-sm">{registration.events.map((event) => <li key={event.seq} className="min-w-0 rounded-md border p-3">
            <p>#{event.seq} · {labels[event.state]}</p><dl className="grid min-w-0 gap-1 break-all text-xs">
              <div><dt className="inline text-muted-foreground">操作者：</dt><dd className="inline">{event.actor_id}</dd></div>
              <div><dt className="inline text-muted-foreground">认证引用：</dt><dd className="inline">{event.fresh_auth_ref}</dd></div>
              <div><dt className="inline text-muted-foreground">原因：</dt><dd className="inline">{event.reason}</dd></div>
              <div><dt className="inline text-muted-foreground">时间：</dt><dd className="inline">{new Date(event.created_at * 1000).toISOString()}</dd></div>
            </dl></li>)}</ol>
        </> : <p className="break-words text-sm text-muted-foreground">选择 revision 查看服务端配置与事件。</p>}
      </CardContent></Card>
    </div>
    <Card className="min-w-0"><CardHeader><CardTitle>起草新 revision</CardTitle></CardHeader><CardContent className="min-w-0">
      <form className="grid min-w-0 grid-cols-1 gap-3" onSubmit={(event) => {
        event.preventDefault(); setFormError(null)
        try { onCreate(parseToolDraft(draftText)) } catch (cause) { setFormError(cause instanceof Error ? cause.message : "配置无效") }
      }}>
        <p className="break-words text-sm text-muted-foreground">输入正式登记字段。reason 在确认时填写；Gateway 校验才是准入依据。</p>
        <Field className="min-w-0"><FieldLabel htmlFor="tool-draft">登记配置 JSON</FieldLabel>
          <Textarea id="tool-draft" value={draftText} maxLength={65536} spellCheck={false} wrap="off" className="min-h-64 max-h-96 min-w-0 max-w-full resize-y overflow-auto [field-sizing:fixed] font-mono text-xs"
            disabled={pending} onChange={(event) => { setDraftText(event.target.value); setPreview(null) }} /></Field>
        {formError ? <p role="alert" className="break-all text-sm text-destructive">{formError}</p> : null}
        <div><Button type="submit" disabled={pending || needsReview}>起草工具</Button></div>
      </form>
    </CardContent></Card>
    <Card className="min-w-0"><CardHeader><CardTitle>本地样例预览</CardTitle></CardHeader><CardContent className="grid min-w-0 grid-cols-1 gap-3">
      <p className="break-words text-sm text-muted-foreground">本地样例预览，未持久化、未取证、未获授权；来源为本地合成，不是 Gateway 已接受 facts。非法显示说明按同一通用渲染器回退。</p>
      <div className="flex flex-wrap gap-2"><Button variant="outline" aria-pressed={previewSource === "draft"} onClick={() => { setPreviewSource("draft"); setPreview(null) }}>预览编辑中配置</Button>
        <Button variant="outline" disabled={!registration || registration.tool_revision !== selected || pending || Boolean(error)} aria-pressed={previewSource === "selected"} onClick={() => { setPreviewSource("selected"); setPreview(null) }}>预览选中 revision</Button></div>
      <Field className="min-w-0"><FieldLabel htmlFor="tool-sample">样例 data / gaps / observed_at JSON</FieldLabel>
        <Textarea id="tool-sample" value={sampleText} maxLength={65536} spellCheck={false} wrap="off" className="min-h-32 max-h-64 min-w-0 max-w-full resize-y overflow-auto [field-sizing:fixed] font-mono text-xs"
          onChange={(event) => { setSampleText(event.target.value); setPreview(null) }} /></Field>
      <div><Button variant="outline" onClick={showPreview}>生成本地预览</Button></div>
      {previewError ? <p role="alert" className="break-all text-sm text-destructive">{previewError}</p> : null}
      {preview?.key === previewKey ? <div className="min-w-0 rounded-md border p-3" aria-label="本地样例渲染结果"><FactCards facts={[preview.fact]} ids={[preview.fact.fact.fact_id]} /></div> : null}
    </CardContent></Card>
  </div>
}
