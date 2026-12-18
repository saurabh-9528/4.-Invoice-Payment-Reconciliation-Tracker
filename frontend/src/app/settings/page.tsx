"use client";

import React, { useCallback, useEffect, useState } from "react";
import { AppContextValue, AppShell } from "@/components/AppShell";
import { StatusBadge } from "@/components/StatusBadge";
import { api, ApiError, InvitationOut, InviteRole } from "@/lib/api";
import { formatDate } from "@/lib/format";

function statusBadgeFor(status: InvitationOut["status"]) {
  if (status === "accepted") return <StatusBadge variant="success" label="Accepted" />;
  if (status === "pending") return <StatusBadge variant="warning" label="Pending" />;
  if (status === "expired") return <StatusBadge variant="error" label="Expired" />;
  return <StatusBadge variant="neutral" label="Revoked" />;
}

function SettingsContent({ ctx }: { ctx: AppContextValue }) {
  const isOwner = ctx.membership.role === "owner";

  const [invitations, setInvitations] = useState<InvitationOut[]>([]);
  const [loading, setLoading] = useState(isOwner);
  const [loadError, setLoadError] = useState<string | null>(null);

  const [email, setEmail] = useState("");
  const [role, setRole] = useState<InviteRole>("accountant");
  const [submitting, setSubmitting] = useState(false);
  const [formError, setFormError] = useState<string | null>(null);

  // Kept strictly in component memory until dismissed.
  const [oneTimeToken, setOneTimeToken] = useState<string | null>(null);
  const [oneTimeEmail, setOneTimeEmail] = useState<string | null>(null);
  const [showToken, setShowToken] = useState(false);
  const [copied, setCopied] = useState(false);

  const [revokingId, setRevokingId] = useState<string | null>(null);

  const loadInvitations = useCallback(async () => {
    if (!isOwner) {
      setInvitations([]);
      setLoading(false);
      return;
    }
    setLoading(true);
    setLoadError(null);
    try {
      const rows = await api.listInvitations(ctx.workspace.id);
      setInvitations(rows);
    } catch (err) {
      setLoadError(
        err instanceof ApiError ? err.message : "Failed to load invitations."
      );
    } finally {
      setLoading(false);
    }
  }, [ctx.workspace.id, isOwner]);

  useEffect(() => {
    setOneTimeToken(null);
    setOneTimeEmail(null);
    setShowToken(false);
    setCopied(false);
    loadInvitations();
  }, [loadInvitations]);

  async function handleCreate(e: React.FormEvent) {
    e.preventDefault();
    setFormError(null);
    setCopied(false);
    setSubmitting(true);
    try {
      const created = await api.createInvitation(ctx.workspace.id, {
        email: email.trim(),
        role,
      });
      setOneTimeToken(created.invite_token);
      setOneTimeEmail(created.email);
      setShowToken(false);
      setEmail("");
      await loadInvitations();
    } catch (err) {
      setFormError(
        err instanceof ApiError ? err.message : "Could not create invitation."
      );
    } finally {
      setSubmitting(false);
    }
  }

  async function handleCopy() {
    if (!oneTimeToken) return;
    try {
      await navigator.clipboard.writeText(oneTimeToken);
      setCopied(true);
    } catch {
      setCopied(false);
    }
  }

  function handleDismissToken() {
    setOneTimeToken(null);
    setOneTimeEmail(null);
    setShowToken(false);
    setCopied(false);
  }

  async function handleRevoke(invId: string) {
    setFormError(null);
    setRevokingId(invId);
    try {
      await api.revokeInvitation(ctx.workspace.id, invId);
      await loadInvitations();
    } catch (err) {
      setFormError(
        err instanceof ApiError ? err.message : "Could not revoke invitation."
      );
    } finally {
      setRevokingId(null);
    }
  }

  return (
    <div className="space-y-6">
      <section
        aria-labelledby="ws-summary-heading"
        className="rounded-xl border border-[#DDE4EC] bg-white p-5"
      >
        <h2
          id="ws-summary-heading"
          className="text-base font-semibold text-[#142337]"
        >
          Workspace Overview
        </h2>
        <dl className="mt-3 grid grid-cols-1 gap-3 text-sm sm:grid-cols-3">
          <div className="rounded-lg border border-[#DDE4EC] bg-[#F8FAFC] p-3">
            <dt className="text-xs font-semibold uppercase text-[#53647A]">
              Workspace
            </dt>
            <dd className="mt-1 font-medium text-[#142337]">
              {ctx.workspace.name}
            </dd>
          </div>
          <div className="rounded-lg border border-[#DDE4EC] bg-[#F8FAFC] p-3">
            <dt className="text-xs font-semibold uppercase text-[#53647A]">
              Currency &amp; Timezone
            </dt>
            <dd className="mt-1 font-medium text-[#142337]">
              {ctx.workspace.base_currency} · {ctx.workspace.timezone}
            </dd>
          </div>
          <div className="rounded-lg border border-[#DDE4EC] bg-[#F8FAFC] p-3">
            <dt className="text-xs font-semibold uppercase text-[#53647A]">
              Your Role
            </dt>
            <dd className="mt-1 font-medium capitalize text-[#142337]">
              {ctx.membership.role}
            </dd>
          </div>
        </dl>
      </section>

      {!isOwner ? (
        <section
          aria-labelledby="invitations-restricted-heading"
          role="status"
          className="rounded-xl border border-[#DDE4EC] bg-white p-6"
        >
          <h2
            id="invitations-restricted-heading"
            className="text-base font-semibold text-[#142337]"
          >
            Team Invitations
          </h2>
          <p className="mt-2 text-sm text-[#53647A]">
            Only workspace owners can create, view, or revoke team invitations.
            Your current role is{" "}
            <span className="font-semibold capitalize text-[#142337]">
              {ctx.membership.role}
            </span>
            .
          </p>
        </section>
      ) : (
        <section
          aria-labelledby="invitations-panel-heading"
          className="space-y-5 rounded-xl border border-[#DDE4EC] bg-white p-5 sm:p-6"
        >
          <div>
            <h2
              id="invitations-panel-heading"
              className="text-lg font-semibold text-[#142337]"
            >
              Team Invitations
            </h2>
            <p className="mt-1 text-sm text-[#53647A]">
              Invite an active existing account to join this workspace. Invites
              expire after 7 days.
            </p>
          </div>

          <form
            onSubmit={handleCreate}
            className="grid grid-cols-1 gap-3 rounded-lg border border-[#DDE4EC] bg-[#F8FAFC] p-4 sm:grid-cols-12 sm:items-end"
          >
            <div className="sm:col-span-6">
              <label
                htmlFor="invite-email"
                className="mb-1 block text-xs font-semibold text-[#53647A]"
              >
                Team Member Email
              </label>
              <input
                id="invite-email"
                type="email"
                required
                value={email}
                onChange={(e) => setEmail(e.target.value)}
                placeholder="colleague@acme.in"
                className="w-full rounded-lg border border-[#DDE4EC] bg-white px-3 py-2 text-sm text-[#142337]"
              />
            </div>

            <div className="sm:col-span-3">
              <label
                htmlFor="invite-role"
                className="mb-1 block text-xs font-semibold text-[#53647A]"
              >
                Role
              </label>
              <select
                id="invite-role"
                value={role}
                onChange={(e) => setRole(e.target.value as InviteRole)}
                className="w-full rounded-lg border border-[#DDE4EC] bg-white px-3 py-2 text-sm text-[#142337]"
              >
                <option value="accountant">Accountant</option>
                <option value="staff">Staff</option>
                <option value="auditor">Auditor</option>
              </select>
            </div>

            <div className="sm:col-span-3">
              <button
                type="submit"
                disabled={submitting}
                className="w-full rounded-lg bg-[#006B61] px-4 py-2 text-sm font-semibold text-white hover:bg-[#00544C] disabled:opacity-60"
              >
                {submitting ? "Creating…" : "Create Invite"}
              </button>
            </div>
          </form>

          {formError && (
            <div
              role="alert"
              className="rounded-lg border border-[#FECACA] bg-[#FEF2F2] px-4 py-3 text-sm text-[#A3182D]"
            >
              {formError}
            </div>
          )}

          {oneTimeToken && (
            <div
              role="status"
              className="space-y-3 rounded-lg border border-[#A7E3D3] bg-[#E6F4F2] p-4"
            >
              <div className="flex flex-wrap items-start justify-between gap-2">
                <div>
                  <h3 className="text-sm font-semibold text-[#006B61]">
                    One-Time Invite Code Created
                  </h3>
                  <p className="mt-0.5 text-xs text-[#142337]">
                    Copy and share this invite code with{" "}
                    <span className="font-semibold">{oneTimeEmail}</span>. It is
                    kept in memory only and will not be shown again once
                    dismissed.
                  </p>
                </div>
                <button
                  type="button"
                  onClick={handleDismissToken}
                  className="rounded-lg border border-[#006B61] bg-white px-3 py-1 text-xs font-semibold text-[#006B61] hover:bg-[#F1F5F9]"
                >
                  Dismiss
                </button>
              </div>

              <div className="flex flex-col gap-2 sm:flex-row sm:items-center">
                <input
                  type={showToken ? "text" : "password"}
                  readOnly
                  value={oneTimeToken}
                  aria-label="One-time invite code"
                  className="flex-1 rounded-lg border border-[#DDE4EC] bg-white px-3 py-2 font-mono text-xs text-[#142337]"
                />
                <div className="flex flex-wrap gap-2">
                  <button
                    type="button"
                    onClick={() => setShowToken((v) => !v)}
                    className="rounded-lg border border-[#DDE4EC] bg-white px-3 py-2 text-xs font-semibold text-[#142337] hover:bg-[#F1F5F9]"
                  >
                    {showToken ? "Hide Code" : "Reveal Code"}
                  </button>
                  <button
                    type="button"
                    onClick={handleCopy}
                    className="rounded-lg bg-[#006B61] px-3 py-2 text-xs font-semibold text-white hover:bg-[#00544C]"
                  >
                    {copied ? "Copied" : "Copy Invite Code"}
                  </button>
                </div>
              </div>
            </div>
          )}

          {loadError && (
            <div
              role="alert"
              className="rounded-lg border border-[#FECACA] bg-[#FEF2F2] px-4 py-3 text-sm text-[#A3182D]"
            >
              {loadError}
            </div>
          )}

          {loading ? (
            <div className="h-24 animate-pulse rounded-lg bg-[#F1F5F9]" />
          ) : invitations.length === 0 ? (
            <div className="rounded-lg border border-dashed border-[#DDE4EC] p-6 text-center text-sm text-[#53647A]">
              No invitations created for this workspace yet.
            </div>
          ) : (
            <>
              {/* Desktop table */}
              <div className="hidden overflow-x-auto md:block">
                <table className="w-full border-collapse text-left text-sm">
                  <thead>
                    <tr className="border-b border-[#DDE4EC] text-xs font-semibold uppercase text-[#53647A]">
                      <th scope="col" className="py-2.5 pr-4">
                        Email
                      </th>
                      <th scope="col" className="py-2.5 pr-4">
                        Role
                      </th>
                      <th scope="col" className="py-2.5 pr-4">
                        Status
                      </th>
                      <th scope="col" className="py-2.5 pr-4">
                        Expires
                      </th>
                      <th scope="col" className="py-2.5 text-right">
                        Action
                      </th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-[#DDE4EC]">
                    {invitations.map((inv) => (
                      <tr key={inv.id}>
                        <td className="py-3 pr-4 font-medium text-[#142337]">
                          {inv.email}
                        </td>
                        <td className="py-3 pr-4 capitalize text-[#142337]">
                          {inv.role}
                        </td>
                        <td className="py-3 pr-4">
                          {statusBadgeFor(inv.status)}
                        </td>
                        <td className="tabular py-3 pr-4 text-[#53647A]">
                          {formatDate(inv.expires_at.slice(0, 10))}
                        </td>
                        <td className="py-3 text-right">
                          {inv.status === "pending" ? (
                            <button
                              type="button"
                              onClick={() => handleRevoke(inv.id)}
                              disabled={revokingId === inv.id}
                              className="rounded-lg border border-[#FECACA] bg-white px-3 py-1.5 text-xs font-semibold text-[#A3182D] hover:bg-[#FEF2F2] disabled:opacity-60"
                            >
                              {revokingId === inv.id ? "Revoking…" : "Revoke"}
                            </button>
                          ) : (
                            <span className="text-xs text-[#53647A]">—</span>
                          )}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>

              {/* Mobile cards */}
              <ul className="space-y-3 md:hidden">
                {invitations.map((inv) => (
                  <li
                    key={inv.id}
                    className="space-y-2 rounded-lg border border-[#DDE4EC] p-3.5"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <span className="break-all text-sm font-semibold text-[#142337]">
                        {inv.email}
                      </span>
                      {statusBadgeFor(inv.status)}
                    </div>
                    <div className="flex items-center justify-between text-xs text-[#53647A]">
                      <span className="capitalize">Role: {inv.role}</span>
                      <span className="tabular">
                        Expires: {formatDate(inv.expires_at.slice(0, 10))}
                      </span>
                    </div>
                    {inv.status === "pending" && (
                      <button
                        type="button"
                        onClick={() => handleRevoke(inv.id)}
                        disabled={revokingId === inv.id}
                        className="w-full rounded-lg border border-[#FECACA] bg-white px-3 py-1.5 text-xs font-semibold text-[#A3182D] hover:bg-[#FEF2F2] disabled:opacity-60"
                      >
                        {revokingId === inv.id ? "Revoking…" : "Revoke"}
                      </button>
                    )}
                  </li>
                ))}
              </ul>
            </>
          )}
        </section>
      )}
    </div>
  );
}

export default function SettingsPage() {
  return (
    <AppShell
      title="Workspace Settings"
      subtitle="Team invitations and workspace access"
    >
      {(ctx) => <SettingsContent ctx={ctx} />}
    </AppShell>
  );
}
