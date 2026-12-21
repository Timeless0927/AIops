import { renderToStaticMarkup } from "react-dom/server"
import { describe, expect, it } from "vitest"

import { ChangeGovernanceHistory, RecoveryCorrelationFacts, ResolutionBasisFacts } from "@/reports/report-page"

describe("RecoveryCorrelationFacts", () => {
  it("renders the frozen recovery and resolved webhook correlation", () => {
    const markup = renderToStaticMarkup(<dl><RecoveryCorrelationFacts facts={{
      recovery_observations: [{
        id: "recovery-1",
        observed_at: 1_000,
        stabilizes_at: 1_300,
        resolved_at: 1_300,
        resolved_webhook_request_id: "alertmanager-resolved-1",
      }],
    }} /></dl>)

    expect(markup).toContain("recovery-1")
    expect(markup).toContain("alertmanager-resolved-1")
    expect(markup).toContain("300 秒")
  })
})

describe("ChangeGovernanceHistory", () => {
  it("renders approval, execution, rollback, reconciliation, and transition details", () => {
    const markup = renderToStaticMarkup(<ChangeGovernanceHistory changeRequests={[{
      id: "change-1",
      desired_outcome: "Restore checkout availability",
      submitted_by: "user-1",
      created_at: 1_000,
      phases: [{
        id: "phase-1",
        sequence: 1,
        status: "effect_observed",
        revisions: [{
          id: "revision-1", number: 1, status: "validating",
          plan: {
            summary: "Restart checkout through an annotation rollout",
            changes: [{
              operation: "patch",
              target: {kind: "Deployment", namespace: "payments", name: "checkout-api"},
            }],
          },
        }],
        approval: {
          approver_id: "approver-1",
          reason: "reviewed exact diff",
          rollback_policy: "rollback_completed",
          approved_at: 1_001,
        },
        execution: {
          id: "execution-1",
          actor_id: "approver-1",
          reason: "restore service",
          status: "unknown_outcome",
          completed_at: 1_302,
          steps: [
            {
              id: "step-forward", direction: "forward", command_id: "command-1",
              status: "succeeded", change: {
                operation: "patch",
                target: {kind: "Deployment", namespace: "payments", name: "checkout-api"},
              },
            },
            {
              id: "step-rollback", direction: "rollback", command_id: "command-2",
              status: "failed", change: {
                operation: "patch",
                target: {kind: "Deployment", namespace: "payments", name: "checkout-api"},
              },
              result: {error_code: "post_check_failed", error_message: "readiness failed"},
            },
          ],
          reconciliations: [{
            id: "reconciliation-1", classification: "effect_observed", state: "accepted",
            evidence_sha256: "a".repeat(64), accepted_by: "approver-1",
            acceptance_reason: "effect confirmed",
          }],
        },
      }],
      events: [{id: 1, type: "change_request.reconciliation_observed", created_at: 1_303}],
    }]} />)

    expect(markup).toContain("Phase Approval")
    expect(markup).toContain("Plan revisions")
    expect(markup).toContain("Revision 1")
    expect(markup).toContain("Restart checkout through an annotation rollout")
    expect(markup).toContain("reviewed exact diff")
    expect(markup).toContain("rollback")
    expect(markup).toContain("post_check_failed")
    expect(markup).toContain("effect_observed")
    expect(markup).toContain("effect confirmed")
    expect(markup).toContain("change_request.reconciliation_observed")
  })
})

describe("ResolutionBasisFacts", () => {
  it("renders frozen manual confirmation and the all-failed AI limitation as read-only facts", () => {
    const markup = renderToStaticMarkup(<ResolutionBasisFacts report={{resolution_basis: "manual_confirmation",
      resolution_basis_record: {type: "manual_confirmation", record_id: "resolution-exact", actor_id: "real-user",
        reason: "服务负责人确认恢复", evidence_refs: ["existing-fact"], source_revision: 7, resolved_revision: 8,
        incident_cycle: null, created_at: 1000}, facts: {ai_conclusion: "AI 调查未产出有效结论"}}} />)
    for (const value of ["人工确认解决", "解决依据（只读）", "resolution-exact", "real-user", "服务负责人确认恢复", "existing-fact", "7 → 8", "AI 调查未产出有效结论"]) expect(markup).toContain(value)
    expect(markup).not.toMatch(/<(input|textarea|button)/)
    expect(markup).not.toContain("告警信号稳定恢复")
  })
  it("preserves frozen signal recovery and does not fabricate a basis for historical publications", () => {
    const signal = renderToStaticMarkup(<ResolutionBasisFacts report={{resolution_basis: "signal_recovery",
      resolution_basis_record: {type: "signal_recovery", record_id: "recovery-precise", evidence_revision: 4, resolved_at: 1000}, facts: {}}} />)
    expect(signal).toContain("告警信号稳定恢复")
    expect(signal).toContain("recovery-precise")
    expect(signal).not.toContain("AI 结论限制")
    const legacy = renderToStaticMarkup(<ResolutionBasisFacts report={{facts: {}}} />)
    expect(legacy).toContain("历史版本未记录解决依据")
    expect(legacy).not.toContain("人工确认解决")
  })
})
