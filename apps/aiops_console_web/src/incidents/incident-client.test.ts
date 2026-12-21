import { afterEach, describe, expect, it, vi } from "vitest"

import { getIncidentWorkbench, listInvestigationEvents, type InvestigationEvent, type Workbench, type RecommendedAction } from "./incident-client"

const event = (id: number, content: string): InvestigationEvent => ({
  id,
  investigation_id: "investigation-1",
  type: "human_input.assertion",
  actor_id: "sre-1",
  payload: {content},
  created_at: id,
})

describe("Incident client", () => {
  afterEach(() => vi.unstubAllGlobals())

  it("preserves null observation, attempt finish and action expiry from the Workbench read", async () => {
    const step: Workbench["evidence_steps"][number] = {
      id: "attempt-1", sequence: 1, purpose: "读取 Deployment", source: "k8s",
      scope: {cluster_id: "prod", namespace: "shop", workload_kind: "Deployment", workload_name: "checkout"},
      state: "running", result: null, impact: "取证未完成", evidence_references: [], missing_guidance: "尚无观测",
      observed_at: null, expires_at: null, attempt_started_at: 1730000000, attempt_finished_at: null,
    }
    const recommendation: RecommendedAction = {
      id: "recommendation-1", version: 1, summary: "待补证据", change_intent: "generic",
      target: {cluster_id: "prod", namespace: "shop", workload_kind: "Deployment", workload_name: "checkout",
        deployment_target_id: "target-1", resource_binding_id: "binding-1", binding_revision: 1},
      evidence_step_ids: [step.id], safeguards: [], gate: {status: "incomplete", reasons: ["尚无观测"]},
      hash: "a".repeat(64), stale: false, expires_at: null, action_reference: null, action_display: null, resource_target: null, action_constraints: null,
    }
    const fetch = vi.fn().mockResolvedValue(new Response(JSON.stringify({evidence_steps: [step], recommended_actions: [recommendation]})))
    vi.stubGlobal("fetch", fetch)
    const view = await getIncidentWorkbench("incident-1")
    expect(view.evidence_steps).toEqual([step])
    expect(view.recommended_actions).toEqual([recommendation])
    expect(fetch).toHaveBeenCalledTimes(1)
    expect(fetch.mock.calls[0][1].method).toBeUndefined()
  })

  it("loads every Investigation Event page before returning history", async () => {
    const fetch = vi.fn()
      .mockResolvedValueOnce(new Response(JSON.stringify({request_id: "r1", events: [event(200, "page one")], next_cursor: 200, has_more: true})))
      .mockResolvedValueOnce(new Response(JSON.stringify({request_id: "r2", events: [event(201, "page two")], next_cursor: 201, has_more: false})))
    vi.stubGlobal("fetch", fetch)

    const page = await listInvestigationEvents("investigation-1")

    expect(page.events.map(({id}) => id)).toEqual([200, 201])
    expect(fetch).toHaveBeenNthCalledWith(2, "/api/v1/investigations/investigation-1/events?after=200&limit=200", expect.anything())
  })
})
