import { BoxIcon, CpuIcon, DatabaseIcon, GlobeIcon, HardDriveIcon, NetworkIcon, ServerIcon } from "lucide-react"

import { Badge } from "@/components/ui/badge"
import { cn } from "@/lib/utils"
import { projectResourceDisplay, type DisplayResource, type DisplayResourceType } from "./resource-display-model"

export { projectResourceDisplay } from "./resource-display-model"
export type { DisplayResource, DisplayResourceType } from "./resource-display-model"

const icons = {server: ServerIcon, network: NetworkIcon, database: DatabaseIcon, box: BoxIcon,
  cpu: CpuIcon, globe: GlobeIcon, "hard-drive": HardDriveIcon}
const availabilityLabels = {available: "可用", unavailable: "不可用", unknown: "可用性未知", unbound: "未绑定"}

function DisplayText({value, mono = false}: {value: string; mono?: boolean}) {
  const className = cn("min-w-0 whitespace-pre-wrap break-all", mono && "font-mono")
  if (value.length <= 240) return <span className={className}>{value}</span>
  return <details className={className}>
    <summary className="cursor-pointer rounded-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring">
      {value.slice(0, 240)}… <span className="text-muted-foreground">展开全文</span>
    </summary>
    <span>{value}</span>
  </details>
}

/** Presentation only. Callers own selection, URL/server state and Gateway authorization. */
export function ResourceDisplay({resource, resourceTypes, detail = false, className}: {
  resource: DisplayResource
  resourceTypes: readonly DisplayResourceType[]
  detail?: boolean
  className?: string
}) {
  const model = projectResourceDisplay(resource, resourceTypes, detail)
  const Icon = icons[model.icon]
  const candidate = model.reference.kind === "candidate"
  const status = model.availability
  return <div className={cn("grid min-w-0 gap-2 text-sm", className)}>
    <div className="flex min-w-0 items-start gap-2">
      <Icon aria-hidden="true" className="mt-0.5 size-4 shrink-0" />
      <div className="min-w-0 flex-1 font-medium"><DisplayText value={model.title} /></div>
    </div>
    {model.subtitle ? <div className="min-w-0 text-xs text-muted-foreground"><DisplayText value={model.subtitle} /></div> : null}
    <div className="flex min-w-0 flex-wrap items-start gap-2">
      <Badge variant="outline" className="h-auto max-w-full whitespace-normal break-all">{model.label}</Badge>
      {model.category ? <span className="min-w-0 break-all text-xs text-muted-foreground">{model.category}</span> : null}
      {candidate ? <Badge variant="secondary">候选 · 不可选择</Badge> : null}
      {model.bindingState ? <Badge variant="outline">{model.bindingState === "bound" ? "已绑定" : "未绑定"}</Badge> : null}
      {status ? <Badge variant={status === "available" ? "positive" : status === "unavailable" ? "warning" : "outline"}>{availabilityLabels[status]}</Badge> : null}
    </div>
    <dl className="grid min-w-0 gap-2 text-xs sm:grid-cols-2">
      {[
        {label: candidate ? "Candidate ID" : "Target ID", value: model.reference.id},
        ...(model.reference.kind === "candidate" && model.reference.historicalTargetId
          ? [{label: "历史 Target ID（不可选择）", value: model.reference.historicalTargetId}] : []),
        {label: "资源类型 revision", value: resource.resource_type ?? "未登记"},
        {label: "Environment", value: resource.environment},
        {label: "Team", value: resource.context.team_name ?? "未绑定"},
        {label: "Service", value: resource.context.service_name ?? "未绑定"},
      ].map((field) => <div key={field.label} className="min-w-0">
        <dt className="text-muted-foreground">{field.label}</dt><dd><DisplayText value={field.value} /></dd>
      </div>)}
      {model.fields.map((field, index) => <div key={index} className="min-w-0">
        <dt className="min-w-0 text-muted-foreground"><DisplayText value={field.label} /></dt>
        <dd className="min-w-0">{field.format === "badge" && field.value.length <= 240
          ? <Badge variant="outline" className="h-auto max-w-full whitespace-normal break-all">{field.value}</Badge>
          : <DisplayText value={field.value} mono={["mono", "number", "bytes", "duration", "timestamp"].includes(field.format)} />}</dd>
      </div>)}
    </dl>
    {model.fallback ? <p className="text-xs text-muted-foreground">暂无匹配的有效显示说明，显示原始身份字段。</p> : null}
    {status ? <p className="text-xs text-muted-foreground">目录可用性不代表资源健康、工具就绪或操作授权。</p> : null}
  </div>
}
