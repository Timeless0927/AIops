import type { PropsWithChildren } from "react"
import { renderToStaticMarkup } from "react-dom/server"
import { MemoryRouter } from "react-router"
import { describe, expect, it, vi } from "vitest"

import type { Actor } from "@/auth/auth-client"
import { NavUser } from "@/components/nav-user"
import { SidebarProvider } from "@/components/ui/sidebar"

// Render popup contents inline; keep real menu primitives and router links for these Node tests.
vi.mock("@/components/ui/dropdown-menu", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/components/ui/dropdown-menu")>()
  return {
    ...actual,
    DropdownMenuContent: ({children}: PropsWithChildren) => <div role="menu">{children}</div>,
  }
})

const actor: Actor = {
  id: "user-1",
  username: "operator",
  display_name: "值班工程师",
  roles: ["sre"],
  capabilities: [],
  is_platform_administrator: false,
}

function renderUserMenu(user: Actor) {
  return renderToStaticMarkup(
    <MemoryRouter>
      <SidebarProvider><NavUser actor={user} onLogout={vi.fn()} /></SidebarProvider>
    </MemoryRouter>,
  )
}

describe("NavUser", () => {
  it("only offers platform administration in an administrator's user menu", () => {
    const markup = renderUserMenu({...actor, roles: ["platform_administrator"], is_platform_administrator: true})

    const adminLink = markup.match(/<a\b[^>]*href="\/admin"[^>]*>/)?.[0]
    expect(adminLink).toContain('role="menuitem"')
    expect(markup).toContain("平台管理")
    expect(markup).toContain("退出登录")
    expect(markup).toContain("值班工程师")
  })

  it("keeps administration hidden from a regular user's menu", () => {
    const markup = renderUserMenu(actor)

    expect(markup).not.toContain('href="/admin"')
    expect(markup).not.toContain("平台管理")
    expect(markup).toContain("退出登录")
  })
})
