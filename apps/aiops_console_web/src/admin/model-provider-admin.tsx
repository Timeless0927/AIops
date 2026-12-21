import { useRef, useState } from "react"
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import { FlaskConicalIcon, PencilIcon, RefreshCwIcon, Trash2Icon } from "lucide-react"

import {
  deleteModelProvider,
  getModelProviderDetail,
  type ModelProviderDetail,
  type ModelProviderSave,
  saveModelProvider,
  testModelProvider,
} from "@/admin/admin-client"
import { useAdminAction } from "@/admin/admin-action"
import { FormDialog } from "@/admin/admin-shared"
import { ApiError } from "@/api/transport"
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Field, FieldLabel } from "@/components/ui/field"
import { Input } from "@/components/ui/input"
import { Select, SelectContent, SelectGroup, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"


type ModelProviderForm = Omit<ModelProviderSave, "reason">
const pollLimit = 60

export function ModelProviderAdmin() {
  const queryClient = useQueryClient()
  const requestAction = useAdminAction()
  const reads = useRef(0)
  const paused = useRef(false)
  const detail = useQuery({
    queryKey: ["model-provider"],
    queryFn: async () => {
      reads.current += 1
      try {
        return await getModelProviderDetail()
      } catch (error) {
        paused.current = true
        throw error
      }
    },
    retry: false,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
    refetchInterval: (query) => !paused.current && query.state.status === "success"
      && query.state.data?.verification.state === "verifying" && reads.current < pollLimit ? 1000 : false,
  })
  const refresh = () => {
    paused.current = true
    void detail.refetch()
  }
  const mutation = useMutation({
    mutationFn: (work: () => Promise<unknown>) => work(),
    retry: false,
    onSuccess: () => {
      reads.current = 0
      paused.current = false
      return queryClient.invalidateQueries({queryKey: ["model-provider"]})
    },
  })

  if (detail.isPending) return <div className="py-10 text-center text-sm text-muted-foreground" role="status">正在加载模型配置</div>
  if (detail.isError) return <Alert variant="destructive">
    <AlertTitle>无法读取模型配置</AlertTitle>
    <AlertDescription>
      <p>已停止自动刷新，请手动刷新状态；不会重新提交测试或保存配置。</p>
      <Button type="button" variant="outline" disabled={detail.isFetching} onClick={refresh}><RefreshCwIcon />刷新状态</Button>
    </AlertDescription>
  </Alert>

  return <ModelProviderAdminView
    detail={detail.data}
    pending={mutation.isPending}
    refreshing={detail.isFetching}
    pollingPaused={detail.data.verification.state === "verifying" && (paused.current || reads.current >= pollLimit)}
    onRefresh={refresh}
    error={mutation.error ? modelProviderReason(mutation.error instanceof ApiError ? mutation.error.code : "request_failed") : null}
    onSave={(body) => requestAction({
      title: "保存 Model Provider revision",
      summary: `将保存 ${body.model} 的新配置 revision，保存后需要重新测试模型可用性。`,
      run: (reason) => mutation.mutateAsync(() => saveModelProvider({...body, reason})),
    })}
    onTest={() => {
      const revision = detail.data.configuration_revision
      if (revision) requestAction({
        title: "测试 Model Provider",
        summary: `将验证精确配置 revision ${revision} 的连通性与模型可用性。`,
        run: (reason) => mutation.mutateAsync(() => testModelProvider(revision, reason)),
      })
    }}
    onDelete={() => {
      const revision = detail.data.configuration_revision
      if (revision) requestAction({
        title: "删除 Model Provider",
        summary: `将删除配置 revision ${revision}，依赖此配置的模型推理将不可用。`,
        destructive: true,
        run: (reason) => mutation.mutateAsync(() => deleteModelProvider(revision, reason)),
      })
    }}
  />
}


export function ModelProviderAdminView({
  detail,
  pending,
  error,
  refreshing = false,
  pollingPaused = false,
  onRefresh,
  onSave,
  onTest,
  onDelete,
}: {
  detail: ModelProviderDetail
  pending: boolean
  error: string | null
  refreshing?: boolean
  pollingPaused?: boolean
  onRefresh: () => void
  onSave: (body: ModelProviderForm) => void
  onTest: () => void
  onDelete: () => void
}) {
  const [scope, setScope] = useState<"external" | "cluster_internal">(
    detail.configuration?.endpoint_scope ?? "external",
  )
  const configuration = detail.configuration
  const revision = detail.configuration_revision
  const reasons = [...new Set([detail.verification.reason_code, detail.availability.reason_code].filter((code): code is string => Boolean(code)))]

  return <div className="flex min-w-0 flex-col gap-6">
    {error ? <Alert variant="destructive"><AlertTitle>模型配置操作失败</AlertTitle><AlertDescription>{error}</AlertDescription></Alert> : null}
    {pollingPaused ? <Alert role="status">
      <AlertTitle>已停止自动刷新</AlertTitle>
      <AlertDescription>本次自动刷新已暂停，验证可能仍在进行。请手动刷新状态；不会重新提交测试或保存配置。</AlertDescription>
    </Alert> : null}

    <section className="grid gap-4 border-y py-4 md:grid-cols-3" aria-label="Model Provider 状态">
      <StatusItem label="Readiness" value={detail.readiness === "ready" ? "已就绪" : "未就绪"} positive={detail.readiness === "ready"} />
      <StatusItem label="Verification" value={verificationLabel(detail.verification.state)} positive={detail.verification.state === "verified"} />
      <StatusItem label="Availability" value={availabilityLabel(detail.availability.state)} positive={detail.availability.state === "available"} />
      <div className="space-y-2 md:col-span-3">
        <StatusItem label="dsh 模型运行状态" value={({unconfigured: "未配置", unverified: "待验证", activating: "正在激活", ready: "已就绪", unavailable: "不可用"})[detail.runtime.state]} positive={detail.readiness === "ready" && detail.runtime.state === "ready"} />
        <p className="break-all text-xs text-muted-foreground">当前配置版本：{revision ?? "尚未配置"}</p>
        <p className="break-all text-xs text-muted-foreground">dsh 当前激活版本：{detail.runtime.active_model_revision ?? "尚未激活"}</p>
      </div>
      {configuration ? <div className="min-w-0 md:col-span-3 text-sm">
        <span className="font-medium">{configuration.model}</span>
        <span className="ml-2 break-all text-muted-foreground">{configuration.endpoint}</span>
        <span className="ml-2 text-muted-foreground">{configuration.endpoint_scope} · {configuration.timeout_seconds}s</span>
      </div> : <div className="text-sm text-muted-foreground md:col-span-3">尚未配置</div>}
      {reasons.length ? <div className="text-xs text-muted-foreground md:col-span-3">{reasons.map((code) => <p key={code}>{modelProviderReason(code)}</p>)}</div> : null}
    </section>

    <div className="flex flex-wrap gap-2">
      <FormDialog
        trigger={<><PencilIcon data-icon="inline-start" />编辑 Model Provider</>}
        title="编辑 Model Provider"
        description="修改 endpoint、模型或凭据并创建新 revision。"
        submitLabel="保存 revision"
        pending={pending}
        onSubmit={(form) => onSave({
          endpoint: String(form.get("endpoint") || ""),
          endpoint_scope: scope,
          model: String(form.get("model") || ""),
          timeout_seconds: Number(form.get("timeout_seconds")),
          api_key: String(form.get("api_key") || ""),
          expected_revision: revision,
        })}
      >
        <Field><FieldLabel htmlFor="model-endpoint-scope">Endpoint scope</FieldLabel><Select value={scope} onValueChange={(value) => setScope(value as typeof scope)}><SelectTrigger id="model-endpoint-scope" className="w-full"><SelectValue /></SelectTrigger><SelectContent><SelectGroup><SelectItem value="external">external</SelectItem><SelectItem value="cluster_internal">cluster-internal</SelectItem></SelectGroup></SelectContent></Select></Field>
        <Field><FieldLabel htmlFor="model-endpoint">Endpoint</FieldLabel><Input id="model-endpoint" name="endpoint" type="url" defaultValue={configuration?.endpoint ?? ""} required /></Field>
        <Field><FieldLabel htmlFor="model-name">Model</FieldLabel><Input id="model-name" name="model" defaultValue={configuration?.model ?? ""} required /></Field>
        <Field><FieldLabel htmlFor="model-timeout">Timeout</FieldLabel><Input id="model-timeout" name="timeout_seconds" type="number" min="5" max="120" defaultValue={configuration?.timeout_seconds ?? 30} required /></Field>
        <Field><FieldLabel htmlFor="model-api-key">API key</FieldLabel><Input id="model-api-key" name="api_key" type="password" autoComplete="new-password" required /></Field>
      </FormDialog>
      <Button type="button" variant="outline" disabled={!revision || pending || detail.verification.state === "verifying"} onClick={onTest}><FlaskConicalIcon />测试</Button>
      <Button type="button" variant="outline" disabled={pending || refreshing} onClick={onRefresh}><RefreshCwIcon />{refreshing ? "正在刷新状态" : "刷新状态"}</Button>
      <Button type="button" variant="destructive" disabled={!revision || pending} onClick={onDelete}><Trash2Icon />删除</Button>
    </div>
  </div>
}


function StatusItem({label, value, positive}: {label: string; value: string; positive: boolean}) {
  return <div className="flex min-w-0 items-center justify-between gap-3"><span className="text-sm text-muted-foreground">{label}</span><Badge variant={positive ? "positive" : "secondary"}>{value}</Badge></div>
}

function verificationLabel(state: ModelProviderDetail["verification"]["state"]) {
  return ({not_applicable: "不适用", unverified: "未验证", verifying: "验证中", verified: "已验证", failed: "失败", stale: "已过期"})[state]
}

function availabilityLabel(state: ModelProviderDetail["availability"]["state"]) {
  return ({available: "可用", degraded: "降级", unavailable: "不可用"})[state]
}

function modelProviderReason(code: string) {
  const labels: Record<string, string> = {
    not_configured: "尚未配置模型提供方。",
    test_required: "请显式测试当前模型配置。",
    configuration_changed: "配置已变更，需要重新测试。",
    authentication_failed: "模型凭据验证失败，请检查配置。",
    rate_limited: "模型提供方请求受限，请稍后手动刷新状态。",
    timeout: "模型验证或请求超时，请检查连接后重试。",
    provider_unavailable: "模型提供方暂时不可用。",
    provider_rejected: "模型提供方拒绝了当前配置，请检查模型和访问权限。",
    invalid_response: "模型提供方响应无效，请检查配置。",
    owner_unavailable: "模型配置服务暂时不可用，请稍后重试。",
    revision_conflict: "配置已被更新，请刷新状态后重新核对。",
    operation_conflict: "已有模型配置操作正在进行，请刷新状态后再操作。",
    fresh_auth_required: "请重新认证后确认本次操作。",
    runtime_busy: "分析或验证仍在进行，本次配置操作未自动重试。",
    runtime_unavailable: "模型运行服务暂不可用，请稍后刷新状态。",
    provider_not_ready: "当前模型尚未就绪，请检查配置并显式测试。",
    model_revision_mismatch: "模型版本已变化，请刷新状态后重新核对。",
    model_target_not_allowed: "此模型地址尚未获部署准入，请联系管理员核对。",
    invalid_configuration: "模型配置无效，请检查地址、模型和超时设置。",
  }
  return Object.hasOwn(labels, code) ? labels[code] : "模型状态或操作暂时不可用，请刷新状态或联系管理员。"
}
