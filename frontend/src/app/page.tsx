"use client";

import React, { useEffect, useState } from "react";
import Link from "next/link";
import { AppContextValue, AppShell } from "@/components/AppShell";
import { PeriodControl } from "@/components/PeriodControl";
import { StatusBadge } from "@/components/StatusBadge";
import { AgingReportOut, api, ApiError, InvoiceOut } from "@/lib/api";
import { formatDate, formatInr } from "@/lib/format";

function DashboardContent({ ctx }: { ctx: AppContextValue }) {
  const [aging, setAging] = useState<AgingReportOut | null>(null);
  const [invoices, setInvoices] = useState<InvoiceOut[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);

  const canWriteDraft = ["owner", "accountant", "staff"].includes(ctx.membership.role);

  useEffect(() => {
    let cancelled = false;
    async function load() {
      setLoading(true);
      setError(null);
      try {
        const [ag, invs] = await Promise.all([
          api.getAging(ctx.workspace.id),
          api.listInvoices(ctx.workspace.id),
        ]);
        if (!cancelled) {
          setAging(ag);
          setInvoices(invs);
        }
      } catch (err) {
        if (!cancelled) {
          setError(err instanceof ApiError ? err.message : "Could not load dashboard totals.");
        }
      } finally {
        if (!cancelled) setLoading(false);
      }
    }
    load();
    return () => {
      cancelled = true;
    };
  }, [ctx.workspace.id]);

  if (loading) {
    return (
      <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-4">
        {[1, 2, 3, 4].map((i) => (
          <div key={i} className="h-28 animate-pulse rounded-xl border border-[#DDE4EC] bg-white" />
        ))}
      </div>
    );
  }

  if (error) {
    return (
      <div role="alert" className="rounded-xl border border-[#FECACA] bg-[#FEF2F2] p-4 text-sm text-[#A3182D]">
        <strong>Error:</strong> {error}
      </div>
    );
  }

  const issuedInvs = invoices.filter((i) => i.lifecycle_status === "issued");
  const draftInvs = invoices.filter((i) => i.lifecycle_status === "draft");
  const overdueInvs = issuedInvs.filter((i) => i.overdue_status === "overdue");
  const overdueTotal = overdueInvs.reduce((acc, i) => acc + i.outstanding_minor, 0);
  // DEC-06: opening-balance receivables are pre-system receivables. They stay
  // in outstanding and aging, but they are not new invoiced revenue, so they
  // are excluded from the "Invoiced" KPI.
  const revenueInvs = issuedInvs.filter((i) => !i.is_opening_balance);
  const invoicedTotal = revenueInvs.reduce((acc, i) => acc + i.total_minor, 0);

  const periodControls = aging && (
    <PeriodControl key={ctx.workspace.id} ctx={ctx} initialMonth={aging.as_of.slice(0, 7)} />
  );
  if (invoices.length === 0) {
    return (
      <div className="space-y-6">
        {periodControls}
      <div className="rounded-xl border border-[#DDE4EC] bg-white p-10 text-center">
        <StatusBadge variant="neutral" label="Empty Workspace" />
        <h2 className="mt-3 text-lg font-semibold text-[#142337]">
          Create your first customer and commercial invoice
        </h2>
        <p className="mx-auto mt-1 max-w-md text-sm text-[#53647A]">
          Once you draft or issue an invoice, receivables totals and aging buckets will appear here.
        </p>
        {canWriteDraft && (
          <div className="mt-5 flex flex-wrap justify-center gap-3">
            <Link
              href="/customers"
              className="rounded-lg border border-[#DDE4EC] bg-white px-4 py-2 text-sm font-semibold text-[#142337] hover:bg-[#F1F5F9]"
            >
              Add Customer
            </Link>
            <Link
              href="/invoices/new"
              className="rounded-lg bg-[#006B61] px-4 py-2 text-sm font-semibold text-white hover:bg-[#00544C]"
            >
              + New Invoice
            </Link>
          </div>
        )}
      </div>
      </div>
    );
  }

  return (
    <div className="space-y-6">
      <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-4">
        <Link
          href="/invoices?status=issued"
          className="rounded-xl border border-[#DDE4EC] bg-white p-4 hover:border-[#006B61]"
        >
          <div className="text-xs font-semibold uppercase tracking-wider text-[#53647A]">
            Invoiced (Issued)
          </div>
          <div className="tabular mt-1 text-2xl font-bold text-[#142337]">
            {formatInr(invoicedTotal)}
          </div>
          <div className="mt-1 text-xs font-semibold text-[#006B61]">
            {revenueInvs.length} issued invoices -&gt;
          </div>
        </Link>

        <Link
          href="/invoices?status=issued"
          className="rounded-xl border border-[#DDE4EC] bg-white p-4 hover:border-[#006B61]"
        >
          <div className="text-xs font-semibold uppercase tracking-wider text-[#53647A]">
            Outstanding
          </div>
          <div className="tabular mt-1 text-2xl font-bold text-[#142337]">
            {formatInr(aging?.total_outstanding_minor ?? 0)}
          </div>
          <div className="mt-1 text-xs font-semibold text-[#006B61]">
            {aging?.items.length ?? 0} open invoices -&gt;
          </div>
        </Link>

        <Link
          href="/invoices?status=issued"
          className="rounded-xl border border-[#DDE4EC] bg-white p-4 hover:border-[#006B61]"
        >
          <div className="text-xs font-semibold uppercase tracking-wider text-[#53647A]">
            Overdue
          </div>
          <div className="tabular mt-1 text-2xl font-bold text-[#A3182D]">
            {formatInr(overdueTotal)}
          </div>
          <div className="mt-1 text-xs font-semibold text-[#006B61]">
            {overdueInvs.length} overdue invoices -&gt;
          </div>
        </Link>

        <Link
          href="/invoices?status=draft"
          className="rounded-xl border border-[#DDE4EC] bg-white p-4 hover:border-[#006B61]"
        >
          <div className="text-xs font-semibold uppercase tracking-wider text-[#53647A]">
            Drafts
          </div>
          <div className="tabular mt-1 text-2xl font-bold text-[#142337]">
            {draftInvs.length}
          </div>
          <div className="mt-1 text-xs font-semibold text-[#006B61]">View drafts -&gt;</div>
        </Link>
      </div>

      {periodControls}

      {aging && (
        <section className="rounded-xl border border-[#DDE4EC] bg-white p-5">
          <div className="mb-4 flex flex-wrap items-center justify-between gap-2">
            <div>
              <h2 className="text-lg font-semibold text-[#142337]">Baseline Receivables Aging</h2>
              <p className="text-xs text-[#53647A]">
                As of {formatDate(aging.as_of)} ({ctx.workspace.timezone}) · Net of issued credit notes
              </p>
            </div>
          </div>
          <div className="grid grid-cols-2 gap-3 sm:grid-cols-5">
            {[
              { label: "Current", val: aging.buckets.current },
              { label: "1–30 Days", val: aging.buckets.days_1_30 },
              { label: "31–60 Days", val: aging.buckets.days_31_60 },
              { label: "61–90 Days", val: aging.buckets.days_61_90 },
              { label: "90+ Days", val: aging.buckets.days_90_plus },
            ].map((b) => (
              <div key={b.label} className="rounded-lg border border-[#DDE4EC] bg-[#F8FAFC] p-3">
                <div className="text-xs font-semibold text-[#53647A]">{b.label}</div>
                <div className="tabular mt-1 text-base font-bold text-[#142337]">
                  {formatInr(b.val)}
                </div>
              </div>
            ))}
          </div>
        </section>
      )}

      <section className="rounded-xl border border-[#DDE4EC] bg-white p-5">
        <div className="mb-3 flex items-center justify-between">
          <h2 className="text-lg font-semibold text-[#142337]">Recent Invoices</h2>
          <Link href="/invoices" className="text-xs font-semibold text-[#006B61] hover:underline">
            View all -&gt;
          </Link>
        </div>
        <div className="overflow-x-auto" tabIndex={0} role="region" aria-label="Recent invoices">
          <table className="w-full border-collapse text-sm">
            <thead>
              <tr className="border-b border-[#DDE4EC] bg-[#F8FAFC] text-left text-xs font-semibold uppercase tracking-wider text-[#53647A]">
                <th className="px-3 py-2.5">Invoice</th>
                <th className="px-3 py-2.5">Due Date</th>
                <th className="px-3 py-2.5">Status</th>
                <th className="px-3 py-2.5 text-right">Outstanding</th>
              </tr>
            </thead>
            <tbody>
              {invoices.slice(0, 5).map((inv) => (
                <tr key={inv.id} className="border-b border-[#DDE4EC]">
                  <td className="px-3 py-2.5 font-mono text-xs font-semibold">
                    <Link href={`/invoices/${inv.id}`} className="text-[#006B61] hover:underline">
                      {inv.invoice_number || `DRAFT (${inv.id.slice(0, 8)})`}
                    </Link>
                  </td>
                  <td className="px-3 py-2.5 text-[#53647A]">{formatDate(inv.due_date)}</td>
                  <td className="px-3 py-2.5">
                    <span className="flex flex-wrap gap-1.5">
                      {inv.is_opening_balance && (
                        <StatusBadge variant="teal" label="Opening invoice" />
                      )}
                      {inv.lifecycle_status === "draft" ? (
                        <StatusBadge variant="neutral" label="Draft" />
                      ) : inv.lifecycle_status === "void" ? (
                        <StatusBadge variant="neutral" label="Void" />
                      ) : inv.overdue_status === "overdue" ? (
                        <StatusBadge variant="error" label="Overdue" />
                      ) : inv.payment_status === "paid" ? (
                        <StatusBadge variant="success" label="Paid" />
                      ) : (
                        <StatusBadge variant="warning" label="Issued" />
                      )}
                    </span>
                  </td>
                  <td className="tabular px-3 py-2.5 text-right font-semibold">
                    {formatInr(inv.lifecycle_status === "draft" ? inv.total_minor : inv.outstanding_minor)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>
    </div>
  );
}

export default function HomePage() {
  return (
    <AppShell
      title="Dashboard"
      subtitle="Phase 1 Billing & Baseline Receivables Aging"
      actions={
        <Link
          href="/invoices/new"
          className="rounded-lg bg-[#006B61] px-3.5 py-2 text-xs font-semibold text-white hover:bg-[#00544C]"
        >
          + New Invoice
        </Link>
      }
    >
      {(ctx) => <DashboardContent ctx={ctx} />}
    </AppShell>
  );
}
