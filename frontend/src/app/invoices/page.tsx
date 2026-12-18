"use client";

import React, { useEffect, useState } from "react";
import Link from "next/link";
import { AppContextValue, AppShell } from "@/components/AppShell";
import { StatusBadge } from "@/components/StatusBadge";
import { api, InvoiceOut } from "@/lib/api";
import { formatDate, formatInr } from "@/lib/format";

function InvoicesContent({ ctx }: { ctx: AppContextValue }) {
  const [filter, setFilter] = useState<string>("all");
  const [invoices, setInvoices] = useState<InvoiceOut[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    async function load() {
      setLoading(true);
      setError(null);
      try {
        const rows = await api.listInvoices(
          ctx.workspace.id,
          filter === "all" ? undefined : filter
        );
        if (!cancelled) setInvoices(rows);
      } catch (err) {
        if (!cancelled) {
          setError(err instanceof Error ? err.message : "Failed to load invoices.");
        }
      } finally {
        if (!cancelled) setLoading(false);
      }
    }
    load();
    return () => {
      cancelled = true;
    };
  }, [ctx.workspace.id, filter]);

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center gap-2">
        {["all", "draft", "issued", "void"].map((tab) => (
          <button
            key={tab}
            type="button"
            onClick={() => setFilter(tab)}
            className={`rounded-lg px-3 py-1.5 text-xs font-semibold capitalize ${
              filter === tab
                ? "bg-[#102138] text-white"
                : "border border-[#DDE4EC] bg-white text-[#53647A] hover:bg-[#F1F5F9]"
            }`}
          >
            {tab}
          </button>
        ))}
      </div>

      {error && (
        <div role="alert" className="rounded-xl border border-[#FECACA] bg-[#FEF2F2] p-4 text-sm text-[#A3182D]">
          {error}
        </div>
      )}

      {loading ? (
        <div className="h-40 animate-pulse rounded-xl border border-[#DDE4EC] bg-white" />
      ) : invoices.length === 0 ? (
        <div className="rounded-xl border border-[#DDE4EC] bg-white p-8 text-center text-sm text-[#53647A]">
          No invoices match this filter.
        </div>
      ) : (
        <div className="rounded-xl border border-[#DDE4EC] bg-white overflow-hidden">
          <div className="hidden overflow-x-auto md:block">
            <table className="w-full border-collapse text-sm">
              <thead>
                <tr className="border-b border-[#DDE4EC] bg-[#F8FAFC] text-left text-xs font-semibold uppercase tracking-wider text-[#53647A]">
                  <th className="px-4 py-3">Invoice</th>
                  <th className="px-4 py-3">Issue Date</th>
                  <th className="px-4 py-3">Due Date</th>
                  <th className="px-4 py-3">Status</th>
                  <th className="px-4 py-3 text-right">Total</th>
                  <th className="px-4 py-3 text-right">Outstanding</th>
                  <th className="px-4 py-3 text-right">Actions</th>
                </tr>
              </thead>
              <tbody>
                {invoices.map((inv) => (
                  <tr key={inv.id} className="border-b border-[#DDE4EC]">
                    <td className="px-4 py-3 font-mono text-xs font-semibold">
                      <Link href={`/invoices/${inv.id}`} className="text-[#006B61] hover:underline">
                        {inv.invoice_number || `DRAFT (${inv.id.slice(0, 8)})`}
                      </Link>
                    </td>
                    <td className="px-4 py-3 text-[#53647A]">{formatDate(inv.issue_date)}</td>
                    <td className="px-4 py-3 text-[#53647A]">{formatDate(inv.due_date)}</td>
                    <td className="px-4 py-3">
                      <div className="flex flex-wrap gap-1.5">
                        {inv.is_opening_balance && (
                          <StatusBadge variant="teal" label="Opening invoice" />
                        )}
                        {inv.lifecycle_status === "draft" ? (
                          <StatusBadge variant="neutral" label="Draft" />
                        ) : inv.lifecycle_status === "void" ? (
                          <StatusBadge variant="neutral" label="Void" />
                        ) : (
                          <StatusBadge variant="teal" label="Issued" />
                        )}
                        {inv.overdue_status === "overdue" && (
                          <StatusBadge variant="error" label="Overdue" />
                        )}
                      </div>
                    </td>
                    <td className="tabular px-4 py-3 text-right">{formatInr(inv.total_minor)}</td>
                    <td className="tabular px-4 py-3 text-right font-semibold">
                      {formatInr(inv.outstanding_minor)}
                    </td>
                    <td className="px-4 py-3 text-right">
                      <Link
                        href={inv.lifecycle_status === "draft" ? `/invoices/${inv.id}/edit` : `/invoices/${inv.id}`}
                        className="rounded-md border border-[#DDE4EC] px-2.5 py-1 text-xs font-semibold text-[#142337] hover:bg-[#F1F5F9]"
                      >
                        {inv.lifecycle_status === "draft" ? "Edit" : "View"}
                      </Link>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>

          <div className="space-y-3 p-3 md:hidden">
            {invoices.map((inv) => (
              <Link
                key={inv.id}
                href={inv.lifecycle_status === "draft" ? `/invoices/${inv.id}/edit` : `/invoices/${inv.id}`}
                className="block rounded-lg border border-[#DDE4EC] p-3 space-y-2"
              >
                <div className="flex items-center justify-between">
                  <span className="font-mono text-xs font-semibold text-[#006B61]">
                    {inv.invoice_number || `DRAFT (${inv.id.slice(0, 8)})`}
                  </span>
                  <span className="tabular text-sm font-bold text-[#142337]">
                    {formatInr(inv.total_minor)}
                  </span>
                </div>
                <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-[#53647A]">
                  <span>Due {formatDate(inv.due_date)}</span>
                  <span className="flex flex-wrap gap-1.5">
                    {inv.is_opening_balance && (
                      <StatusBadge variant="teal" label="Opening invoice" />
                    )}
                    {inv.lifecycle_status === "draft" ? (
                      <StatusBadge variant="neutral" label="Draft" />
                    ) : inv.overdue_status === "overdue" ? (
                      <StatusBadge variant="error" label="Overdue" />
                    ) : (
                      <StatusBadge variant="teal" label="Issued" />
                    )}
                  </span>
                </div>
              </Link>
            ))}
          </div>
        </div>
      )}
    </div>
  );
}

export default function InvoicesPage() {
  return (
    <AppShell
      title="Invoices"
      subtitle="Commercial invoices (INR)"
      actions={
        <Link
          href="/invoices/new"
          className="rounded-lg bg-[#006B61] px-3.5 py-2 text-xs font-semibold text-white hover:bg-[#00544C]"
        >
          + New Invoice
        </Link>
      }
    >
      {(ctx) => <InvoicesContent ctx={ctx} />}
    </AppShell>
  );
}
