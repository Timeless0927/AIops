import { describe, expect, it } from "vitest"

import type { InvestigationEvent } from "@/incidents/incident-client"
import { appendInvestigationEvents } from "./investigation-event-state"

const event = (id: number, content: string): InvestigationEvent => ({
  id,
  investigation_id: "investigation-1",
  type: "human_input.assertion",
  actor_id: "sre-1",
  payload: {content},
  created_at: id,
})

describe("Investigation Event cache", () => {
  it("appends immutable events in cursor order without duplicates", () => {
    expect(appendInvestigationEvents([event(1, "original")], [event(2, "next"), event(1, "changed")])).toEqual([
      event(1, "original"),
      event(2, "next"),
    ])
  })

  it("preserves nullable acquisition fields and never rewrites a historical event on replay", () => {
    const historical: InvestigationEvent = {...event(1, ""), type: "evidence_step.changed",
      payload: {id: "old-step", state: "succeeded", observed_at: 1730000000, expires_at: 1730000300}}
    const running: InvestigationEvent = {...event(2, ""), type: "evidence_step.changed",
      payload: {id: "new-step", state: "running", observed_at: null, expires_at: null,
        attempt_started_at: 1730000001, attempt_finished_at: null, result: null, evidence_references: []}}
    const result = appendInvestigationEvents([historical, running], [
      {...running, payload: {...running.payload, observed_at: 0, expires_at: 0}}, historical,
    ])
    expect(result).toEqual([historical, running])
    expect(result[0].payload).not.toHaveProperty("attempt_started_at")
    expect(result[1].payload).toHaveProperty("observed_at", null)
    expect(result[1].payload).toHaveProperty("attempt_finished_at", null)
  })
})
