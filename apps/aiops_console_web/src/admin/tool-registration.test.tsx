import { renderToStaticMarkup } from "react-dom/server"
import { describe, expect, it } from "vitest"
import { parseToolDraft, ToolRegistrationView } from "./tool-registration"
import type { ToolRegistration } from "./tool-registration-client"

const draft = parseToolDraft(JSON.stringify({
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
}))
const registration: ToolRegistration = {...draft, tool_revision: "ui3_status_sample@1", input_limits: null, action_display: null, created_by: "admin",
  created_at: 1, state: "draft", seq: 4,
  events: [{seq: 4, state: "draft", actor_id: "admin", fresh_auth_ref: "fresh-draft", reason: "<script>literal</script>", created_at: 1}]}
const props = {registrations: [registration], registration, selected: registration.tool_revision, pending: false,
  loading: false, error: null, needsReview: false, onSelect: () => {}, onRefresh: () => {}, onCreate: () => {}, onApprove: () => {}}

describe("tool registration public view", () => {
  it("shows the immutable configuration and ordered server events as text", () => {
    const html = renderToStaticMarkup(<ToolRegistrationView {...props} />)
    expect(html).toContain("冻结配置（只读）")
    expect(html).toContain("fresh-draft")
    expect(html).toContain("seq 4")
    expect(html).toContain("&lt;script&gt;literal&lt;/script&gt;")
    expect(html).not.toContain("<script>")
    expect(html).toContain("本地样例预览，未持久化、未取证、未获授权")
    expect(html).not.toContain(">启用<")
  })
  it.each(["approved", "enabled", "disabled", "revoked"] as const)("does not offer approval for %s", (state) => {
    const html = renderToStaticMarkup(<ToolRegistrationView {...props} registration={{...registration, state}} />)
    expect(html).toMatch(/<button[^>]*disabled=""[^>]*>批准此 revision<\/button>/)
    if (state === "approved") expect(html).toContain("已批准（未启用）")
  })
  it.each([{needsReview: true}, {pending: true}, {error: "不可读"}])("blocks approval while current state is unconfirmed: %j", (change) => {
    const html = renderToStaticMarkup(<ToolRegistrationView {...props} {...change} />)
    expect(html).toMatch(/<button[^>]*disabled=""[^>]*>批准此 revision<\/button>/)
  })
  it("allows a new immutable revision but excludes owner fields and legacy projection", () => {
    expect(parseToolDraft(JSON.stringify(draft))).toEqual(draft)
    for (const change of [{reason: "hidden"}, {state: "enabled"}, {version: true}, {risk: "mutate"}, {identity_key: []}]) {
      expect(() => parseToolDraft(JSON.stringify({...draft, ...change}))).toThrow()
    }
    expect(() => parseToolDraft("{")).toThrow()
    expect(() => parseToolDraft(" ".repeat(65537))).toThrow()
  })
})
