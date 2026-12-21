import { useState } from "react"
import { useQuery, useQueryClient } from "@tanstack/react-query"
import { CircleCheckIcon, CircleXIcon, ImageIcon, PlusIcon, RefreshCwIcon } from "lucide-react"

import {
  addDshPluginSource,
  getAdminAudit,
  getDshPluginSources,
  getDshPlugins,
  refreshDshPluginSource,
  setDshPluginSourceEnabled,
  setDshPluginApproval,
  type AdminAuditEntry,
  type DshPlugin,
  type DshPluginSource,
} from "@/admin/admin-client"
import { useAdminAction } from "@/admin/admin-action"
import { FormDialog } from "@/admin/admin-shared"
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Field, FieldLabel } from "@/components/ui/field"
import { Input } from "@/components/ui/input"

function localized(value: string | Record<string, string> | null | undefined) {
  if (!value) return ""
  if (typeof value === "string") return value
  return value.zh || value.en || Object.values(value)[0] || ""
}

export function DshPluginCenter() {
  const queryClient = useQueryClient()
  const requestAction = useAdminAction()
  const sources = useQuery({queryKey: ["dsh-plugin-sources"], queryFn: getDshPluginSources, retry: false})
  const plugins = useQuery({queryKey: ["dsh-plugins"], queryFn: getDshPlugins, retry: false})
  const audit = useQuery({queryKey: ["admin-audit"], queryFn: getAdminAudit, retry: false})
  const [pending, setPending] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const run = async (work: () => Promise<unknown>) => {
    setPending(true)
    setError(null)
    try {
      await work()
      await Promise.all([
        queryClient.invalidateQueries({queryKey: ["dsh-plugin-sources"]}),
        queryClient.invalidateQueries({queryKey: ["dsh-plugins"]}),
        queryClient.invalidateQueries({queryKey: ["admin-audit"]}),
      ])
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "dsh 插件中心操作失败")
      throw cause
    } finally {
      setPending(false)
    }
  }
  if (sources.isPending || plugins.isPending || audit.isPending) return <div className="py-10 text-center text-sm text-muted-foreground" role="status">正在加载 dsh 插件中心</div>
  if (sources.isError || plugins.isError || audit.isError) return <div className="py-10 text-center text-sm text-destructive">无法读取 dsh 插件中心</div>
  return <DshPluginCenterView
    sources={sources.data} plugins={plugins.data} audit={audit.data.filter((entry) => entry.target_type.startsWith("dsh_plugin"))} pending={pending} error={error}
    onAddSource={(url) => requestAction({title: "添加 dsh 插件索引", summary: `将信任并保存索引 ${url}。`, run: (reason) => run(() => addDshPluginSource(url, reason))})}
    onRefresh={(id) => requestAction({title: "刷新 dsh 插件索引", summary: "将重新读取该索引并更新可选版本。", run: (reason) => run(() => refreshDshPluginSource(id, reason))})}
    onToggleSource={(source) => requestAction({title: source.enabled ? "停用 dsh 插件索引" : "启用 dsh 插件索引", summary: `${source.enabled ? "停用" : "启用"} ${source.url}。`, destructive: source.enabled, run: (reason) => run(() => setDshPluginSourceEnabled(source.id, !source.enabled, reason))})}
    onApproval={(plugin, version, approved) => requestAction({
      title: approved ? "允许 dsh 插件版本" : "撤销 dsh 插件版本",
      summary: approved
        ? `允许 ${plugin.name}@${version.version} 进入企业插件清单。批准 Host 插件意味着信任其在共享 dsh 运行时执行的代码；共享运行时不隔离恶意 Host 插件。此操作仅记录批准，不表示已安装或加载，也不授予业务操作权限。`
        : `撤销 ${plugin.name}@${version.version} 的批准。此操作不卸载插件，也不会自动停止已运行的代码。`,
      destructive: !approved,
      run: (reason) => run(() => setDshPluginApproval(plugin.id, version.version, approved, version.revision_hash, reason)),
    })}
  />
}

