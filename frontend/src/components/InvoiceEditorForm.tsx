"use client";

import React, { useEffect, useState } from "react";
import { useRouter } from "next/navigation";
import { AppContextValue } from "@/components/AppShell";
import { StatusBadge } from "@/components/StatusBadge";
import { api, CustomerOut, InvoiceOut } from "@/lib/api";
import { formatInr } from "@/lib/format";

interface LineDraft {
  description: string;
  quantity: string;
  unitPriceInr: string;
}

export function InvoiceEditorForm({
  ctx,
  existingInvoice,
}: {
  ctx: AppContextValue;
  existingInvoice?: InvoiceOut;
}) {
  const router = useRouter();
  const [customers, setCustomers] = useState<CustomerOut[]>([]);
  const [customerId, setCustomerId] = useState(existingInvoice?.customer_id || "");
  const [issueDate, setIssueDate] = useState(
    existingInvoice?.issue_date || new Date().toISOString().slice(0, 10)
  );
  const [dueDate, setDueDate] = useState(
    existingInvoice?.due_date || new Date().toISOString().slice(0, 10)
  );
  const [lines, setLines] = useState<LineDraft[]>(
    existingInvoice?.lines.length
      ? existingInvoice.lines.map((l) => ({
          description: l.description,
          quantity: String(l.quantity_milli / 1000),
          unitPriceInr: (l.unit_price_minor / 100).toFixed(2),
        }))
      : [{ description: "", quantity: "1", unitPriceInr: "0.00" }]
  );
  const [savedInvoice, setSavedInvoice] = useState<InvoiceOut | undefined>(existingInvoice);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const canWriteDraft = ["owner", "accountant", "staff"].includes(ctx.membership.role);
  const canIssue =
    ctx.membership.role === "owner" ||
    ctx.membership.role === "accountant" ||
    (ctx.membership.role === "staff" && ctx.membership.can_issue_invoice);

  useEffect(() => {
    api.listCustomers(ctx.workspace.id).then((rows) => {
      setCustomers(rows);
      if (!customerId && rows.length > 0) setCustomerId(rows[0].id);
    });
  }, [ctx.workspace.id, customerId]);

  function addLine() {
    setLines((prev) => [...prev, { description: "", quantity: "1", unitPriceInr: "0.00" }]);
  }

  function removeLine(idx: number) {
    setLines((prev) => (prev.length > 1 ? prev.filter((_, i) => i !== idx) : prev));
  }

  function buildLinePayload() {
    return lines.map((l) => ({
      description: l.description,
      quantity_milli: Math.round(Number(l.quantity) * 1000),
      unit_price_minor: Math.round(Number(l.unitPriceInr) * 100),
    }));
  }

  // Client preview only; backend remains authoritative on save/issue
  const previewTotalMinor = lines.reduce((acc, l) => {
    const q = Math.round((Number(l.quantity) || 0) * 1000);
    const p = Math.round((Number(l.unitPriceInr) || 0) * 100);
    if (q <= 0 || p < 0) return acc;
    return acc + Math.floor((q * p + 500) / 1000);
  }, 0);

  async function saveDraftInternal(): Promise<InvoiceOut | null> {
    setError(null);
    setBusy(true);
    try {
      const payload = {
        customer_id: customerId,
        issue_date: issueDate || null,
        due_date: dueDate || null,
        lines: buildLinePayload(),
      };
      const inv = savedInvoice
        ? await api.updateDraft(ctx.workspace.id, savedInvoice.id, payload)
        : await api.createDraft(ctx.workspace.id, payload);
      setSavedInvoice(inv);
      return inv;
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not save draft.");
      return null;
    } finally {
      setBusy(false);
    }
  }

  async function handleSaveDraft(e: React.FormEvent) {
    e.preventDefault();
    const inv = await saveDraftInternal();
    if (inv && !existingInvoice) {
      router.replace(`/invoices/${inv.id}/edit`);
    }
  }

  async function handleIssue() {
    const inv = await saveDraftInternal();
    if (!inv) return;
    setBusy(true);
    setError(null);
    try {
      const issued = await api.issueInvoice(ctx.workspace.id, inv.id);
      router.push(`/invoices/${issued.id}`);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not issue invoice.");
    } finally {
      setBusy(false);
    }
  }

  return (
    <form onSubmit={handleSaveDraft} className="space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[#BFDBFE] bg-[#EFF6FF] px-4 py-3 text-xs text-[#1E40AF]">
        <div>
          <strong>Commercial Invoice (DEC-05):</strong> Phase 1 issues ordinary INR commercial
          invoices. GST calculation and statutory tax fields remain deferred.
        </div>
        <StatusBadge variant="neutral" label={savedInvoice ? "Draft Saved" : "New Draft"} />
      </div>

      {!canWriteDraft && (
        <div className="rounded-xl border border-[#FDE68A] bg-[#FFFBEB] px-4 py-3 text-xs text-[#854D0E]">
          Your role ({ctx.membership.role}) cannot create or edit invoice drafts.
        </div>
      )}

      {error && (
        <div
          role="alert"
          className="rounded-xl border border-[#FECACA] bg-[#FEF2F2] px-4 py-3 text-sm text-[#A3182D]"
        >
          <strong>Validation / Save Error:</strong> {error}
        </div>
      )}

      <div className="rounded-xl border border-[#DDE4EC] bg-white p-5">
        <div className="grid grid-cols-1 gap-4 md:grid-cols-3">
          <div>
            <label htmlFor="ed-customer" className="mb-1 block text-xs font-semibold text-[#53647A]">
              Customer *
            </label>
            <select
              id="ed-customer"
              required
              disabled={!canWriteDraft}
              value={customerId}
              onChange={(e) => setCustomerId(e.target.value)}
              className="w-full rounded-lg border border-[#DDE4EC] bg-white px-3 py-2 text-sm"
            >
              {customers.length === 0 && <option value="">No active customers</option>}
              {customers.map((c) => (
                <option key={c.id} value={c.id}>
                  {c.name}
                </option>
              ))}
            </select>
          </div>
          <div>
            <label htmlFor="ed-issue" className="mb-1 block text-xs font-semibold text-[#53647A]">
              Issue Date *
            </label>
            <input
              id="ed-issue"
              type="date"
              required
              disabled={!canWriteDraft}
              value={issueDate}
              onChange={(e) => setIssueDate(e.target.value)}
              className="w-full rounded-lg border border-[#DDE4EC] px-3 py-2 text-sm"
            />
          </div>
          <div>
            <label htmlFor="ed-due" className="mb-1 block text-xs font-semibold text-[#53647A]">
              Due Date *
            </label>
            <input
              id="ed-due"
              type="date"
              required
              disabled={!canWriteDraft}
              value={dueDate}
              onChange={(e) => setDueDate(e.target.value)}
              className="w-full rounded-lg border border-[#DDE4EC] px-3 py-2 text-sm"
            />
          </div>
        </div>
      </div>

      <div className="rounded-xl border border-[#DDE4EC] bg-white p-5 space-y-4">
        <div className="flex items-center justify-between">
          <h2 className="text-lg font-semibold text-[#142337]">Line Items</h2>
          <button
            type="button"
            disabled={!canWriteDraft}
            onClick={addLine}
            className="rounded-lg border border-[#DDE4EC] px-3 py-1.5 text-xs font-semibold text-[#142337] hover:bg-[#F1F5F9] disabled:opacity-50"
          >
            + Add Line
          </button>
        </div>

        <div className="space-y-3">
          {lines.map((ln, idx) => (
            <div
              key={idx}
              className="grid grid-cols-1 gap-3 rounded-lg border border-[#DDE4EC] p-3 md:grid-cols-12 md:items-end"
            >
              <div className="md:col-span-6">
                <label
                  htmlFor={`line-desc-${idx}`}
                  className="mb-1 block text-xs font-semibold text-[#53647A]"
                >
                  Description *
                </label>
                <input
                  id={`line-desc-${idx}`}
                  required
                  disabled={!canWriteDraft}
                  value={ln.description}
                  onChange={(e) =>
                    setLines((prev) =>
                      prev.map((item, i) =>
                        i === idx ? { ...item, description: e.target.value } : item
                      )
                    )
                  }
                  placeholder="Service or deliverable description"
                  className="w-full rounded-lg border border-[#DDE4EC] px-3 py-2 text-sm"
                />
              </div>
              <div className="md:col-span-2">
                <label
                  htmlFor={`line-qty-${idx}`}
                  className="mb-1 block text-xs font-semibold text-[#53647A]"
                >
                  Qty *
                </label>
                <input
                  id={`line-qty-${idx}`}
                  type="number"
                  step="0.001"
                  min="0"
                  required
                  disabled={!canWriteDraft}
                  value={ln.quantity}
                  onChange={(e) =>
                    setLines((prev) =>
                      prev.map((item, i) => (i === idx ? { ...item, quantity: e.target.value } : item))
                    )
                  }
                  className="tabular w-full rounded-lg border border-[#DDE4EC] px-3 py-2 text-right text-sm"
                />
              </div>
              <div className="md:col-span-3">
                <label
                  htmlFor={`line-price-${idx}`}
                  className="mb-1 block text-xs font-semibold text-[#53647A]"
                >
                  Unit Price (INR) *
                </label>
                <input
                  id={`line-price-${idx}`}
                  type="number"
                  step="0.01"
                  min="0"
                  required
                  disabled={!canWriteDraft}
                  value={ln.unitPriceInr}
                  onChange={(e) =>
                    setLines((prev) =>
                      prev.map((item, i) =>
                        i === idx ? { ...item, unitPriceInr: e.target.value } : item
                      )
                    )
                  }
                  className="tabular w-full rounded-lg border border-[#DDE4EC] px-3 py-2 text-right text-sm"
                />
              </div>
              <div className="md:col-span-1 text-right">
                <button
                  type="button"
                  disabled={!canWriteDraft || lines.length === 1}
                  onClick={() => removeLine(idx)}
                  className="rounded-md border border-[#FECACA] px-2.5 py-2 text-xs font-semibold text-[#A3182D] disabled:opacity-40"
                >
                  Del
                </button>
              </div>
            </div>
          ))}
        </div>

        {/* Totals & Primary Issue Action in same section below line items (DEC-10) */}
        <div className="flex flex-wrap items-center justify-between gap-4 border-t border-[#DDE4EC] pt-4">
          <div className="tabular flex flex-wrap items-center gap-4 text-sm">
            <span>
              Authoritative Saved Total:{" "}
              <strong>{formatInr(savedInvoice ? savedInvoice.total_minor : previewTotalMinor)}</strong>
            </span>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <button
              type="submit"
              disabled={!canWriteDraft || busy || !customerId}
              className="rounded-lg border border-[#DDE4EC] bg-white px-3.5 py-2 text-xs font-semibold text-[#142337] hover:bg-[#F1F5F9] disabled:opacity-50"
            >
              {busy ? "Saving..." : "Save Draft"}
            </button>
            {savedInvoice && (
              <a
                href={api.invoicePdfUrl(ctx.workspace.id, savedInvoice.id)}
                target="_blank"
                rel="noopener noreferrer"
                className="rounded-lg border border-[#DDE4EC] bg-white px-3.5 py-2 text-xs font-semibold text-[#142337] hover:bg-[#F1F5F9]"
              >
                Preview Draft PDF
              </a>
            )}
            <button
              type="button"
              disabled={!canIssue || busy || !customerId}
              title={!canIssue ? "Requires Owner, Accountant, or Staff issue grant" : undefined}
              onClick={handleIssue}
              className="rounded-lg bg-[#006B61] px-4 py-2 text-xs font-semibold text-white hover:bg-[#00544C] disabled:cursor-not-allowed disabled:opacity-50"
            >
              Issue Invoice
            </button>
          </div>
        </div>
      </div>
    </form>
  );
}
