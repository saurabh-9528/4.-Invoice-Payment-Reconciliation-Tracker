"use client";

import { useEffect, useState, type FormEvent, type ReactNode } from "react";
import { AppShell, type AppContextValue } from "@/components/AppShell";
import { PeriodControl } from "@/components/PeriodControl";
import { api, type AgingReportOut, type CustomerOut, type CustomerStatementOut, type ReconciliationReportOut } from "@/lib/api";
import { formatDate, formatInr } from "@/lib/format";

const input = "rounded-lg border border-[#DDE4EC] bg-white px-3 py-2 text-[#142337]";
const button = "rounded-lg bg-[#006B61] px-4 py-2 text-sm font-semibold text-white disabled:opacity-60";
const card = "min-w-0 space-y-4 rounded-xl border border-[#DDE4EC] bg-white p-4";

function localDate(timezone: string) {
  return new Intl.DateTimeFormat("sv-SE", {
    timeZone: timezone, year: "numeric", month: "2-digit", day: "2-digit",
  }).format(new Date());
}

export default function ReportsPage() {
  return (
    <AppShell title="Reports">
      {(ctx) => <ReportsContent key={ctx.workspace.id} ctx={ctx} />}
    </AppShell>
  );
}

function Metrics({ values }: { values: Record<string, number> }) {
  return (
    <dl className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
      {Object.entries(values).map(([key, value]) => (
        <div key={key} className="rounded-lg bg-[#F5F7FB] p-3">
          <dt className="text-sm capitalize">{key.replace(/_minor$/, "").replaceAll("_", " ")}</dt>
          <dd className="font-semibold">{key.endsWith("_minor") ? formatInr(value) : value.toLocaleString()}</dd>
        </div>
      ))}
    </dl>
  );
}

function Rows({ label, headers, rows }: { label: string; headers: string[]; rows: Array<{ id: string; cells: ReactNode[] }> }) {
  if (!rows.length) return <p className="text-sm text-[#53647A]">No records for these filters.</p>;
  return (
    <div role="region" aria-label={label} tabIndex={0} className="overflow-x-auto rounded-sm focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#006B61]">
      <table className="w-full bg-white text-left text-sm text-[#142337]">
        <thead><tr>{headers.map((label) => <th key={label} scope="col" className="border-b px-3 py-2">{label}</th>)}</tr></thead>
        <tbody>{rows.map(({ id, cells }) => (
          <tr key={id}>{cells.map((cell, i) => <td key={headers[i]} className="border-b px-3 py-2">{cell}</td>)}</tr>
        ))}</tbody>
      </table>
    </div>
  );
}

