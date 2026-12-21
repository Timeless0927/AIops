import { useState } from "react"
import { useQueryClient } from "@tanstack/react-query"
import { GitPullRequestCreateIcon, RefreshCwIcon, SendIcon } from "lucide-react"
import { Link } from "react-router"

import type { ChangeRequest } from "@/changes/change-client"
import { canPlan, ChangePlanningStatus, isPlanningWriteUncertain, planningErrorReceipt, planningWriteError } from "./change-planning"
import { useChangePlanningWrites } from "./change-planning-writes"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Textarea } from "@/components/ui/textarea"
import { MonoValue } from "@/prototype/shared"
import {
  ChangeRequestGovernance,
  jsonValue,
  refreshChangeRequestViews,
  statusLabel,
} from "./change-request-governance"
import { SecureInputForm } from "./secure-input-form"

const validationStatusLabel = {
  pending: "验证中",
  succeeded: "验证通过",
  failed: "验证失败",
}

const operationLabel = {
  create: "创建",
  patch: "修改",
  delete: "删除",
}

export function ChangeRequestsSection({
  incidentId,
  changeRequests,
  canManage,
  showComposer = true,
}: {
  incidentId: string
  changeRequests: ChangeRequest[]
  canManage: boolean
  showComposer?: boolean
}) {
  const queryClient = useQueryClient()
  const [desiredOutcome, setDesiredOutcome] = useState("")
  const [changeContext, setChangeContext] = useState("")
  const [clarification, setClarification] = useState("")
  const [clarifyingId, setClarifyingId] = useState("")
  const [clarifyingRevision, setClarifyingRevision] = useState("")
  const [refreshing, setRefreshing] = useState(false)
  const refreshChangeViews = () => refreshChangeRequestViews(queryClient, incidentId)
  const writes = useChangePlanningWrites(incidentId, refreshChangeViews, (intent) => {
    if (intent.action === "submit") {
      setDesiredOutcome("")
      setChangeContext("")
    } else if (intent.action === "input") {
      setClarification("")
      setClarifyingId("")
      setClarifyingRevision("")
    }
  })
  const writeNotice = (target: string) => {
    const state = writes.state(target)
    if (!state?.error) return null
    const receipt = planningErrorReceipt(state.error)
    return <div className="mt-2 space-y-2 text-xs" role="alert">
      <p className="text-destructive">{planningWriteError(state.error)}</p>
      {receipt ? <Link className="underline" to={`/changes/${encodeURIComponent(receipt.changeRequestId)}`}>查看已保存的变更请求</Link> : null}
      {target === "submit" && isPlanningWriteUncertain(state.error) && canManage ? <Button type="button" size="sm" variant="outline" onClick={() => writes.retrieve(target)}>
        重取原提交回执
      </Button> : null}
    </div>
  }

  return <section aria-labelledby="changes-title">
    <header className="flex items-center gap-3 border-b p-4">
      <GitPullRequestCreateIcon className="size-5 text-muted-foreground" />
      <div>
        <h2 id="changes-title" className="text-base font-semibold">变更请求</h2>
        <p className="mt-1 text-xs text-muted-foreground">{changeRequests.length} 个请求</p>
      </div>
      <Button type="button" className="ml-auto" variant="ghost" size="sm" disabled={refreshing} onClick={async () => {
        setRefreshing(true)
        try { await refreshChangeViews() } finally { setRefreshing(false) }
      }}><RefreshCwIcon />刷新变更状态</Button>
    </header>
    <div className="space-y-3 p-4">
      {changeRequests.map((changeRequest) => {
        const revision = changeRequest.active_revision
        return <article key={changeRequest.id} className="rounded-md border p-3">
          <div className="flex flex-wrap items-start gap-2">
            <div className="min-w-0 flex-1">
              <div className="font-medium break-words">{changeRequest.desired_outcome}</div>
              {changeRequest.context ? <div className="mt-1 text-xs text-muted-foreground break-words">{changeRequest.context}</div> : null}
            </div>
            <Badge variant={changeRequest.status === "needs_input" ? "outline" : "secondary"}>{statusLabel[changeRequest.status]}</Badge>
            {revision ? <Badge variant="outline">v{revision.number}</Badge> : null}
          </div>
          <ChangePlanningStatus planning={changeRequest.planning} />
          {writeNotice(changeRequest.id)}
          {canPlan(changeRequest, "retry", canManage) ? <div className="mt-3 flex items-center justify-end gap-2">
            <Button variant="outline" size="sm" disabled={writes.blocked(changeRequest.id)} onClick={() => writes.retry(changeRequest.id)}>
              <RefreshCwIcon />重试规划
            </Button>
          </div> : null}
          {revision?.question ? <div className="mt-3 border-l-2 pl-3 text-sm">
            <div className="font-medium">{revision.question}</div>
            {canPlan(changeRequest, "input", canManage) ? <form className="mt-2 flex flex-col gap-2 sm:flex-row" onSubmit={(event) => {
              event.preventDefault()
              if (clarifyingRevision === revision.id) writes.input(changeRequest.id, clarification, revision.id)
            }}>
              <Textarea
                value={clarifyingId === changeRequest.id && clarifyingRevision === revision.id ? clarification : ""}
                disabled={writes.blocked(changeRequest.id)}
                onFocus={() => {
                  if (clarifyingId !== changeRequest.id || clarifyingRevision !== revision.id) {
                    setClarifyingId(changeRequest.id)
                    setClarifyingRevision(revision.id)
                    setClarification("")
                  }
                }}
                onChange={(event) => { setClarifyingId(changeRequest.id); setClarifyingRevision(revision.id); setClarification(event.target.value) }}
                aria-label="变更请求补充输入"
                maxLength={4000}
                required
              />
              <Button className="sm:self-end" type="submit" disabled={clarifyingId !== changeRequest.id || clarifyingRevision !== revision.id || !clarification.trim() || writes.blocked(changeRequest.id)}>
                <SendIcon />提交
              </Button>
            </form> : null}
          </div> : null}
          {revision?.plan ? <div className="mt-3 space-y-3 text-sm">
            <div className="flex flex-wrap items-center gap-2">
              <span className="font-medium">{revision.plan.summary}</span>
              {revision.validation ? <Badge variant={revision.validation.status === "failed" ? "destructive" : "outline"}>
                {validationStatusLabel[revision.validation.status]}
              </Badge> : null}
            </div>
            {revision.plan.changes.map((change, index) => {
              const validation = revision.validation?.changes.find((item) => item.ordinal === index + 1)
              const result = validation?.result
              return <div key={`${revision.id}:${index}`} className="grid min-w-0 gap-2 border-l-2 pl-3 text-xs">
                <div className="flex min-w-0 flex-wrap items-center gap-2">
                  <Badge variant="outline">{operationLabel[change.operation]}</Badge>
                  <MonoValue>{change.target.api_version} · {change.target.kind} · {change.target.namespace ?? "cluster"}/{change.target.name}</MonoValue>
                </div>
                <div className="text-muted-foreground">验证：{change.post_checks.map((check) => check.type).join(" · ")}</div>
                {validation?.policy_error ? <div role="alert" className="break-words text-destructive">
                  <MonoValue>{validation.policy_error.code}</MonoValue> · {validation.policy_error.message}
                </div> : null}
                {result ? <div className="min-w-0 border-t pt-2">
                  <dl className="grid gap-1 sm:grid-cols-2">
                    <div><dt className="text-muted-foreground">UID</dt><dd><MonoValue>{result.live.uid ?? "new object"}</MonoValue></dd></div>
                    <div><dt className="text-muted-foreground">ResourceVersion</dt><dd><MonoValue>{result.live.resource_version ?? "new object"}</MonoValue></dd></div>
                  </dl>
                  <div className="mt-2 grid gap-2">
                    {result.dry_run.diff.length ? result.dry_run.diff.map((entry, diffIndex) => <div key={`${entry.path}:${diffIndex}`} className="grid min-w-0 gap-1 border-t pt-2 sm:grid-cols-[minmax(0,0.8fr)_minmax(0,1fr)_minmax(0,1fr)]">
                      <div className="min-w-0"><Badge variant="outline">{entry.op}</Badge><MonoValue>{entry.path || "/"}</MonoValue></div>
                      <pre className="min-w-0 whitespace-pre-wrap break-all text-muted-foreground">{jsonValue(entry.before)}</pre>
                      <pre className="min-w-0 whitespace-pre-wrap break-all">{jsonValue(entry.after)}</pre>
                    </div>) : <div className="text-muted-foreground">API Server 未产生对象差异</div>}
                  </div>
                  <div className="mt-2 truncate text-muted-foreground" title={result.dry_run.hash}>Diff hash · <MonoValue>{result.dry_run.hash}</MonoValue></div>
                </div> : null}
              </div>
            })}
          </div> : null}
          <ChangeRequestGovernance
            incidentId={incidentId}
            changeRequest={changeRequest}
            canManage={canManage}
          />
        </article>
      })}
      {canManage && showComposer && !writes.blocked("submit") ? <SecureInputForm onCreated={(placeholder) => {
        setChangeContext((current) => [current.trim(), placeholder].filter(Boolean).join("\n"))
      }} /> : null}
      {canManage && showComposer ? <form className="grid gap-3 border-t pt-4" onSubmit={(event) => { event.preventDefault(); writes.create(desiredOutcome, changeContext) }}>
        <label className="grid gap-1.5 text-sm font-medium">
          期望结果
          <Textarea value={desiredOutcome} disabled={writes.blocked("submit")} onChange={(event) => setDesiredOutcome(event.target.value)} maxLength={2000} required />
        </label>
        <label className="grid gap-1.5 text-sm font-medium">
          背景信息
          <Textarea value={changeContext} disabled={writes.blocked("submit")} onChange={(event) => setChangeContext(event.target.value)} maxLength={4000} />
        </label>
        <div className="flex items-center justify-end gap-3">
          <Button type="submit" disabled={!desiredOutcome.trim() || writes.blocked("submit")}><GitPullRequestCreateIcon />创建变更请求</Button>
        </div>
        {writeNotice("submit")}
      </form> : null}
    </div>
  </section>
}
