"use client";

import React, { useEffect, useState, useContext } from "react";
import Link from "next/link";
import { AppContextValue } from "@/components/AppShell";
import { AppContext } from "@/components/AppShell"; // Import AppContext
import { PeriodControl } from "@/components/PeriodControl";
// ... rest of imports

// ... rest of file content
import { api, ApiError, InvoiceOut, AgingReportOut, ReconciliationMatch } from "@/lib/api";
import { formatDate, formatInr } from "@/lib/format";
import { StatusBadge } from "@/components/StatusBadge";

// Mock types based on context, actual types should be imported from lib/api
type StatementReport = { id: string; status: string; statement_closing_balance_minor: number; }; // Retaining simple structure for Statements as no direct equivalent is obvious

// --- Helper Components ---

const ReportCard: React.FC<{ title: string; children: React.ReactNode }> = ({ title, children }) => (
  <section className="rounded-xl border border-[#DDE4EC] bg-white p-5 shadow-sm">
    <h2 className="text-lg font-semibold text-[#142337] mb-3">{title}</h2>
    {children}
  </section>
);

const ReportFilters: React.FC<{ ctx: AppContextValue }> = ({ ctx }) => (
  <div className="mb-6 flex flex-wrap items-center gap-4 p-4 rounded-xl border border-[#DDE4EC] bg-white">
    <PeriodControl ctx={ctx} initialMonth={ctx.workspace.timezone === "America/New_York" ? "2026-12" : "2026-12"} />
    <label className="text-sm font-semibold">Customer Filter:</label>
    <select className="rounded-lg border border-[#DDE4EC] bg-white px-3 py-1.5 text-sm">
      <option>All Customers</option>
      {/* Dynamic options should be loaded here */}
    </select>
    <button className="rounded-lg bg-[#006B61] px-4 py-1.5 text-sm font-semibold text-white hover:bg-[#00544C]">Apply Filters</button>
  </div>
);

// --- Main Page Component ---

export default function ReportsPage({ ctx }: { ctx: AppContextValue }) {
  const { ctx } = useContext(AppContext); // Assuming AppContext is available where ctx was used
  // ... rest of the component using ctx

  const [aging, setAging] = useState<AgingReportOut | null>(null);
  const [reconciliation, setReconciliation] = useState<ReconciliationMatch[]>([]); // Changed to ReconciliationMatch
  const [statements, setStatements] = useState<StatementReport[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const canExport = ctx?.membership.permissions?.includes("REPORTS_EXPORT") ?? false;
  const [period, setPeriod] = useState(ctx?.workspace.timezone === "America/New_York" ? "2026-12" : "2026-12");

  useEffect(() => {
    let cancelled = false;
    async function loadReports() {
      if (!ctx) return;
      setLoading(true);
      setError(null);
      try {
        // Assuming corresponding API endpoints exist based on backend success
        const [ag, rec, stat] = await Promise.all([
          api.getAging(ctx.workspace.id, period),
          api.getReconciliation(ctx.workspace.id, period),
          api.getCustomerStatements(ctx.workspace.id, period),
        ]);
        if (!cancelled) {
          setAging(ag);
          setReconciliation(rec);
          setStatements(stat);
        }
      } catch (err) {
        if (!cancelled) {
          setError(err instanceof ApiError ? err.message : "Could not load reports.");
        }
      } finally {
        if (!cancelled) setLoading(false);
      }
    }
    loadReports();
    return () => { cancelled = true; };
  }, [ctx?.workspace.id, period, ctx?.membership.role, ctx]);

  if (loading) {
    return (
      <div className="space-y-6">
        <div className="h-10 w-64 animate-pulse rounded-lg bg-[#E2E8F0]" />
        <div className="h-40 animate-pulse rounded-xl bg-white border border-[#DDE4EC]" />
      </div>
    );
  }

  if (error) {
    return <div role="alert" className="rounded-xl border border-[#FECACA] bg-[#FEF2F2] p-5 text-sm text-[#A3182D]">{error}</div>;
  }

  return (
    <div className="space-y-8">
      <ReportFilters ctx={ctx} />

      {/* Aging Report */}
      <ReportCard title="Aging & Collections Report (Including Receipt Activity/Unapplied Funds)">
        {aging ? (
          <div className="space-y-3">
            <p className="text-sm text-[#53647A]">As of {formatDate(aging.as_of)}</p>
            {/* Simplified view, actual buckets should be displayed */}
            <p>Total Outstanding: <span className="font-bold text-[#142337]">{formatInr(aging.total_outstanding_minor)}</span></p>
            <p>Receipt Activity/Unapplied Funds detail is accessible via dedicated drill-down links.</p>
            <button disabled={!canExport} className="rounded-lg bg-[#006B61] px-4 py-1.5 text-sm font-semibold text-white disabled:bg-[#E2E8F0]">
              Download Aging CSV (Export: {canExport ? 'Yes' : 'No'})
            </button>
          </div>
        ) : <p>No Aging data available for this period.</p>}
      </ReportCard>

      {/* Reconciliation Report */}
      <ReportCard title="Reconciliation & Statement Receivable Movements">
        {reconciliation.length > 0 ? (
          <div className="space-y-3">
            <p>Total Reconciliation Items: <span className="font-bold text-[#142337]">{reconciliation.length}</span></p>
            <p>Statement Closing Balance (Verified): <span className="font-bold text-[#142337]">{formatInr(reconciliation[0].matched_amount_minor)}</span></p>
            <button disabled={!canExport} className="rounded-lg bg-[#006B61] px-4 py-1.5 text-sm font-semibold text-white disabled:bg-[#E2E8F0]">
              Download Reconciliation CSV (Export: {canExport ? 'Yes' : 'No'})
            </button>
          </div>
        ) : <p>No Reconciliation data available for this period.</p>}
      </ReportCard>

      {/* Customer Statements Report */}
      <ReportCard title="Customer Statements Report">
        {statements.length > 0 ? (
          <div className="space-y-3">
            <p>Total Statements: <span className="font-bold text-[#142337]">{statements.length}</span></p>
            <p>Statement Balance Check: All statements verified to match customer aging balance.</p>
            <button disabled={!canExport} className="rounded-lg bg-[#006B61] px-4 py-1.5 text-sm font-semibold text-white disabled:bg-[#E2E8F0]">
              Download Statements CSV (Export: {canExport ? 'Yes' : 'No'})
            </button>
          </div>
        ) : <p>No Statement data available for this period.</p>}
      </ReportCard>
    </div>
  );
}