function ReportsContent({ ctx }: { ctx: AppContextValue }) {
  const wsId = ctx.workspace.id;
  const [filters, setFilters] = useState(() => {
    const today = localDate(ctx.workspace.timezone);
    return { asOf: today, from: `${today.slice(0, 7)}-01`, to: today, customer: "" };
  });
  const [draft, setDraft] = useState(filters);
  const [customers, setCustomers] = useState<CustomerOut[]>([]);
  const [aging, setAging] = useState<AgingReportOut | null>(null);
  const [reconciliation, setReconciliation] = useState<ReconciliationReportOut | null>(null);
  const [statement, setStatement] = useState<CustomerStatementOut | null>(null);
  const [loading, setLoading] = useState(true);
  const [exporting, setExporting] = useState(false);
  const [loadError, setLoadError] = useState("");
  const [actionError, setActionError] = useState("");
  const { role, can_export } = ctx.membership;
  const canExport = role === "owner" || role === "accountant" || (role === "auditor" && can_export);
  const month = filters.asOf.slice(0, 7);

  useEffect(() => {
    let active = true;
    api.listCustomers(wsId, "", true).then((result) => {
      if (active) setCustomers(result);
    }).catch((error: unknown) => {
      if (active) setActionError(error instanceof Error ? error.message : "Could not load customers.");
    });
    return () => { active = false; };
  }, [wsId]);

  useEffect(() => {
    let active = true;
    Promise.all([
      api.getAging(wsId, filters.asOf, filters.customer),
      api.getReconciliationReport(wsId, filters.from, filters.to),
      filters.customer ? api.getCustomerStatement(wsId, filters.customer, filters.from, filters.to) : null,
    ]).then(([agingReport, reconciliationReport, customerStatement]) => {
      if (!active) return;
      setAging(agingReport);
      setReconciliation(reconciliationReport);
      setStatement(customerStatement);
    }).catch((error: unknown) => {
      if (active) setLoadError(error instanceof Error ? error.message : "Could not load reports.");
    }).finally(() => {
      if (active) setLoading(false);
    });
    return () => { active = false; };
  }, [wsId, filters]);

  function apply(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setActionError("");
    if (draft.from > draft.to) {
      setActionError("Start date must be on or before the end date.");
      return;
    }
    setLoading(true);
    setLoadError("");
    setFilters({ ...draft });
  }

  async function download(filename: string, fetchCsv: () => Promise<Blob>) {
    if (!canExport || exporting) return;
    setExporting(true);
    setActionError("");
    try {
      const url = URL.createObjectURL(await fetchCsv());
      const anchor = document.createElement("a");
      anchor.href = url;
      anchor.download = filename;
      document.body.appendChild(anchor);
      anchor.click();
      anchor.remove();
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (error: unknown) {
      setActionError(error instanceof Error ? error.message : "Could not download the CSV.");
    } finally {
      setExporting(false);
    }
  }

  return (
    <div className="space-y-5">
      <PeriodControl key={month} ctx={ctx} initialMonth={month} />
      <form onSubmit={apply} className={card}>
        <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
          <label className="grid gap-1">Aging as of<input className={input} type="date" required value={draft.asOf} onChange={(e) => setDraft({ ...draft, asOf: e.target.value })} /></label>
          <label className="grid gap-1">From date<input className={input} type="date" required value={draft.from} onChange={(e) => setDraft({ ...draft, from: e.target.value })} /></label>
          <label className="grid gap-1">To date<input className={input} type="date" required value={draft.to} onChange={(e) => setDraft({ ...draft, to: e.target.value })} /></label>
          <label className="grid min-w-0 gap-1">Customer<select className={input} value={draft.customer} onChange={(e) => setDraft({ ...draft, customer: e.target.value })}>
            <option value="">All customers</option>
            {customers.map((customer) => <option key={customer.id} value={customer.id}>{customer.name}</option>)}
          </select></label>
        </div>
        <button className={button} type="submit">Apply filters</button>
      </form>
      {actionError && <p role="alert" className="text-[#A3182D]">{actionError}</p>}
      {loading ? <p role="status">Loading reports…</p> : loadError ? <p role="alert">{loadError}</p> : (
        <>
          {aging && <section className={card}>
            <h2 className="text-lg font-semibold">Receivables Aging</h2>
            <p>As of {formatDate(aging.as_of)}</p>
            <Metrics values={{ total_outstanding_minor: aging.total_outstanding_minor, current_minor: aging.buckets.current, days_1_30_minor: aging.buckets.days_1_30, days_31_60_minor: aging.buckets.days_31_60, days_61_90_minor: aging.buckets.days_61_90, days_90_plus_minor: aging.buckets.days_90_plus }} />
            <Rows label="Invoice aging" headers={["Invoice", "Due date", "Outstanding"]} rows={aging.items.map((row) => ({ id: row.invoice_id, cells: [row.invoice_number ?? row.invoice_id, formatDate(row.due_date), formatInr(row.outstanding_minor)] }))} />
            {canExport && <button type="button" className={button} disabled={exporting} onClick={() => download(`aging-${filters.asOf}.csv`, () => api.exportAging(wsId, filters.asOf, filters.customer))}>Download Aging CSV</button>}
          </section>}
          {reconciliation && <section className={card}>
            <h2 className="text-lg font-semibold">Reconciliation &amp; Collections</h2>
            <Metrics values={{ ...reconciliation.collection, ...reconciliation.reconciliation }} />
            <h3 className="font-semibold">Unmatched bank credits</h3>
            <Rows label="Unmatched bank credits" headers={["Date", "Remaining"]} rows={reconciliation.unmatched_bank_credits.map((row) => ({ id: row.bank_transaction_id, cells: [formatDate(row.txn_date), formatInr(row.remaining_minor)] }))} />
            <h3 className="font-semibold">Unmatched payouts</h3>
            <Rows label="Unmatched payouts" headers={["Settlement date", "Net"]} rows={reconciliation.unmatched_payouts.map((row) => ({ id: row.payout_id, cells: [formatDate(row.settlement_date), formatInr(row.net_minor)] }))} />
            {canExport && <button type="button" className={button} disabled={exporting} onClick={() => download(`reconciliation-${filters.from}-${filters.to}.csv`, () => api.exportReconciliation(wsId, filters.from, filters.to))}>Download Reconciliation CSV</button>}
          </section>}
          <section className={card}>
            <h2 className="text-lg font-semibold">Customer Statement</h2>
            {statement ? <>
              <Metrics values={{ opening_balance_minor: statement.summary.opening_balance_minor, closing_balance_minor: statement.summary.closing_balance_minor }} />
              <h3 className="font-semibold">Receivable movements</h3>
              <Rows label="Receivable movements" headers={["Date", "Description", "Movement", "Running balance"]} rows={statement.receivable_movements.map((row) => ({ id: row.entry_id, cells: [formatDate(row.entry_date), row.description, formatInr(row.receivable_delta_minor), formatInr(row.running_balance_minor)] }))} />
              <h3 className="font-semibold">Receipt activity</h3>
              <Metrics values={statement.receipts_summary} />
              <Rows label="Receipt activity" headers={["Date", "Receipt amount", "Unapplied"]} rows={statement.receipts.map((row) => ({ id: row.receipt_id, cells: [formatDate(row.receipt_date), formatInr(row.amount_minor), formatInr(row.unapplied_minor)] }))} />
              {canExport && <button type="button" className={button} disabled={exporting} onClick={() => download(`statement-${filters.from}-${filters.to}.csv`, () => api.exportCustomerStatement(wsId, filters.customer, filters.from, filters.to))}>Download Statement CSV</button>}
            </> : <p>Select a customer and apply filters to view a statement.</p>}
          </section>
        </>
      )}
    </div>
  );
}
