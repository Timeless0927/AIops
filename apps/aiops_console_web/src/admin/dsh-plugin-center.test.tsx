import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import type { ComponentProps } from "react"
import { renderToStaticMarkup } from "react-dom/server"
import { beforeEach, describe, expect, it, vi } from "vitest"

import { useAdminAction, type AdminAction } from "@/admin/admin-action"
import type { DshPlugin, DshPluginSource } from "@/admin/admin-client"
import { DshPluginCenter, DshPluginCenterView } from "@/admin/dsh-plugin-center"
import { Button } from "@/components/ui/button"

vi.mock("@/admin/admin-action", () => ({useAdminAction: vi.fn()}))
vi.mock("@/components/ui/button", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/components/ui/button")>()
  return {...actual, Button: vi.fn((props: ComponentProps<typeof actual.Button>) => <actual.Button {...props} />)}
})

const source: DshPluginSource = {id: "source-team", url: "https://plugins.example.test/index.json", title: {zh: "团队插件"}, description: null, enabled: true, last_status: "ready", last_error: null, last_fetched_at: 1_700_000_000, created_at: 1_699_999_000, updated_at: 1_700_000_000}
const plugin: DshPlugin = {id: "source-team:@team/dsh-k8s", source_id: "source-team", source_url: "https://plugins.example.test/index.json", source_title: {zh: "团队插件"}, name: "@team/dsh-k8s", title: {zh: "Kubernetes 运维"}, description: {zh: "读取集群事实"}, author: "Platform", homepage: "https://github.com/team/plugins", repository: null, metadata: {}, availability: "listed", created_at: 1_700_000_000, updated_at: 1_700_000_000, versions: [{version: "1.2.0", publish_timestamp: 1_700_000_000, revision_hash: "abcdef1234567890abcdef1234567890abcdef1234567890abcdef1234567890ab", source: {type: "git", commit: "abcdef1234567890"}, engines: {dsh: ">=0.2.0"}, approval: {state: "unapproved", actor_id: null, reason: null, updated_at: null}}]}

beforeEach(() => vi.clearAllMocks())

describe("DshPluginCenterView", () => {
  it("shows trusted sources, exact versions and administrator approval controls", () => {
    const markup = renderToStaticMarkup(<DshPluginCenterView
      sources={[source]}
      plugins={[plugin]}
      audit={[{id: 1, actor_id: "user:admin", target_type: "dsh_plugin", target_id: "source-team:@team/dsh-k8s", action: "dsh_plugin_approve", reason: "reviewed", before: null, after: null, result: "success", request_id: "req-1", created_at: 1_700_000_000}]}
      pending={false} error={null} onAddSource={vi.fn()} onRefresh={vi.fn()} onToggleSource={vi.fn()} onApproval={vi.fn()}
    />)
    expect(markup).toContain("团队插件")
    expect(markup).toContain("@team/dsh-k8s")
    expect(markup).toContain("v1.2.0")
    expect(markup).toContain("允许版本")
    expect(markup).toContain("HTTPS")
    expect(markup).toContain("dsh_plugin_approve")
    expect(markup).toContain("批准 Host 插件意味着信任其运行时代码")
    expect(markup).toContain("不表示已安装或加载")
  })
})

describe("DshPluginCenter confirmation", () => {
  it.each([
    {state: "unapproved" as const, button: "允许版本", approved: true},
    {state: "approved" as const, button: "撤销允许", approved: false},
  ])("confirms $button with the exact version and operation boundary", ({state, button, approved}) => {
    const requestAction = vi.fn<(action: AdminAction) => void>()
    vi.mocked(useAdminAction).mockReturnValue(requestAction)
    const client = new QueryClient()
    client.setQueryData(["dsh-plugin-sources"], [source])
    client.setQueryData(["dsh-plugins"], [{...plugin, versions: plugin.versions.map((version) => ({...version, approval: {...version.approval, state}}))}])
    client.setQueryData(["admin-audit"], [])
    renderToStaticMarkup(<QueryClientProvider client={client}><DshPluginCenter /></QueryClientProvider>)
    const control = vi.mocked(Button).mock.calls.map(([props]) => props)
      .find((props) => renderToStaticMarkup(<>{props.children}</>).includes(button))
    expect(control?.onClick).toBeTypeOf("function")
    control?.onClick?.({} as never)
    expect(requestAction).toHaveBeenCalledTimes(1)
    const action = requestAction.mock.calls[0][0]
    expect(action.summary).toContain("@team/dsh-k8s@1.2.0")
    expect(action.summary).not.toContain("[object Object]")
    expect(action.destructive).toBe(!approved)
    if (approved) {
      expect(action.summary).toContain("信任其在共享 dsh 运行时执行的代码")
      expect(action.summary).toContain("共享运行时不隔离恶意 Host 插件")
      expect(action.summary).toContain("不表示已安装或加载")
      expect(action.summary).toContain("不授予业务操作权限")
    } else {
      expect(action.summary).toContain("不卸载插件")
      expect(action.summary).toContain("不会自动停止已运行的代码")
    }
    client.clear()
  })
})

describe("Plugin Center display snapshots", () => {
  const renderPlugin = (value: DshPlugin) => renderToStaticMarkup(<DshPluginCenterView sources={[source]} plugins={[value]} audit={[]} pending={false} error={null} onAddSource={vi.fn()} onRefresh={vi.fn()} onToggleSource={vi.fn()} onApproval={vi.fn()} />)
  it("shows canonical declaration labels and inline bitmaps without external links", () => {
    const value: DshPlugin = {...plugin, icon: "data:image/png;base64,iVBORw==", metadata_format: "format1", index_metadata: {categories: {ops: {title: "运维"}}, labels: {reviewed: {title: "已审查"}}, sortKeys: {}}, metadata: {category: "ops", labels: ["reviewed"], keywords: ["<script>hostile</script>"], sortKeys: {}}}
    const markup = renderPlugin(value)
    expect(markup).toContain("分类：运维")
    expect(markup).toContain("标签：已审查")
    expect(markup).toContain('src="data:image/png;base64,iVBORw=="')
    expect(markup).toContain("&lt;script&gt;hostile&lt;/script&gt;")
    expect(markup).not.toContain('<a ')
    expect(markup).not.toContain('<script>hostile')
  })
  it.each(["https://cdn.invalid/icon.png", "data:image/svg+xml;base64,PHN2Zz4=", "data:image/png;base64,abc", "data:image/png;base64," + "A".repeat(43692)])("falls back without requesting unsupported icon %s", (icon) => {
    const markup = renderPlugin({...plugin, icon})
    expect(markup).toContain("插件图标占位")
    expect(markup).not.toContain('<img ')
  })
  it("keeps opaque historical metadata visibly distinct", () => {
    const markup = renderPlugin({...plugin, metadata_format: "legacy", index_metadata: null, metadata: {old: {claim: "unchanged"}}})
    expect(markup).toContain("历史元数据快照")
    expect(markup).toContain("unchanged")
  })
})
