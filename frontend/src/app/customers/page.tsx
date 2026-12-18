"use client";

import React, { useCallback, useEffect, useState } from "react";
import { AppContextValue, AppShell } from "@/components/AppShell";
import { StatusBadge } from "@/components/StatusBadge";
import { api, CustomerOut } from "@/lib/api";

function CustomersContent({ ctx }: { ctx: AppContextValue }) {
  const [customers, setCustomers] = useState<CustomerOut[]>([]);
  const [query, setQuery] = useState("");
  const [includeArchived, setIncludeArchived] = useState(false);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const [showForm, setShowForm] = useState(false);
  const [editingId, setEditingId] = useState<string | null>(null);
  const [name, setName] = useState("");
  const [email, setEmail] = useState("");
  const [phone, setPhone] = useState("");
  const [saving, setSaving] = useState(false);

  const canWrite = ["owner", "accountant", "staff"].includes(ctx.membership.role);

  const loadCustomers = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const rows = await api.listCustomers(ctx.workspace.id, query, includeArchived);
      setCustomers(rows);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load customers.");
    } finally {
      setLoading(false);
    }
  }, [ctx.workspace.id, query, includeArchived]);

  useEffect(() => {
    loadCustomers();
  }, [loadCustomers]);

  function openCreate() {
    setEditingId(null);
    setName("");
    setEmail("");
    setPhone("");
    setShowForm(true);
  }

  function openEdit(c: CustomerOut) {
    setEditingId(c.id);
    setName(c.name);
    setEmail(c.email || "");
    setPhone(c.phone || "");
    setShowForm(true);
  }

  async function handleSave(e: React.FormEvent) {
    e.preventDefault();
    setSaving(true);
    setError(null);
    try {
      if (editingId) {
        await api.updateCustomer(ctx.workspace.id, editingId, {
          name,
          email: email || undefined,
          phone: phone || undefined,
        });
      } else {
        await api.createCustomer(ctx.workspace.id, {
          name,
          email: email || undefined,
          phone: phone || undefined,
        });
      }
      setShowForm(false);
      await loadCustomers();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Save failed.");
    } finally {
      setSaving(false);
    }
  }

  async function handleArchive(c: CustomerOut) {
    setError(null);
    try {
      await api.archiveCustomer(ctx.workspace.id, c.id);
      await loadCustomers();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Archive failed.");
    }
  }

  return (
    <div className="space-y-5">
      {!canWrite && (
        <div className="rounded-xl border border-[#BFDBFE] bg-[#EFF6FF] px-4 py-3 text-xs text-[#1E40AF]">
          Read-only role ({ctx.membership.role}): customer creation and editing are disabled.
        </div>
      )}

      {error && (
        <div role="alert" className="rounded-xl border border-[#FECACA] bg-[#FEF2F2] px-4 py-3 text-sm text-[#A3182D]">
          {error}
        </div>
      )}

      <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-[#DDE4EC] bg-white p-4">
        <div className="flex flex-wrap items-center gap-3">
          <input
            type="search"
            aria-label="Search customers"
            placeholder="Search name or email..."
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            className="w-60 rounded-lg border border-[#DDE4EC] px-3 py-1.5 text-sm"
          />
          <label className="flex items-center gap-2 text-xs font-medium text-[#53647A]">
            <input
              type="checkbox"
              checked={includeArchived}
              onChange={(e) => setIncludeArchived(e.target.checked)}
            />
            Show archived
          </label>
        </div>
        <button
          type="button"
          disabled={!canWrite}
          onClick={openCreate}
          className="rounded-lg bg-[#006B61] px-3.5 py-2 text-xs font-semibold text-white hover:bg-[#00544C] disabled:cursor-not-allowed disabled:opacity-50"
        >
          + New Customer
        </button>
      </div>

      {showForm && (
        <form
          onSubmit={handleSave}
          className="rounded-xl border border-[#DDE4EC] bg-white p-5 space-y-4"
        >
          <h2 className="text-base font-semibold text-[#142337]">
            {editingId ? "Edit Customer" : "New Customer"}
          </h2>
          <div className="grid grid-cols-1 gap-4 md:grid-cols-3">
            <div>
              <label htmlFor="cust-name" className="mb-1 block text-xs font-semibold text-[#53647A]">
                Customer Name *
              </label>
              <input
                id="cust-name"
                required
                value={name}
                onChange={(e) => setName(e.target.value)}
                className="w-full rounded-lg border border-[#DDE4EC] px-3 py-2 text-sm"
              />
            </div>
            <div>
              <label htmlFor="cust-email" className="mb-1 block text-xs font-semibold text-[#53647A]">
                Email
              </label>
              <input
                id="cust-email"
                type="email"
                value={email}
                onChange={(e) => setEmail(e.target.value)}
                className="w-full rounded-lg border border-[#DDE4EC] px-3 py-2 text-sm"
              />
            </div>
            <div>
              <label htmlFor="cust-phone" className="mb-1 block text-xs font-semibold text-[#53647A]">
                Phone
              </label>
              <input
                id="cust-phone"
                value={phone}
                onChange={(e) => setPhone(e.target.value)}
                className="w-full rounded-lg border border-[#DDE4EC] px-3 py-2 text-sm"
              />
            </div>
          </div>
          <div className="flex justify-end gap-2">
            <button
              type="button"
              onClick={() => setShowForm(false)}
              className="rounded-lg border border-[#DDE4EC] px-3.5 py-2 text-xs font-semibold text-[#142337]"
            >
              Cancel
            </button>
            <button
              type="submit"
              disabled={saving}
              className="rounded-lg bg-[#006B61] px-4 py-2 text-xs font-semibold text-white hover:bg-[#00544C] disabled:opacity-60"
            >
              {saving ? "Saving..." : "Save Customer"}
            </button>
          </div>
        </form>
      )}

      {loading ? (
        <div className="h-32 animate-pulse rounded-xl border border-[#DDE4EC] bg-white" />
      ) : customers.length === 0 ? (
        <div className="rounded-xl border border-[#DDE4EC] bg-white p-8 text-center text-sm text-[#53647A]">
          No customers found.
        </div>
      ) : (
        <div className="rounded-xl border border-[#DDE4EC] bg-white overflow-hidden">
          <div className="hidden overflow-x-auto md:block">
            <table className="w-full border-collapse text-sm">
              <thead>
                <tr className="border-b border-[#DDE4EC] bg-[#F8FAFC] text-left text-xs font-semibold uppercase tracking-wider text-[#53647A]">
                  <th className="px-4 py-3">Name</th>
                  <th className="px-4 py-3">Email</th>
                  <th className="px-4 py-3">Phone</th>
                  <th className="px-4 py-3">Status</th>
                  <th className="px-4 py-3 text-right">Actions</th>
                </tr>
              </thead>
              <tbody>
                {customers.map((c) => (
                  <tr key={c.id} className="border-b border-[#DDE4EC]">
                    <td className="px-4 py-3 font-semibold text-[#142337]">{c.name}</td>
                    <td className="px-4 py-3 text-[#53647A]">{c.email || "—"}</td>
                    <td className="px-4 py-3 text-[#53647A]">{c.phone || "—"}</td>
                    <td className="px-4 py-3">
                      {c.is_archived ? (
                        <StatusBadge variant="neutral" label="Archived" />
                      ) : (
                        <StatusBadge variant="success" label="Active" />
                      )}
                    </td>
                    <td className="px-4 py-3 text-right space-x-2">
                      <button
                        type="button"
                        disabled={!canWrite}
                        onClick={() => openEdit(c)}
                        className="rounded-md border border-[#DDE4EC] px-2.5 py-1 text-xs font-semibold text-[#142337] disabled:opacity-50"
                      >
                        Edit
                      </button>
                      {!c.is_archived && (
                        <button
                          type="button"
                          disabled={!canWrite}
                          onClick={() => handleArchive(c)}
                          className="rounded-md border border-[#FECACA] px-2.5 py-1 text-xs font-semibold text-[#A3182D] disabled:opacity-50"
                        >
                          Archive
                        </button>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>

          <div className="space-y-3 p-3 md:hidden">
            {customers.map((c) => (
              <div key={c.id} className="rounded-lg border border-[#DDE4EC] p-3 space-y-2">
                <div className="flex items-start justify-between gap-2">
                  <div>
                    <div className="font-semibold text-[#142337]">{c.name}</div>
                    <div className="text-xs text-[#53647A]">{c.email || "No email"}</div>
                  </div>
                  {c.is_archived ? (
                    <StatusBadge variant="neutral" label="Archived" />
                  ) : (
                    <StatusBadge variant="success" label="Active" />
                  )}
                </div>
                {canWrite && (
                  <div className="flex gap-2">
                    <button
                      type="button"
                      onClick={() => openEdit(c)}
                      className="rounded-md border border-[#DDE4EC] px-2.5 py-1 text-xs font-semibold"
                    >
                      Edit
                    </button>
                    {!c.is_archived && (
                      <button
                        type="button"
                        onClick={() => handleArchive(c)}
                        className="rounded-md border border-[#FECACA] px-2.5 py-1 text-xs font-semibold text-[#A3182D]"
                      >
                        Archive
                      </button>
                    )}
                  </div>
                )}
              </div>
            ))}
          </div>
        </div>
      )}
    </div>
  );
}

export default function CustomersPage() {
  return (
    <AppShell
      title="Customers"
      subtitle="Workspace customer directory (snapshots on issued invoices remain immutable)"
    >
      {(ctx) => <CustomersContent ctx={ctx} />}
    </AppShell>
  );
}