export function DshPluginCenterView({
  sources, plugins, audit, pending, error, onAddSource, onRefresh, onToggleSource, onApproval,
}: {
  sources: DshPluginSource[]
  plugins: DshPlugin[]
  audit: AdminAuditEntry[]
  pending: boolean
  error: string | null
  onAddSource: (url: string) => void
  onRefresh: (id: string) => void
  onToggleSource: (source: DshPluginSource) => void
  onApproval: (plugin: DshPlugin, version: DshPlugin["versions"][number], approved: boolean) => void
}) {
  return <div className="flex min-w-0 flex-col gap-7">
    {error ? <Alert variant="destructive"><AlertTitle>dsh 插件中心操作失败</AlertTitle><AlertDescription>{error}</AlertDescription></Alert> : null}
    <section className="flex flex-col gap-4" aria-labelledby="dsh-plugin-sources-heading">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div><h2 id="dsh-plugin-sources-heading" className="text-base font-semibold">可信插件索引</h2><p className="mt-1 text-sm text-muted-foreground">只允许管理员添加 HTTPS 索引；索引内容只用于发现和审查，不会在 Gateway 内执行。</p></div>
        <AddSourceDialog pending={pending} onAdd={onAddSource} />
      </div>
      <div className="divide-y border-y">{sources.map((source) => <SourceRow key={source.id} source={source} pending={pending} onRefresh={onRefresh} onToggle={onToggleSource} />)}{sources.length === 0 ? <div className="py-8 text-center text-sm text-muted-foreground">尚未添加插件索引</div> : null}</div>
    </section>
    <section className="flex flex-col gap-4" aria-labelledby="dsh-plugins-heading">
      <div><h2 id="dsh-plugins-heading" className="text-base font-semibold">插件清单</h2><p className="mt-1 text-sm text-muted-foreground">管理员按精确版本允许或撤销插件。批准 Host 插件意味着信任其运行时代码，不表示已安装或加载。revision 仅是索引元数据指纹，实际安装仍需校验包完整性。</p></div>
      <div className="divide-y border-y">{plugins.map((plugin) => <PluginRow key={plugin.id} plugin={plugin} pending={pending} onApproval={onApproval} />)}{plugins.length === 0 ? <div className="py-8 text-center text-sm text-muted-foreground">刷新索引后显示插件</div> : null}</div>
    </section>
    <section aria-labelledby="dsh-plugin-audit-heading"><h2 id="dsh-plugin-audit-heading" className="text-base font-semibold">插件治理审计</h2><div className="mt-3 divide-y border-y">{audit.slice(0, 20).map((entry) => <div key={entry.id} className="grid gap-1 py-3 text-xs lg:grid-cols-[10rem_12rem_1fr_10rem]"><span>{entry.action}</span><span>{entry.actor_id}</span><span>{entry.reason}</span><span>{entry.result} · {entry.request_id}</span></div>)}{audit.length === 0 ? <div className="py-8 text-center text-sm text-muted-foreground">暂无插件审计记录</div> : null}</div></section>
  </div>
}

function AddSourceDialog({pending, onAdd}: {pending: boolean; onAdd: (url: string) => void}) {
  return <FormDialog trigger={<><PlusIcon data-icon="inline-start" />添加索引</>} title="添加 dsh 插件索引" description="输入受信任的 HTTPS JSON 索引 URL。" submitLabel="添加" pending={pending} onSubmit={(form) => onAdd(String(form.get("url") || ""))}>
    <Field><FieldLabel htmlFor="dsh-index-url">索引 URL</FieldLabel><Input id="dsh-index-url" name="url" type="url" placeholder="https://example.com/dsh/index.json" required /></Field>
  </FormDialog>
}

function SourceRow({source, pending, onRefresh, onToggle}: {source: DshPluginSource; pending: boolean; onRefresh: (id: string) => void; onToggle: (source: DshPluginSource) => void}) {
  const state = source.last_status === "ready" ? "ready" : source.last_status === "failed" ? "failed" : "never"
  return <div className="flex flex-col gap-2 py-4 lg:flex-row lg:items-center"><div className="min-w-0 flex-1"><div className="flex flex-wrap items-center gap-2"><span className="font-medium">{localized(source.title) || source.url}</span><Badge variant={!source.enabled ? "destructive" : state === "ready" ? "positive" : state === "failed" ? "destructive" : "secondary"}>{!source.enabled ? "已停用" : state === "ready" ? "已读取" : state === "failed" ? "读取失败" : "未读取"}</Badge></div><div className="mt-1 break-all text-xs text-muted-foreground">{source.url}</div>{source.last_error ? <div className="mt-1 text-xs text-destructive">{source.last_error}</div> : null}</div><div className="flex gap-2"><Button type="button" size="sm" variant="outline" disabled={pending} onClick={() => onToggle(source)}>{source.enabled ? "停用" : "启用"}</Button><Button type="button" size="sm" variant="outline" disabled={pending || !source.enabled} onClick={() => onRefresh(source.id)}><RefreshCwIcon />刷新</Button></div></div>
}

