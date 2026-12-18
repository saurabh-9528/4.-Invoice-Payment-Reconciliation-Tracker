"use client";

import React, { useCallback, useEffect, useState } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import {
  api,
  ApiError,
  InvitationAcceptOut,
  MembershipSummary,
  UserSummary,
  WorkspaceOut,
} from "@/lib/api";

interface WorkspaceListItem {
  membership: MembershipSummary;
  workspaceName: string;
}

export default function InvitationsPage() {
  const router = useRouter();
  const [user, setUser] = useState<UserSummary | null>(null);
  const [workspaces, setWorkspaces] = useState<WorkspaceListItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);

  const [tokenInput, setTokenInput] = useState("");
  const [showToken, setShowToken] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [resultError, setResultError] = useState<string | null>(null);
  const [acceptedResult, setAcceptedResult] =
    useState<InvitationAcceptOut | null>(null);

  const refreshAccountAndWorkspaces = useCallback(async () => {
    setLoadError(null);
    try {
      const me = await api.me();
      setUser(me.user);
      const active = me.memberships.filter((m) => m.status === "active");
      const resolved = await Promise.all(
        active.map(async (m) => {
          try {
            const ws: WorkspaceOut = await api.getWorkspace(m.workspace_id);
            return { membership: m, workspaceName: ws.name };
          } catch {
            return { membership: m, workspaceName: m.workspace_id.slice(0, 8) };
          }
        })
      );
      setWorkspaces(resolved);
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        router.replace("/login");
        return;
      }
      setLoadError(
        err instanceof Error ? err.message : "Failed to load account."
      );
    } finally {
      setLoading(false);
    }
  }, [router]);

  useEffect(() => {
    refreshAccountAndWorkspaces();
  }, [refreshAccountAndWorkspaces]);

  async function handleAccept(e: React.FormEvent) {
    e.preventDefault();
    const trimmed = tokenInput.trim();
    if (!trimmed) {
      setResultError("Paste an invite code to continue.");
      return;
    }
    setResultError(null);
    setAcceptedResult(null);
    setSubmitting(true);
    try {
      const res = await api.acceptInvitation(trimmed);
      setTokenInput("");
      setShowToken(false);
      setAcceptedResult(res);
      await refreshAccountAndWorkspaces();
    } catch (err) {
      if (err instanceof ApiError) {
        if (err.status === 401) {
          router.replace("/login");
          return;
        }
        if (err.status === 403) {
          setResultError(
            `Wrong account: this invitation does not match your signed-in email (${
              user?.email ?? ""
            }).`
          );
        } else if (err.status === 404) {
          setResultError(
            "Unavailable invite: this code is invalid, expired, or has been revoked."
          );
        } else if (err.status === 409) {
          setResultError(err.message);
        } else {
          setResultError(err.message);
        }
      } else {
        setResultError("Could not accept invitation.");
      }
    } finally {
      setSubmitting(false);
    }
  }

  function openWorkspace(wsId: string) {
    if (typeof window !== "undefined") {
      window.sessionStorage.setItem("active_workspace_id", wsId);
    }
    router.push("/");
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

  return (
    <main className="min-h-screen bg-[#F5F7FB] px-4 py-8 sm:px-6 lg:px-8">
      <div className="mx-auto max-w-2xl space-y-6">
        <header className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-[#DDE4EC] bg-white px-6 py-4">
          <div>
            <h1 className="text-xl font-bold text-[#142337]">
              Accept Workspace Invitation
            </h1>
            {user && (
              <p className="mt-0.5 text-xs text-[#53647A]">
                Signed in as <span className="font-semibold text-[#142337]">{user.email}</span>
              </p>
            )}
          </div>
          <div className="flex flex-wrap items-center gap-2">
            {workspaces.length > 0 && (
              <Link
                href="/"
                className="rounded-lg border border-[#DDE4EC] bg-white px-3 py-1.5 text-xs font-semibold text-[#142337] hover:bg-[#F1F5F9]"
              >
                Dashboard
              </Link>
            )}
            <button
              type="button"
              onClick={handleLogout}
              className="rounded-lg border border-[#DDE4EC] bg-white px-3 py-1.5 text-xs font-semibold text-[#142337] hover:bg-[#F1F5F9]"
            >
              Sign Out
            </button>
          </div>
        </header>

        {loading ? (
          <div
            role="status"
            aria-busy="true"
            aria-label="Loading account"
            className="h-44 animate-pulse rounded-xl border border-[#DDE4EC] bg-white"
          />
        ) : loadError ? (
          <div
            role="alert"
            className="rounded-xl border border-[#FECACA] bg-[#FEF2F2] p-5 text-sm text-[#A3182D]"
          >
            {loadError}
          </div>
        ) : (
          <>
            <section
              aria-labelledby="accept-invite-heading"
              className="space-y-4 rounded-xl border border-[#DDE4EC] bg-white p-6"
            >
              <div>
                <h2
                  id="accept-invite-heading"
                  className="text-base font-semibold text-[#142337]"
                >
                  Paste Invite Code
                </h2>
                <p className="mt-1 text-sm text-[#53647A]">
                  Paste the single-use invite code shared by your workspace
                  owner. Invite codes are submitted securely in the request
                  body and never placed in URLs.
                </p>
              </div>

              <form onSubmit={handleAccept} className="space-y-3">
                <div>
                  <label
                    htmlFor="invite-code"
                    className="mb-1 block text-xs font-semibold text-[#53647A]"
                  >
                    Invite Code
                  </label>
                  <div className="flex flex-col gap-2 sm:flex-row">
                    <input
                      id="invite-code"
                      type={showToken ? "text" : "password"}
                      required
                      autoComplete="off"
                      value={tokenInput}
                      onChange={(e) => setTokenInput(e.target.value)}
                      placeholder="Paste invite code"
                      className="flex-1 rounded-lg border border-[#DDE4EC] bg-white px-3 py-2 font-mono text-sm text-[#142337]"
                    />
                    <button
                      type="button"
                      onClick={() => setShowToken((v) => !v)}
                      className="rounded-lg border border-[#DDE4EC] bg-white px-3 py-2 text-xs font-semibold text-[#142337] hover:bg-[#F1F5F9]"
                    >
                      {showToken ? "Hide" : "Show"}
                    </button>
                  </div>
                </div>

                <button
                  type="submit"
                  disabled={submitting}
                  className="rounded-lg bg-[#006B61] px-4 py-2 text-sm font-semibold text-white hover:bg-[#00544C] disabled:opacity-60"
                >
                  {submitting ? "Accepting…" : "Accept Invitation"}
                </button>
              </form>

              {resultError && (
                <div
                  role="alert"
                  className="rounded-lg border border-[#FECACA] bg-[#FEF2F2] px-4 py-3 text-sm text-[#A3182D]"
                >
                  {resultError}
                </div>
              )}

              {acceptedResult && (
                <div
                  role="status"
                  className="space-y-3 rounded-lg border border-[#A7E3D3] bg-[#E6F4F2] p-4"
                >
                  <p className="text-sm font-semibold text-[#006B61]">
                    Invitation accepted — active{" "}
                    <span className="capitalize">{acceptedResult.role}</span>{" "}
                    membership added.
                  </p>
                  <button
                    type="button"
                    onClick={() => openWorkspace(acceptedResult.workspace_id)}
                    className="rounded-lg bg-[#006B61] px-3.5 py-1.5 text-xs font-semibold text-white hover:bg-[#00544C]"
                  >
                    Open Workspace
                  </button>
                </div>
              )}
            </section>

            <section
              aria-labelledby="workspace-list-heading"
              className="space-y-3 rounded-xl border border-[#DDE4EC] bg-white p-6"
            >
              <h2
                id="workspace-list-heading"
                className="text-base font-semibold text-[#142337]"
              >
                Your Active Workspaces
              </h2>
              {workspaces.length === 0 ? (
                <p className="text-sm text-[#53647A]">
                  You do not belong to any active workspace yet. Paste an invite
                  code above to join one.
                </p>
              ) : (
                <ul className="space-y-2">
                  {workspaces.map(({ membership, workspaceName }) => (
                    <li
                      key={membership.workspace_id}
                      className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-[#DDE4EC] bg-[#F8FAFC] px-4 py-3 text-sm"
                    >
                      <div>
                        <div className="font-semibold text-[#142337]">
                          {workspaceName}
                        </div>
                        <div className="text-xs capitalize text-[#53647A]">
                          Role: {membership.role}
                        </div>
                      </div>
                      <button
                        type="button"
                        onClick={() => openWorkspace(membership.workspace_id)}
                        className="rounded-lg border border-[#DDE4EC] bg-white px-3 py-1.5 text-xs font-semibold text-[#142337] hover:bg-[#F1F5F9]"
                      >
                        Open
                      </button>
                    </li>
                  ))}
                </ul>
              )}
            </section>
          </>
        )}
      </div>
    </main>
  );
}
