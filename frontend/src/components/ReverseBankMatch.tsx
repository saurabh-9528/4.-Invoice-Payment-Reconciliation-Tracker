"use client";

import { FormEvent, useRef, useState } from "react";
import { api, ApiError, BankDetail, InvoiceOut, ReconciliationMatch, ReconciliationReceipt, ReverseBankMatch as ReversalBody } from "@/lib/api";
import { formatInr } from "@/lib/format";

const secondary = "min-h-10 rounded-lg border border-[#DDE4EC] bg-white px-3 text-sm font-semibold disabled:opacity-50";
const danger = "min-h-10 rounded-lg bg-[#A3182D] px-3 text-sm font-semibold text-white disabled:bg-[#E2E8F0] disabled:text-[#53647A]";
type Attempt = { key: string; body: ReversalBody };

export function ReverseBankMatch({ ws, bank, match, receipt, invoices, refreshed }: {
  ws: string;
  bank: BankDetail;
  match: ReconciliationMatch;
  receipt: ReconciliationReceipt;
  invoices: InvoiceOut[];
  refreshed: (message?: string) => void;
}) {
  const [open, setOpen] = useState(false);
  const [reason, setReason] = useState("");
  const [error, setError] = useState("");
  const [pending, setPending] = useState(false);
  const [retry, setRetry] = useState<Attempt | null>(null);
  const running = useRef(false);
  const trigger = useRef<HTMLButtonElement>(null);
  const reasonField = useRef<HTMLTextAreaElement>(null);
  const active = match.allocations.filter((allocation) => allocation.status === "active");
  const invoiceDeltas = invoices.map((invoice) => ({
    invoice,
    delta: active.filter((allocation) => allocation.invoice_id === invoice.id)
      .reduce((sum, allocation) => sum + allocation.amount_minor, 0),
  })).filter(({ delta }) => delta > 0);

  function close() {
    setOpen(false);
    setReason("");
    setError("");
    requestAnimationFrame(() => trigger.current?.focus());
  }

  async function send(attempt: Attempt) {
    if (running.current) return;
    running.current = true;
    setPending(true);
    setError("");
    try {
      await api.reverseBankMatch(ws, match.match_id, attempt.key, attempt.body);
      setRetry(null);
      setOpen(false);
      refreshed("Bank match reversed.");
    } catch (failure) {
      if (!(failure instanceof ApiError) || failure.status >= 500 || failure.code === "CONFLICT_IDEMPOTENCY_IN_PROGRESS") {
        setRetry(attempt);
        setError("The reversal outcome is uncertain. Retry with the original request.");
      } else {
        setRetry(null);
        if (failure.code === "CONFLICT_STALE_BALANCE" || failure.code === "MATCH_ALREADY_REVERSED") {
          setOpen(false);
          setReason("");
          refreshed(failure.code === "MATCH_ALREADY_REVERSED"
            ? "This match was already reversed. The records have been refreshed."
            : "Balances changed. Review refreshed records and start a new reversal.");
        } else {
          setError(failure.message);
        }
      }
    } finally {
      running.current = false;
      setPending(false);
    }
  }

  function submit(event: FormEvent) {
    event.preventDefault();
    if (!reason.trim() || retry) return;
    void send({
      key: crypto.randomUUID(),
      body: {
        reason: reason.trim(),
        expected_version: match.version,
        expected_bank_txn_version: bank.version,
        expected_receipt_version: receipt.version,
        expected_invoice_versions: Object.fromEntries(invoiceDeltas.map(({ invoice }) => [invoice.id, invoice.version])),
      },
    });
  }

  return (
    <section aria-label="Bank match reversal" className="space-y-3">
      <button ref={trigger} type="button" className={secondary} aria-expanded={open} disabled={pending || !!retry}
        onClick={() => {
          if (open) close();
          else {
            setOpen(true);
            requestAnimationFrame(() => reasonField.current?.focus());
          }
        }}>Reverse Bank Match</button>
      {open && (
        <form className="space-y-3 rounded-lg border border-[#FECACA] bg-[#FFF7F7] p-3" onSubmit={submit}>
          <h4 className="font-bold text-[#A3182D]">Reverse bank match</h4>
          <p className="break-words text-sm">Match {match.match_id.slice(0, 8)} &middot; Receipt {receipt.reference || receipt.id.slice(0, 8)}</p>
          <dl className="grid gap-2 text-sm sm:grid-cols-2">
            <div><dt>Bank coverage</dt><dd className="font-semibold">{formatInr(bank.matched_minor)} &rarr; {formatInr(bank.matched_minor - match.matched_amount_minor)}</dd></div>
            <div><dt>Unmatched bank cash</dt><dd className="font-semibold">{formatInr(bank.remaining_minor)} &rarr; {formatInr(bank.remaining_minor + match.matched_amount_minor)}</dd></div>
          </dl>
          <p className="text-sm">{match.receipt_provenance === "created"
            ? "The bank-created receipt will be marked reversed if it has no dependent activity."
            : "The linked receipt and its independent allocations will be preserved."}</p>
          {active.length === 0 ? <p className="text-sm font-semibold">No allocations will be reversed. Invoice balances stay unchanged.</p> : (
            <>
              <ul className="list-disc space-y-1 pl-5 text-sm">
                {active.map((allocation) => {
                  const invoice = invoices.find((row) => row.id === allocation.invoice_id);
                  return <li key={allocation.id}>Allocation {allocation.id.slice(0, 8)} &middot; {invoice?.invoice_number || "Invoice"} &middot; {formatInr(allocation.amount_minor)}</li>;
                })}
              </ul>
              <dl className="space-y-1 text-sm">
                {invoiceDeltas.map(({ invoice, delta }) => (
                  <div key={invoice.id}>
                    <dt>{invoice.invoice_number || "Invoice"} outstanding</dt>
                    <dd className="font-semibold">{formatInr(invoice.outstanding_minor)} &rarr; {formatInr(Math.max(0, invoice.total_minor - invoice.credit_notes_applied_minor - invoice.active_allocated_minor + delta))}</dd>
                  </div>
                ))}
              </dl>
            </>
          )}
          <label className="block text-sm font-semibold">Reversal reason
            <textarea ref={reasonField} required maxLength={2000} value={reason} disabled={pending || !!retry}
              onChange={(event) => setReason(event.target.value)}
              className="mt-1 block w-full rounded-lg border border-[#94A3B8] bg-white p-2" />
          </label>
          {error && <p role="alert" className="text-sm font-semibold text-[#A3182D]">{error}</p>}
          <div className="flex flex-wrap gap-2">
            {retry
              ? <button type="button" className={danger} disabled={pending} onClick={() => void send(retry)}>Retry reversal</button>
              : <button type="submit" className={danger} disabled={pending || !reason.trim()}>{pending ? "Reversing..." : "Confirm Match Reversal"}</button>}
            <button type="button" className={secondary} disabled={pending || !!retry} onClick={close}>Cancel reversal</button>
          </div>
        </form>
      )}
    </section>
  );
}
