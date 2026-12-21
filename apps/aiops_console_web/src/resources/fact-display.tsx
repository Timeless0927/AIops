import { AlertTriangleIcon, CircleAlertIcon, InfoIcon } from "lucide-react"
import { Badge } from "@/components/ui/badge"
import { Card } from "@/components/ui/card"
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table"
import { projectFactDisplay, type AcceptedFact, type FactCell, type FactContext } from "./fact-display-model"
export { projectFactDisplay } from "./fact-display-model"
export type { AcceptedFact, FactContext, FactReference, FactProjection } from "./fact-display-model"

function Value({value}: {value: FactCell}) {
  const text = <span className={`whitespace-pre-wrap break-all ${value.format === "mono" ? "font-mono" : ""}`}>{value.text}</span>
  if (value.text.length > 240) return <details className="min-w-0"><summary className="cursor-pointer rounded-sm break-all focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring">{value.text.slice(0, 240)}… 展开内容</summary>{text}</details>
  return value.format === "badge" ? <Badge variant="outline" className="h-auto max-w-full whitespace-normal break-all">{text}</Badge> : text
}
function Severity({level}: {level: "info" | "warning" | "critical" | null}) {
  if (!level) return null
  const Icon = level === "critical" ? CircleAlertIcon : level === "warning" ? AlertTriangleIcon : InfoIcon
  return <span className="inline-flex items-center gap-1 text-xs"><Icon aria-hidden="true" className="size-3 shrink-0" />{({info: "提示", warning: "警告", critical: "严重"})[level]}</span>
}
export function FactReferences({context, currentInputId}: {context: FactContext; currentInputId?: string}) {
  const labels = {same_input: "本轮采集", historical: "历史复用", unknown: "引用归属未知"}
  return <ul aria-label="事实引用与来源" className="space-y-1 break-all text-xs text-muted-foreground">
    {context.references.map((ref) => <li key={ref.fact_id}>{ref.fact_id} · {ref.relation === "same_input" && (!currentInputId || context.input_operation_id !== currentInputId || ref.origin_input_id !== currentInputId) ? "原输入采集" : labels[ref.relation]} · 原采集输入：{ref.origin_input_id ?? "未知"} · 原观测时间：{ref.observed_at ?? "未留存"}</li>)}
  </ul>
}
export function FactCards({facts, ids, context, currentInputId, loading = false, error = false}: {
  facts: readonly AcceptedFact[]; ids: readonly string[]; context?: FactContext; currentInputId?: string; loading?: boolean; error?: boolean
}) {
  const byId = new Map(facts.map((item) => [item.fact.fact_id, item]))
  return <div aria-label="工具事实展示" className="grid min-w-0 max-w-full gap-3 text-sm">
    {context ? <FactReferences context={context} currentInputId={currentInputId} /> : null}
    {loading ? <p role="status">正在读取展示数据…</p> : null}
    {error ? <p role="alert">展示数据暂不可读，请只读刷新核对。</p> : null}
    {[...new Set(ids)].map((id) => {
      const item = error ? undefined : byId.get(id)
      if (!item) return <p key={id} className="break-all text-xs text-muted-foreground">{id} · 未获取展示数据</p>
      const model = projectFactDisplay(item)
      return <Card key={id} className="min-w-0 gap-3 p-3" aria-label={`工具事实 ${id}`}>
        <h4 className="break-all font-medium">{model.title}</h4>
        <Severity level={model.level} />
        {model.summary ? <p className="whitespace-pre-wrap break-all text-xs">{model.summary}</p> : null}
        <dl className="grid min-w-0 gap-2 text-xs sm:grid-cols-2">{model.metadata.map((field) => <div key={field.label} className="min-w-0"><dt className="text-muted-foreground">{field.label}</dt><dd><Value value={{text: field.value, format: "text"}} /></dd></div>)}</dl>
        {model.sections.map((section, index) => <section key={index} className="min-w-0 space-y-2" aria-label={section.title || `${section.type} 内容`}>
          {section.title ? <h5 className="break-all text-xs font-medium">{section.title}</h5> : null}
          {section.type === "text" ? <div><Severity level={section.levels[0]} /><Value value={section.rows[0][0]} /></div> : <div className="max-w-full overflow-x-auto [&>[data-slot=table-container]]:overflow-visible focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring" tabIndex={0} aria-label={`${section.title || section.type} 表格，可横向滚动`}>
            <Table className={section.type === "series" ? "min-w-[440px]" : "min-w-[280px]"}><TableHeader><TableRow>{section.headings.map((heading, i) => <TableHead key={i} scope="col" className="whitespace-normal break-all">{heading}</TableHead>)}<TableHead scope="col">严重程度</TableHead></TableRow></TableHeader>
              <TableBody>{section.rows.map((row, i) => <TableRow key={i}>{row.map((value, j) => <TableCell key={j} className="max-w-64 whitespace-normal align-top"><Value value={value} /></TableCell>)}<TableCell><Severity level={section.levels[i] ?? null} /></TableCell></TableRow>)}</TableBody></Table>
          </div>}
          {section.omitted ? <p className="text-xs text-muted-foreground">已省略 {section.omitted} 行；显示范围不完整，末值为已展示范围末值。</p> : null}
        </section>)}
        {model.fallback !== null ? <pre className="max-h-80 overflow-auto whitespace-pre-wrap break-all text-xs">{model.fallback}</pre> : null}
      </Card>
    })}
  </div>
}
