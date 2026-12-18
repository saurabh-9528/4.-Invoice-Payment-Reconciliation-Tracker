"use client";

import React, { useCallback, useEffect, useState } from "react";
import Link from "next/link";
import { useParams } from "next/navigation";
import { AppContextValue, AppShell } from "@/components/AppShell";
import { StatusBadge } from "@/components/StatusBadge";
import { api, InvoiceOut } from "@/lib/api";
import { formatDate, formatInr, formatQty } from "@/lib/format";

function InvoiceDetailInner({ ctx }: { ctx: AppContextValue }) {
  const params = useParams<{ id: string }>();
  const [inv, setInv] = useState<InvoiceOut | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [voidReason, setVoidReason] = useState("");
  const [cnAmountInr, setCnAmountInr] = useState("");
  const [cnReason, setCnReason] = useState("");
  const [busy, setBusy] = useState(false);

  const canIssueVoid =
    ctx.membership.role === "owner" ||
    ctx.membership.role === "accountant" ||
    (ctx.membership.role === "staff" && ctx.membership.can_issue_invoice);

  const load = useCallback(async () => {
    try {
      const data = await api.getInvoice(ctx.workspace.id, params.id);
      setInv(data);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load invoice.");
    }
  }, [ctx.workspace.id, params.id]);

  useEffect(() => {
    load();
  }, [load]);

  async function handleVoid(e: React.FormEvent) {
    e.preventDefault();
    if (!inv) return;
    setBusy(true);
    setError(null);
    try {
      const updated = await api.voidInvoice(ctx.workspace.id, inv.id, voidReason);
      setInv(updated);
      setVoidReason("");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Void failed.");
    } finally {
      setBusy(false);
    }
  }

  async function handleCreditNote(e: React.FormEvent) {
    e.preventDefault();
    if (!inv) return;
    setBusy(true);
    setError(null);
    try {
      await api.createCreditNote(ctx.workspace.id, inv.id, {
        issue_date: new Date().toISOString().slice(0, 10),
        amount_minor: Math.round(Number(cnAmountInr) * 100),
        reason: cnReason,
      });
      setCnAmountInr("");
      setCnReason("");
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Credit note failed.");
    } finally {
      setBusy(false);
    }
  }

  if (!inv && !error) {
    return <div className="h-48 animate-pulse rounded-xl border border-[#DDE4EC] bg-white" />;
  }

  if (!inv) {
    return (
      <div role="alert" className="rounded-xl border border-[#FECACA] bg-[#FEF2F2] p-4 text-sm text-[#A3182D]">
        {error}
      </div>
    );
  }

  const custSnap = inv.customer_snapshot as { name?: string; email?: string } | null;
  const supSnap = inv.supplier_snapshot as { name?: string } | null;

  return (
    <div className="space-y-5">
      {error && (
        <div role="alert" className="rounded-xl border border-[#FECACA] bg-[#FEF2F2] px-4 py-3 text-sm text-[#A3182D]">
          {error}
        </div>
      )}

      <div className="rounded-xl border border-[#DDE4EC] bg-white p-5 space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex flex-wrap items-center gap-2">
            {inv.is_opening_balance && (
              <StatusBadge variant="teal" label="Opening invoice" />
            )}
            {inv.lifecycle_status === "draft" ? (
              <StatusBadge variant="neutral" label="Draft" />
            ) : inv.lifecycle_status === "void" ? (
              <StatusBadge variant="neutral" label="Void" />
            ) : (
              <StatusBadge variant="teal" label="Issued (Snapshot Locked)" />
            )}
            {inv.lifecycle_status === "issued" && (
              <StatusBadge
                variant={inv.payment_status === "paid" ? "success" : "warning"}
                label={inv.payment_status === "paid" ? "Paid" : "Unpaid"}
              />
            )}
            {inv.overdue_status === "overdue" && (
              <StatusBadge variant="error" label="Overdue" />
            )}
          </div>
          <div className="flex flex-wrap gap-2">
            {inv.lifecycle_status === "draft" && (
              <Link
                href={`/invoices/${inv.id}/edit`}
                className="rounded-lg border border-[#DDE4EC] px-3 py-1.5 text-xs font-semibold text-[#142337]"
              >
                Edit Draft
              </Link>
            )}
            {!inv.is_opening_balance && (
              <a
                href={api.invoicePdfUrl(ctx.workspace.id, inv.id)}
                target="_blank"
                rel="noopener noreferrer"
                className="rounded-lg bg-[#006B61] px-3.5 py-1.5 text-xs font-semibold text-white hover:bg-[#00544C]"
              >
                Download PDF
              </a>
            )}
          </div>
        </div>

        {inv.is_opening_balance && (
          <div role="status" className="rounded-lg border border-[#A7E3D3] bg-[#E6F4F2] p-3 text-sm text-[#006B61]">
            <strong>Opening invoice.</strong> This internal receivable becomes
            visible on {formatDate(inv.opening_balance_effective_date)}. It
            keeps the original invoice dates for aging and is not available as
            a client PDF or portal link.
          </div>
        )}

        <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
          <div className="rounded-lg border border-[#DDE4EC] p-3.5">
            <div className="text-xs font-semibold uppercase text-[#53647A]">Invoice Total</div>
            <div className="tabular mt-1 text-xl font-bold text-[#142337]">
              {formatInr(inv.total_minor)}
            </div>
          </div>
          <div className="rounded-lg border border-[#DDE4EC] p-3.5">
            <div className="text-xs font-semibold uppercase text-[#53647A]">Credit Notes</div>
            <div className="tabular mt-1 text-xl font-bold text-[#142337]">
              {formatInr(inv.credit_notes_applied_minor)}
            </div>
          </div>
          <div className="rounded-lg border border-[#DDE4EC] p-3.5">
            <div className="text-xs font-semibold uppercase text-[#53647A]">Remaining Balance</div>
            <div className="tabular mt-1 text-xl font-bold text-[#A3182D]">
              {formatInr(inv.outstanding_minor)}
            </div>
          </div>
        </div>

        {inv.lifecycle_status !== "draft" && (
          <div className="grid grid-cols-1 gap-3 rounded-lg bg-[#F8FAFC] p-3.5 text-xs text-[#53647A] md:grid-cols-2">
            <div>
              <strong>Supplier Snapshot:</strong> {supSnap?.name || ctx.workspace.name}
            </div>
            <div>
              <strong>Customer Snapshot:</strong> {custSnap?.name || "—"}{" "}
              {custSnap?.email ? `(${custSnap.email})` : ""}
            </div>
          </div>
        )}
      </div>

      <section className="rounded-xl border border-[#DDE4EC] bg-white p-5">
        <h2 className="mb-3 text-base font-semibold text-[#142337]">Line Items</h2>
        <div className="overflow-x-auto" tabIndex={0} role="region" aria-label="Invoice line items">
          <table className="w-full border-collapse text-sm">
            <thead>
              <tr className="border-b border-[#DDE4EC] bg-[#F8FAFC] text-left text-xs font-semibold uppercase text-[#53647A]">
                <th className="px-3 py-2">Description</th>
                <th className="px-3 py-2 text-right">Qty</th>
                <th className="px-3 py-2 text-right">Unit Price</th>
                <th className="px-3 py-2 text-right">Line Total</th>
              </tr>
            </thead>
            <tbody>
              {inv.lines.map((ln) => (
                <tr key={ln.id} className="border-b border-[#DDE4EC]">
                  <td className="px-3 py-2">{ln.description}</td>
                  <td className="tabular px-3 py-2 text-right">{formatQty(ln.quantity_milli)}</td>
                  <td className="tabular px-3 py-2 text-right">{formatInr(ln.unit_price_minor)}</td>
                  <td className="tabular px-3 py-2 text-right font-semibold">
                    {formatInr(ln.line_total_minor)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>

      {inv.lifecycle_status === "issued" && (
        <div className="grid grid-cols-1 gap-5 md:grid-cols-2">
          <form
            onSubmit={handleCreditNote}
            className="rounded-xl border border-[#DDE4EC] bg-white p-5 space-y-3"
          >
            <h2 className="text-base font-semibold text-[#142337]">Issue Credit Note</h2>
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
              <div>
                <label htmlFor="cn-amt" className="mb-1 block text-xs font-semibold text-[#53647A]">
                  Amount (INR) *
                </label>
                <input
                  id="cn-amt"
                  type="number"
                  step="0.01"
                  min="0.01"
                  required
                  disabled={!canIssueVoid || busy}
                  value={cnAmountInr}
                  onChange={(e) => setCnAmountInr(e.target.value)}
                  className="tabular w-full rounded-lg border border-[#DDE4EC] px-3 py-2 text-sm"
                />
              </div>
              <div>
                <label htmlFor="cn-reason" className="mb-1 block text-xs font-semibold text-[#53647A]">
                  Reason *
                </label>
                <input
                  id="cn-reason"
                  required
                  disabled={!canIssueVoid || busy}
                  value={cnReason}
                  onChange={(e) => setCnReason(e.target.value)}
                  className="w-full rounded-lg border border-[#DDE4EC] px-3 py-2 text-sm"
                />
              </div>
            </div>
            <button
              type="submit"
              disabled={!canIssueVoid || busy}
              className="rounded-lg bg-[#006B61] px-3.5 py-2 text-xs font-semibold text-white disabled:opacity-50"
            >
              Issue Credit Note
            </button>
          </form>

          <form
            onSubmit={handleVoid}
            className="rounded-xl border border-[#FECACA] bg-white p-5 space-y-3"
          >
            <h2 className="text-base font-semibold text-[#A3182D]">Void Issued Invoice</h2>
            <p className="text-xs text-[#53647A]">
              Allowed only when zero credit notes or payments are applied.
            </p>
            <div>
              <label htmlFor="void-reason" className="mb-1 block text-xs font-semibold text-[#53647A]">
                Void Reason (Required) *
              </label>
              <input
                id="void-reason"
                required
                disabled={!canIssueVoid || busy || inv.credit_notes_applied_minor > 0}
                value={voidReason}
                onChange={(e) => setVoidReason(e.target.value)}
                className="w-full rounded-lg border border-[#DDE4EC] px-3 py-2 text-sm"
              />
            </div>
            <button
              type="submit"
              disabled={!canIssueVoid || busy || inv.credit_notes_applied_minor > 0}
              className="rounded-lg border border-[#FECACA] bg-[#FEF2F2] px-3.5 py-2 text-xs font-semibold text-[#A3182D] disabled:opacity-50"
            >
              Void Invoice
            </button>
          </form>
        </div>
      )}

      {inv.credit_notes.length > 0 && (
        <section className="rounded-xl border border-[#DDE4EC] bg-white p-5">
          <h2 className="mb-3 text-base font-semibold text-[#142337]">Credit Notes</h2>
          <div className="space-y-2 text-sm">
            {inv.credit_notes.map((cn) => (
              <div
                key={cn.id}
                className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-[#DDE4EC] p-3"
              >
                <div>
                  <span className="font-mono text-xs font-semibold">{cn.credit_note_number}</span> ·{" "}
                  <span className="text-xs text-[#53647A]">
                    {formatDate(cn.issue_date)} — {cn.reason}
                  </span>
                </div>
                <strong className="tabular">{formatInr(cn.amount_minor)}</strong>
              </div>
            ))}
          </div>
        </section>
      )}
    </div>
  );
}

export default function InvoiceDetailPage() {
  return (
    <AppShell title="Invoice Detail" subtitle="Immutable billing snapshot, PDF, and credit notes">
      {(ctx) => <InvoiceDetailInner ctx={ctx} />}
    </AppShell>
  );
}
