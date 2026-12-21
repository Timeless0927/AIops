import { renderToStaticMarkup } from "react-dom/server"
import { describe, expect, it } from "vitest"
import { parseResourceTypeDraft, ResourceTypeRegistrationView } from "./resource-type-registration"
import type { ResourceTypeRegistration } from "./resource-type-registration-client"

const draft = parseResourceTypeDraft(JSON.stringify({
  type_id: "synthetic.device", version: 1, location: "provider", discovery: "manual", environment_source: "binding",
  identity_schema: {type: "object", properties: {device: {type: "string", minLength: 1}}, required: ["device"], additionalProperties: false},
  identity_key: ["device"], fingerprint_projection: "baseline_v1", fingerprint_fields: [], instance_anchor: null,
  display: {label: "设备", icon: "network", category: "网络", title: "{identity.device}", subtitle: "{environment}",
    list_fields: [], detail_fields: []},
}))
const registration: ResourceTypeRegistration = {...draft, type_revision: "synthetic.device@1", created_by: "admin",
  created_at: 1, state: "draft", seq: 4,
  events: [{seq: 4, state: "draft", actor_id: "admin", fresh_auth_ref: "fresh-draft", reason: "<script>literal</script>", created_at: 1}]}
const props = {registrations: [registration], registration, selected: registration.type_revision, pending: false,
  loading: false, error: null, needsReview: false, onSelect: () => {}, onRefresh: () => {}, onCreate: () => {}, onApprove: () => {}}

describe("resource registration public view", () => {
  it("shows the immutable configuration and ordered server events as text", () => {
    const html = renderToStaticMarkup(<ResourceTypeRegistrationView {...props} />)
    expect(html).toContain("冻结配置（只读）")
    expect(html).toContain("fresh-draft")
    expect(html).toContain("seq 4")
    expect(html).toContain("&lt;script&gt;literal&lt;/script&gt;")
    expect(html).not.toContain("<script>")
    expect(html).toContain("样例预览，未持久化、未获授权")
    expect(html).not.toContain(">启用<")
  })
  it.each(["approved", "enabled", "disabled", "revoked"] as const)("does not offer approval for %s", (state) => {
    const html = renderToStaticMarkup(<ResourceTypeRegistrationView {...props} registration={{...registration, state}} />)
    expect(html).toMatch(/<button[^>]*disabled=""[^>]*>批准此 revision<\/button>/)
    if (state === "approved") expect(html).toContain("已批准（未启用）")
  })
  it.each([{needsReview: true}, {pending: true}, {error: "不可读"}])("blocks approval while current state is unconfirmed: %j", (change) => {
    const html = renderToStaticMarkup(<ResourceTypeRegistrationView {...props} {...change} />)
    expect(html).toMatch(/<button[^>]*disabled=""[^>]*>批准此 revision<\/button>/)
  })
  it("allows a new immutable revision but excludes owner fields and legacy projection", () => {
    expect(parseResourceTypeDraft(JSON.stringify(draft))).toEqual(draft)
    for (const change of [{reason: "hidden"}, {state: "enabled"}, {version: true}, {fingerprint_projection: "legacy_k8s_v1"}, {identity_key: []}]) {
      expect(() => parseResourceTypeDraft(JSON.stringify({...draft, ...change}))).toThrow()
    }
    expect(() => parseResourceTypeDraft("{")).toThrow()
    expect(() => parseResourceTypeDraft(" ".repeat(65537))).toThrow()
  })
})
