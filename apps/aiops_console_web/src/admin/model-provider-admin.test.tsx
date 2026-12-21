import { useRef, type ComponentProps, type ReactElement } from "react"
import { renderToStaticMarkup } from "react-dom/server"
import { beforeEach, describe, expect, it, vi } from "vitest"

vi.mock("react", async (original) => ({
  ...await original<typeof import("react")>(),
  useRef: vi.fn(<T,>(value: T) => ({current: value})),
}))
vi.mock("@tanstack/react-query", () => ({useQuery: vi.fn(), useMutation: vi.fn(), useQueryClient: vi.fn()}))
vi.mock("@/admin/admin-client", () => ({getModelProviderDetail: vi.fn(), saveModelProvider: vi.fn(), testModelProvider: vi.fn(), deleteModelProvider: vi.fn()}))
vi.mock("@/admin/admin-action", () => ({useAdminAction: vi.fn()}))

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import { getModelProviderDetail, saveModelProvider, testModelProvider, deleteModelProvider, type ModelProviderDetail } from "@/admin/admin-client"
import { useAdminAction } from "@/admin/admin-action"
import { ApiError } from "@/api/transport"
import { ModelProviderAdmin, ModelProviderAdminView } from "@/admin/model-provider-admin"

const ready: ModelProviderDetail = {
  readiness: "ready",
  configuration_revision: "model-provider:revision-1",
  configuration: {
    endpoint: "https://models.example.test/v1", endpoint_scope: "external", model: "ops-model", timeout_seconds: 30, credential_configured: true,
  },
  verification: {operation_id: "verify:1", state: "verified", revision: "model-provider:revision-1", checked_at: 1_700_000_000, reason_code: null},
  availability: {state: "available", observed_at: 1_700_000_000, reason_code: null},
  runtime: {state: "ready", active_model_revision: "model-provider:revision-1", runtime_epoch: "runtime:1"},
}
const verifying: ModelProviderDetail = {...ready, verification: {...ready.verification, state: "verifying"}, runtime: {...ready.runtime, state: "activating"}}

function queryOptions() {
  const options = vi.mocked(useQuery).mock.calls.at(-1)![0]
  const queryFn = options.queryFn
  if (typeof queryFn !== "function") throw new Error("expected model detail reader")
  return {
    read: () => queryFn({} as never),
    interval: options.refetchInterval as (query: {state: {status: "success" | "error"; data: ModelProviderDetail}}) => number | false,
    options,
  }
}

function setup(detail = ready, mutationError: Error | null = null) {
  const reads = {current: 0}
  const paused = {current: false}
  const refetch = vi.fn(async () => { await queryOptions().read() })
  const invalidateQueries = vi.fn(async () => { await queryOptions().read() })
  const requestAction = vi.fn<ReturnType<typeof useAdminAction>>()
  vi.mocked(getModelProviderDetail).mockResolvedValue(detail)
  vi.mocked(useAdminAction).mockReturnValue(requestAction)
  vi.mocked(useQueryClient).mockReturnValue({invalidateQueries} as never)
  vi.mocked(useQuery).mockReturnValue({data: detail, isPending: false, isError: false, isFetching: false, refetch} as never)
  vi.mocked(useMutation).mockImplementation(((options: {
    mutationFn: (work: () => Promise<unknown>) => Promise<unknown>
    onSuccess: () => Promise<unknown>
  }) => ({
    isPending: false,
    error: mutationError,
    mutateAsync: async (work: () => Promise<unknown>) => {
      const result = await options.mutationFn(work)
      await options.onSuccess()
      return result
    },
  })) as never)
  return {
    refetch, invalidateQueries, requestAction,
    render: () => {
      vi.mocked(useRef).mockReturnValueOnce(reads)
      vi.mocked(useRef).mockReturnValueOnce(paused)
      return ModelProviderAdmin() as ReactElement<ComponentProps<typeof ModelProviderAdminView>>
    },
  }
}

function markup(detail = ready, extra: Partial<ComponentProps<typeof ModelProviderAdminView>> = {}) {
  return renderToStaticMarkup(<ModelProviderAdminView detail={detail} pending={false} error={null} onSave={vi.fn()} onTest={vi.fn()} onDelete={vi.fn()} onRefresh={vi.fn()} {...extra} />)
}

beforeEach(() => { vi.clearAllMocks() })

