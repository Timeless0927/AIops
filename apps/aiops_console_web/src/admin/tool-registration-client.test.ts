import { afterEach, describe, expect, it, vi } from "vitest"
import {
  listToolRegistrations, getToolRegistration, registerTool, approveToolRegistration,
  type ToolDraft,
} from "./tool-registration-client"

afterEach(() => vi.unstubAllGlobals())
describe("tool management HTTP interface", () => {
  it("reads exact revisions and writes draft/approval through CSRF with the server sequence", async () => {
    const registration = {tool_revision: "synthetic.device@1", state: "draft", seq: 7, events: []}
    const fetch = vi.fn()
      .mockResolvedValueOnce(Response.json({tool_registrations: [registration]}))
      .mockResolvedValueOnce(Response.json({tool_registration: registration}))
      .mockResolvedValueOnce(Response.json({csrf_token: "draft-csrf"}))
      .mockResolvedValueOnce(Response.json({tool_registration: registration}, {status: 201}))
      .mockResolvedValueOnce(Response.json({csrf_token: "approve-csrf"}))
      .mockResolvedValueOnce(Response.json({tool_registration: {...registration, state: "approved", seq: 8}}))
    vi.stubGlobal("fetch", fetch)
    const draft: ToolDraft = {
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
}
    expect(await listToolRegistrations()).toEqual([registration])
    expect(await getToolRegistration("a/b@1")).toEqual(registration)
    expect(await registerTool(draft, "review draft")).toEqual(registration)
    expect(await approveToolRegistration("a/b@1", {expected_seq: 7, reason: "approve exact revision"})).toMatchObject({state: "approved", seq: 8})
    expect(fetch.mock.calls[1]).toEqual(["/api/v1/admin/tool-registrations/a%2Fb%401", expect.objectContaining({credentials: "same-origin"})])
    expect(fetch.mock.calls[3]).toEqual(["/api/v1/admin/tool-registrations", expect.objectContaining({
      method: "POST", headers: expect.objectContaining({"X-CSRF-Token": "draft-csrf"}),
      body: JSON.stringify({...draft, reason: "review draft"}),
    })])
    expect(fetch.mock.calls[5]).toEqual(["/api/v1/admin/tool-registrations/a%2Fb%401/approve", expect.objectContaining({
      method: "POST", headers: expect.objectContaining({"X-CSRF-Token": "approve-csrf"}),
      body: JSON.stringify({expected_seq: 7, reason: "approve exact revision"}),
    })])
    expect(fetch.mock.calls.some(([path]) => String(path).includes("/enable"))).toBe(false)
  })

  it.each([[403, "fresh_auth_required"], [409, "tool_conflict"], [500, "tool_write_failed"]])(
    "preserves %s/%s without retrying a mutation", async (status, code) => {
      const fetch = vi.fn().mockResolvedValueOnce(Response.json({csrf_token: "csrf"}))
        .mockResolvedValueOnce(Response.json({request_id: "rejected", error: {code, message: "rejected"}}, {status}))
      vi.stubGlobal("fetch", fetch)
      await expect(approveToolRegistration("device@1", {expected_seq: 2, reason: "check"}))
        .rejects.toMatchObject({status, code, requestId: "rejected"})
      expect(fetch).toHaveBeenCalledTimes(2)
    },
  )
  it("preserves an unknown transport outcome without resending", async () => {
    const fetch = vi.fn().mockResolvedValueOnce(Response.json({csrf_token: "csrf"})).mockRejectedValueOnce(new TypeError("connection closed"))
    vi.stubGlobal("fetch", fetch)
    await expect(approveToolRegistration("device@1", {expected_seq: 2, reason: "check"})).rejects.toThrow("connection closed")
    expect(fetch).toHaveBeenCalledTimes(2)
  })
})
