"use client";

import React, { useEffect, useState } from "react";
import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import {
  api,
  ApiError,
  MembershipSummary,
  UserSummary,
  WorkspaceOut,
} from "@/lib/api";

export interface AppContextValue {
  user: UserSummary;
  workspace: WorkspaceOut;
  membership: MembershipSummary;
}

export function AppShell({
  title,
  subtitle,
  actions,
  children,
}: {
  title: string;
  subtitle?: string;
  actions?: React.ReactNode;
  children: (ctx: AppContextValue) => React.ReactNode;
}) {
  const router = useRouter();
  const pathname = usePathname();
  const [ctx, setCtx] = useState<AppContextValue | null>(null);
  const [memberships, setMemberships] = useState<MembershipSummary[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [mobileNavOpen, setMobileNavOpen] = useState(false);

  useEffect(() => {
    let cancelled = false;
    async function load() {
      try {
        const me = await api.me();
        const active = me.memberships.filter((m) => m.status === "active");
        if (active.length === 0) {
          if (!cancelled) setError("No active workspace membership found.");
          return;
        }
        const savedWs =
          typeof window !== "undefined"
            ? window.sessionStorage.getItem("active_workspace_id")
            : null;
        const chosen = active.find((m) => m.workspace_id === savedWs) || active[0];
        const ws = await api.getWorkspace(chosen.workspace_id);
        if (!cancelled) {
          setMemberships(active);
          setCtx({ user: me.user, workspace: ws, membership: chosen });
        }
      } catch (err) {
        if (err instanceof ApiError && err.status === 401) {
          router.replace("/login");
          return;
        }
        if (!cancelled) {
          setError(err instanceof Error ? err.message : "Failed to load session.");
        }
      }
    }
    load();
    return () => {
      cancelled = true;
    };
  }, [router]);

  async function handleWorkspaceChange(wsId: string) {
    if (typeof window !== "undefined") {
      window.sessionStorage.setItem("active_workspace_id", wsId);
    }
    const chosen = memberships.find((m) => m.workspace_id === wsId);
    if (!chosen || !ctx) return;
    const ws = await api.getWorkspace(wsId);
    setCtx({ user: ctx.user, workspace: ws, membership: chosen });
  }

  async function handleLogout() {
    try {
      await api.logout();
    } finally {
      if (typeof window !== "undefined") {
        window.sessionStorage.removeItem("active_workspace_id");
      }
      router.replace("/login");
    }
  }

  if (error) {
    return (
      <main className="min-h-screen p-6">
        <div className="mx-auto max-w-xl rounded-xl border border-[#FECACA] bg-[#FEF2F2] p-5 text-sm text-[#A3182D]">
          <strong>Session / Workspace Error:</strong> {error}
          <div className="mt-3">
            <Link
              href="/login"
              className="inline-flex rounded-lg bg-[#006B61] px-3 py-1.5 text-xs font-semibold text-white"
            >
              Go to Login
            </Link>
          </div>
        </div>
      </main>
    );
  }

  if (!ctx) {
    return (
      <main className="min-h-screen bg-[#F5F7FB] p-8" aria-busy="true">
        <div className="mx-auto max-w-4xl space-y-4">
          <div className="h-10 w-64 animate-pulse rounded-lg bg-[#E2E8F0]" />
          <div className="h-40 animate-pulse rounded-xl bg-white border border-[#DDE4EC]" />
        </div>
      </main>
    );
  }

  const navItems: Array<{ href: string; label: string; roles?: string[] }> = [
    { href: "/", label: "Dashboard & Aging" },
    { href: "/reports", label: "Reports" },
    { href: "/receipts", label: "Receipts" },
    { href: "/reconciliation", label: "Reconciliation" },
    { href: "/customers", label: "Customers" },
    { href: "/invoices/new", label: "New Invoice" },
    { href: "/recurring-templates", label: "Recurring Templates" },
    {
      href: "/opening-balance-import",
      label: "Opening Balance Import",
      roles: ["owner", "accountant"],
    },
    { href: "/invitations", label: "Accept Invite" },
    { href: "/settings", label: "Settings", roles: ["owner"] },
  ].filter((item) => !item.roles || item.roles.includes(ctx.membership.role));

  return (
    <div className="flex min-h-screen flex-col bg-[#F5F7FB] md:flex-row">
      {/* Desktop Deep Navy Sidebar */}
      <aside
        aria-label="Workspace Navigation"
        className="hidden w-60 shrink-0 flex-col justify-between bg-[#102138] px-3 py-5 text-[#E2E8F0] md:flex"
      >
        <div>
          <div className="mb-5 rounded-lg border border-white/10 bg-[#1A3152] px-3 py-2.5">
            <div className="text-sm font-semibold text-white">{ctx.workspace.name}</div>
            <div className="mt-0.5 text-xs text-[#94A3B8]">
              {ctx.workspace.base_currency} · {ctx.membership.role}
            </div>
            {memberships.length > 1 && (
              <select
                aria-label="Switch workspace"
                value={ctx.workspace.id}
                onChange={(e) => handleWorkspaceChange(e.target.value)}
                className="mt-2 w-full rounded border border-white/20 bg-[#102138] px-2 py-1 text-xs text-white"
              >
                {memberships.map((m) => (
                  <option key={m.workspace_id} value={m.workspace_id}>
                    {m.workspace_id.slice(0, 8)} ({m.role})
                  </option>
                ))}
              </select>
            )}
          </div>
          <nav className="flex flex-col gap-1">
            {navItems.map((item) => {
              const active =
                item.href === "/"
                  ? pathname === "/"
                  : pathname === item.href ||
                    (item.href === "/invoices" &&
                      pathname.startsWith("/invoices") &&
                      pathname !== "/invoices/new");
              return (
                <Link
                  key={item.href}
                  href={item.href}
                  className={`rounded-lg px-3 py-2 text-sm font-medium transition-colors ${
                    active
                      ? "bg-[#1E3A5F] text-white shadow-[inset_3px_0_0_#2DD4BF]"
                      : "text-[#CBD5E1] hover:bg-[#1A3152] hover:text-white"
                  }`}
                >
                  {item.label}
                </Link>
              );
            })}
          </nav>
        </div>

        <div className="border-t border-white/10 pt-3 px-2 text-xs text-[#94A3B8]">
          <div className="truncate font-medium text-white">{ctx.user.full_name}</div>
          <div className="truncate">{ctx.user.email}</div>
          <button
            type="button"
            onClick={handleLogout}
            className="mt-3 w-full rounded-lg border border-white/20 px-3 py-1.5 text-left text-xs font-semibold text-white hover:bg-[#1A3152]"
          >
            Sign Out
          </button>
        </div>
      </aside>

      {/* Mobile Header */}
      <header className="flex items-center justify-between bg-[#102138] px-4 py-3 text-white md:hidden">
        <div>
          <div className="text-sm font-bold">{ctx.workspace.name}</div>
          <div className="text-xs text-[#CBD5E1]">
            {ctx.workspace.base_currency} · {ctx.membership.role}
          </div>
        </div>
        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={() => setMobileNavOpen((v) => !v)}
            aria-expanded={mobileNavOpen}
            className="rounded-lg border border-white/25 px-2.5 py-1 text-xs font-semibold"
          >
            Menu
          </button>
          <button
            type="button"
            onClick={handleLogout}
            className="rounded-lg border border-white/25 px-2.5 py-1 text-xs font-semibold"
          >
            Sign Out
          </button>
        </div>
      </header>
      {mobileNavOpen && (
        <nav
          aria-label="Mobile Navigation"
          className="flex flex-col gap-1 bg-[#1A3152] px-4 py-3 text-white md:hidden"
        >
          {navItems.map((item) => (
            <Link
              key={item.href}
              href={item.href}
              onClick={() => setMobileNavOpen(false)}
              className="rounded-lg px-3 py-2 text-sm font-medium text-[#E2E8F0] hover:bg-[#1E3A5F]"
            >
              {item.label}
            </Link>
          ))}
        </nav>
      )}

      {/* Main Content */}
      <main className="min-w-0 flex-1 flex flex-col">
        <div className="flex flex-wrap items-center justify-between gap-4 border-b border-[#DDE4EC] bg-white px-5 py-4 md:px-7">
          <div>
            <h1 className="text-2xl font-bold tracking-tight text-[#142337] md:text-[28px]">
              {title}
            </h1>
            {subtitle && <p className="mt-0.5 text-xs text-[#53647A] md:text-sm">{subtitle}</p>}
          </div>
          {actions && <div className="flex flex-wrap items-center gap-2">{actions}</div>}
        </div>
        <div className="flex-1 p-4 md:p-7">{children(ctx)}</div>
      </main>
    </div>
  );
}