describe("ModelProviderAdmin read-only polling", () => {
  it("bounds reads and refreshes once without resubmitting or restarting polling", async () => {
    const {render, refetch} = setup(verifying)
    render()
    const {read, interval, options} = queryOptions()
    const active = {state: {status: "success" as const, data: verifying}}
    expect(interval(active)).toBe(1000)
    let count = 0
    while (interval(active) !== false && count < 100) {
      await read()
      count += 1
    }
    expect(count).toBe(60)
    expect(interval(active)).toBe(false)
    expect(options).toMatchObject({retry: false, refetchOnWindowFocus: false, refetchOnReconnect: false})

    const paused = render()
    expect(paused.props.pollingPaused).toBe(true)
    paused.props.onRefresh()
    await refetch.mock.results[0].value
    expect(refetch).toHaveBeenCalledOnce()
    expect(getModelProviderDetail).toHaveBeenCalledTimes(61)
    expect(queryOptions().interval(active)).toBe(false)
    expect(testModelProvider).not.toHaveBeenCalled()
    expect(saveModelProvider).not.toHaveBeenCalled()
    expect(deleteModelProvider).not.toHaveBeenCalled()
  })

  it("stops on terminal states or errors and tests only after explicit admin confirmation", async () => {
    const {render, requestAction, invalidateQueries} = setup()
    const page = render()
    const {interval} = queryOptions()
    expect(interval({state: {status: "success", data: ready}})).toBe(false)
    expect(interval({state: {status: "error", data: verifying}})).toBe(false)
    expect(testModelProvider).not.toHaveBeenCalled()
    page.props.onTest()
    const action = requestAction.mock.calls[0][0]
    expect(action.summary).toContain("model-provider:revision-1")
    expect(testModelProvider).not.toHaveBeenCalled()
    await action.run("验证模型配置")
    expect(testModelProvider).toHaveBeenCalledExactlyOnceWith("model-provider:revision-1", "验证模型配置")
    expect(invalidateQueries).toHaveBeenCalledOnce()
    expect(getModelProviderDetail).toHaveBeenCalledOnce()
    expect(vi.mocked(useMutation).mock.calls[0][0].retry).toBe(false)

    page.props.onSave({endpoint: "https://models.example.test/v1", endpoint_scope: "external", model: "ops-model", timeout_seconds: 30, api_key: "synthetic-key", expected_revision: ready.configuration_revision})
    page.props.onDelete()
    expect(requestAction.mock.calls.map(([entry]) => entry.summary).join(" ")).not.toMatch(/Diagnosis|dsh/)
    expect(saveModelProvider).not.toHaveBeenCalled()
    expect(deleteModelProvider).not.toHaveBeenCalled()
  })

  it("offers manual refresh after a failed read", () => {
    const {render, refetch} = setup()
    vi.mocked(useQuery).mockReturnValue({isPending: false, isError: true, isFetching: false, refetch} as never)
    const content = renderToStaticMarkup(render())
    expect(content).toContain("无法读取模型配置")
    expect(content).toContain("刷新状态")
    expect(content).toContain("不会重新提交测试或保存配置")
    expect(testModelProvider).not.toHaveBeenCalled()
  })

  it("keeps polling paused after a failed read followed by a successful manual refresh", async () => {
    const {render, refetch} = setup(verifying)
    render()
    vi.mocked(getModelProviderDetail).mockRejectedValueOnce(new Error("unavailable"))
    await expect(queryOptions().read()).rejects.toThrow("unavailable")
    const page = render()
    page.props.onRefresh()
    await refetch.mock.results[0].value
    expect(getModelProviderDetail).toHaveBeenCalledTimes(2)
    expect(queryOptions().interval({state: {status: "success", data: verifying}})).toBe(false)
    expect(render().props.pollingPaused).toBe(true)
    expect(testModelProvider).not.toHaveBeenCalled()
    expect(saveModelProvider).not.toHaveBeenCalled()
  })

  it("does not expose upstream mutation messages", () => {
    const {render} = setup(ready, new ApiError(409, "revision_conflict", "secret-provider-key"))
    const content = renderToStaticMarkup(render())
    expect(content).toContain("配置已被更新，请刷新状态后重新核对")
    expect(content).not.toContain("secret-provider-key")
  })
})

describe("ModelProviderAdminView", () => {
  it("shows server-projected dsh readiness and active revision beside the existing configuration", () => {
    const content = markup()
    for (const text of ["ops-model", "已就绪", "已验证", "可用", "external", "编辑 Model Provider", "测试", "删除", "刷新状态", "min-w-0"]) expect(content).toContain(text)
    expect(content).not.toContain("secret-provider-key")
    expect(content).toContain("dsh 模型运行状态")
    expect(content).toContain("dsh 当前激活版本：model-provider:revision-1")
  })

  it("does not infer dsh readiness from a previously verified provider", () => {
    const content = markup({...ready, readiness: "not_ready", runtime: {...ready.runtime, state: "unavailable", active_model_revision: null}})
    expect(content).toContain("已验证")
    expect(content).toContain("未就绪")
    expect(content).toContain("不可用")
    expect(content).toContain("dsh 当前激活版本：尚未激活")
  })

  it("shows safe Chinese reasons from both verification and availability", () => {
    const content = markup({...ready, readiness: "not_ready", verification: {...ready.verification, state: "failed", reason_code: "authentication_failed"}, availability: {...ready.availability, state: "degraded", reason_code: "rate_limited"}})
    expect(content).toContain("模型凭据验证失败，请检查配置")
    expect(content).toContain("模型提供方请求受限")
    expect(content).not.toContain("authentication_failed")
    expect(content).not.toContain("rate_limited")
    expect(content).toContain("未就绪")
  })

  it.each(["secret-provider-key", "__proto__"])("safely hides unknown reason %s", (reason) => {
    const content = markup({...ready, availability: {...ready.availability, reason_code: reason}})
    expect(content).toContain("模型状态或操作暂时不可用，请刷新状态或联系管理员")
    expect(content).not.toContain(reason)
  })

  it("makes the exhausted budget and manual refresh visible", () => {
    const content = markup(verifying, {pollingPaused: true})
    expect(content).toContain("已停止自动刷新")
    expect(content).toContain("验证可能仍在进行")
    expect(content).toContain("刷新状态")
    expect(content).toContain("不会重新提交测试或保存配置")
    expect(content).toContain("验证中")
  })
})