export function PluginIcon({icon, label}: {icon?: string | null; label: string}) {
  const [failed, setFailed] = useState<string | null>(null)
  let safe = false
  if (icon && icon.length <= 43740 && /^data:image\/(png|jpeg|webp);base64,(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/.test(icon)) {
    try { safe = atob(icon.split(",")[1]).length <= 32768 } catch { safe = false }
  }
  return safe && icon && failed !== icon
    ? <img src={icon} alt={`插件图标：${label}`} className="size-9 shrink-0 object-contain" onError={() => setFailed(icon)} />
    : <span role="img" aria-label={`插件图标占位：${label}`} className="inline-flex size-9 shrink-0 items-center justify-center rounded border"><ImageIcon aria-hidden="true" className="size-5" /></span>
}

function PluginMetadata({plugin}: {plugin: DshPlugin}) {
  const declarations = plugin.index_metadata
  const canonical = plugin.metadata_format === "format1" && declarations
  const metadata = plugin.metadata
  const category = typeof metadata.category === "string" ? metadata.category : null
  const labels = Array.isArray(metadata.labels) ? metadata.labels.filter((x): x is string => typeof x === "string").slice(0, 20) : []
  const declarationTitle = (group: "categories" | "labels", key: string) => canonical && Object.hasOwn(declarations[group], key)
    ? localized(declarations[group][key].title) || key : key
  return <div className="mt-3 min-w-0 text-xs">
    {!canonical ? <p className="text-muted-foreground">历史元数据快照，尚未经当前格式校验；成功刷新后显示规范元数据。</p> : <div className="flex flex-wrap gap-2" aria-label="插件元数据">
      {category ? <Badge variant="outline">分类：{declarationTitle("categories", category).slice(0, 200)}</Badge> : null}
      {labels.map((label) => <Badge key={label} variant="secondary">标签：{declarationTitle("labels", label).slice(0, 200)}</Badge>)}
    </div>}
    <details className="mt-2"><summary className="cursor-pointer rounded focus-visible:outline-2">元数据快照</summary><pre className="mt-2 max-h-64 overflow-auto whitespace-pre-wrap break-all rounded border p-2">{JSON.stringify({metadata: plugin.metadata, declarations: plugin.index_metadata ?? null}, null, 2).slice(0, 8000)}</pre></details>
    {plugin.icon && !plugin.icon.startsWith("data:") ? <p className="mt-2 break-all text-muted-foreground">图标引用（未加载）：{plugin.icon.slice(0, 2000)}</p> : null}
  </div>
}

function PluginRow({plugin, pending, onApproval}: {plugin: DshPlugin; pending: boolean; onApproval: (plugin: DshPlugin, version: DshPlugin["versions"][number], approved: boolean) => void}) {
  return <article className="min-w-0 py-5"><div className="flex flex-col gap-3 lg:flex-row lg:items-start"><div className="min-w-0 flex-1"><div className="flex flex-wrap items-center gap-2"><PluginIcon icon={plugin.icon} label={localized(plugin.title) || plugin.name} /><h3 className="break-all font-medium">{localized(plugin.title) || plugin.name}</h3><Badge variant="outline">{plugin.name}</Badge>{plugin.availability === "withdrawn" ? <Badge variant="destructive">索引已撤下</Badge> : null}{plugin.author ? <span className="text-xs text-muted-foreground">{plugin.author}</span> : null}</div><p className="mt-1 text-sm text-muted-foreground">{localized(plugin.description) || "无描述"}</p><div className="mt-2 break-all text-xs text-muted-foreground">来源索引：{plugin.source_url}{plugin.homepage ? <span className="ml-3">主页：{plugin.homepage}</span> : null}{plugin.repository?.url ? <span className="ml-3">仓库：{String(plugin.repository.url)}</span> : null}</div><PluginMetadata plugin={plugin} /></div></div><div className="mt-4 divide-y rounded-md border">{plugin.versions.map((version) => <div key={version.version} className="flex flex-col gap-3 px-3 py-3 sm:flex-row sm:items-center"><div className="min-w-0 flex-1"><div className="flex flex-wrap items-center gap-2"><span className="font-medium">v{version.version}</span><Badge variant={version.approval.state === "approved" ? "positive" : version.approval.state === "revoked" ? "destructive" : version.approval.state === "withdrawn" ? "destructive" : "secondary"}>{version.approval.state === "approved" ? "已允许" : version.approval.state === "revoked" ? "已撤销" : version.approval.state === "withdrawn" ? "已撤下" : "未审查"}</Badge><span className="text-xs text-muted-foreground">{String(version.source.type)}{version.source.commit ? ` · commit ${String(version.source.commit)}` : version.source.registry ? ` · registry ${String(version.source.registry)}` : " · npm default registry"}{version.source.path ? ` · path ${String(version.source.path)}` : ""}</span><span className="text-xs text-muted-foreground">revision {version.revision_hash.slice(0, 12)}</span></div>{version.engines.dsh ? <div className="mt-1 text-xs text-muted-foreground">dsh 兼容：{String(version.engines.dsh)}</div> : null}</div><Button type="button" size="sm" variant="outline" disabled={pending || version.approval.state === "withdrawn"} onClick={() => onApproval(plugin, version, version.approval.state !== "approved")}>{version.approval.state === "approved" ? <><CircleXIcon />撤销允许</> : <><CircleCheckIcon />允许版本</>}</Button></div>)}</div></article>
}
