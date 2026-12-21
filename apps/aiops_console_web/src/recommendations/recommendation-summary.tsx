import { Badge } from "@/components/ui/badge"
import type { RecommendedAction } from "@/incidents/incident-client"

const formats = new Set(["text", "mono", "badge", "number", "bytes", "duration", "timestamp", "boolean"])
const forbidden = new Set(["__proto__", "prototype", "constructor"])

function Text({value}: {value: string}) {
  const style = "min-w-0 whitespace-pre-wrap break-all"
  return value.length > 240 ? <details className={style}>
    <summary className="cursor-pointer rounded-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring">
      {value.slice(0, 240)}… <span className="text-muted-foreground">展开全文</span>
    </summary>
    <span>{value}</span>
  </details> : <span className={style}>{value}</span>
}

function valueText(value: unknown): string {
  if (value === undefined) return "未提供"
  return typeof value === "string" ? value || "（空字符串）" : JSON.stringify(value) ?? "未提供"
}

function Field({label, value}: {label: string; value: string}) {
  return <div className="min-w-0"><dt className="text-muted-foreground"><Text value={label} /></dt>
    <dd className="min-w-0"><Text value={value} /></dd></div>
}

/** Pure Workbench presentation. Frozen metadata never supplies approval or execution authority. */
export function RecommendationSummary({recommendation}: {recommendation: RecommendedAction}) {
  const display = recommendation.action_display
  const target = recommendation.resource_target
  const constraints = recommendation.action_constraints
  const reference = recommendation.action_reference
  const arguments_ = reference?.arguments ?? {}
  const fields = display?.argument_fields ?? []
  const supported = (field: typeof fields[number]) => formats.has(field.format)
    && /^[A-Za-z_][A-Za-z0-9_]*$/.test(field.field) && !forbidden.has(field.field)
  const fallback = fields.some((field) => !supported(field))
  const declared = fields.filter(supported)
  const names = [...new Set([...declared.map((field) => field.field), ...Object.keys(arguments_)])]

  return <div className="mt-3 grid min-w-0 gap-4 text-xs">
    <section aria-label="登记操作" className="min-w-0">
      <h4 className="font-medium">操作</h4>
      {display ? <div className="mt-1 grid min-w-0 gap-1">
        <Text value={display.label} /><Text value={display.description} />
      </div> : <p className="mt-1 text-muted-foreground">未获取登记动作信息</p>}
      {reference ? <dl className="mt-1"><Field label="动作 revision" value={reference.action_revision} /></dl>
        : <p className="mt-1 text-muted-foreground">普通指导，未关联登记动作</p>}
    </section>
    <section aria-label="冻结资源目标" className="min-w-0">
      <h4 className="font-medium">目标</h4>
      {target ? <dl className="mt-1 grid min-w-0 gap-2 sm:grid-cols-2">
        {Object.entries(target.identity).map(([key, value]) => <Field key={key} label={key} value={value} />)}
        <Field label="资源类型 revision" value={target.resource_type} />
        <Field label="Environment" value={target.environment} />
        <Field label="Target ID" value={target.target_id} />
        <Field label="Service ID" value={target.service_id} />
        <Field label="Team ID" value={target.team_id} />
        <Field label="Binding ID" value={target.binding_id} />
        <Field label="Binding revision" value={String(target.binding_revision)} />
      </dl> : <div className="mt-1 grid min-w-0 gap-1 text-muted-foreground">
        <p>未获取可核对的冻结目标</p>
        <dl><Field label="原建议范围（旧字段）" value={[
          recommendation.target.cluster_id, recommendation.target.namespace,
          recommendation.target.workload_kind, recommendation.target.workload_name ?? "未解析",
        ].join(" / ")} /></dl>
      </div>}
    </section>
    <section aria-label="动作参数" className="min-w-0">
      <h4 className="font-medium">参数</h4>
      {!reference ? <p className="mt-1 text-muted-foreground">未关联登记动作，参数未知</p>
        : names.length ? <dl className="mt-1 grid min-w-0 gap-2 sm:grid-cols-2">
          {names.map((name) => {
            const field = declared.find((item) => item.field === name)
            const value = Object.hasOwn(arguments_, name) ? arguments_[name] : undefined
            return <div key={name} className="min-w-0">
              <dt className="text-muted-foreground"><Text value={field?.label ?? name} /></dt>
              <dd className={`min-w-0 ${field?.format === "mono" ? "font-mono" : ""}`}>
                {field?.format === "badge" ? <Badge variant="outline" className="h-auto max-w-full whitespace-normal break-all">
                  <Text value={valueText(value)} />
                </Badge> : <Text value={valueText(value)} />}
              </dd>
            </div>
          })}
        </dl> : <p className="mt-1 text-muted-foreground">无参数</p>}
      {fallback ? <p className="mt-1 text-muted-foreground">无法应用显示说明，保留原始参数。</p> : null}
    </section>
    <section aria-label="风险与恢复" className="min-w-0">
      <h4 className="font-medium">风险与恢复</h4>
      {constraints ? <dl className="mt-1 grid min-w-0 gap-2 sm:grid-cols-2">
        <Field label="风险" value={constraints.risk === "mutate" ? "变更操作" : "风险未知"} />
        <Field label="可逆性" value={constraints.reversible === false ? "不可逆" : "可逆性未知"} />
        <Field label="回滚" value={constraints.rollback === "none" ? "未提供回滚" : "回滚信息未知"} />
        <Field label="登记的执行后检查类型" value={constraints.post_check === "annotation_and_rollout"
          ? "annotation_and_rollout" : "检查类型未知"} />
      </dl> : <p className="mt-1 text-muted-foreground">风险与恢复信息未知</p>}
      {!target ? <p className="mt-1 text-muted-foreground">Environment 未知</p> : null}
    </section>
    <section aria-label="预期影响" className="min-w-0">
      <h4 className="font-medium">预期影响</h4>
      <dl className="mt-1 grid min-w-0 gap-2">
        <Field label="登记影响说明（模板原文）" value={display?.impact_template ?? "未获取登记影响说明"} />
        <Field label="检查说明" value={display?.post_check ?? "未提供检查说明"} />
      </dl>
    </section>
    <section aria-label="模型说明" className="min-w-0">
      <h4 className="font-medium">模型说明</h4><Text value={recommendation.summary} />
    </section>
    <p className="text-muted-foreground">仅展示建议；自动执行关闭。证据完整不等于批准或执行授权。</p>
    {recommendation.gate.status !== "complete" ? <p className="text-warning">证据不足，不能据此批准或执行。</p> : null}
  </div>
}
