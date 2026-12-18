"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import Link from "next/link";
import { AppContextValue, AppShell } from "@/components/AppShell";
import { ReverseBankMatch } from "@/components/ReverseBankMatch";
import { ReviewCaseFlag } from "@/components/ReviewCaseFlag";
import { StatusBadge } from "@/components/StatusBadge";
import {
  api, ApiError, BankDetail, BankSuggestions, BankTransaction,
  ConfirmReconciliation, InvoiceOut, ReconciliationMatch, ReconciliationReceipt,
} from "@/lib/api";
import { formatDate, formatInr } from "@/lib/format";

const card = "min-w-0 rounded-xl border border-[#DDE4EC] bg-white";
const secondary = "inline-flex min-h-10 items-center rounded-lg border border-[#DDE4EC] bg-white px-3 py-2 text-sm font-semibold hover:bg-[#F1F5F9] disabled:opacity-50";
const primary = "min-h-10 rounded-lg bg-[#006B61] px-4 py-2 text-sm font-semibold text-white hover:bg-[#00544C] disabled:bg-[#E2E8F0] disabled:text-[#53647A]";
const muted = "text-sm text-[#53647A]";
const inputStyle = "w-full rounded-lg border border-[#94A3B8] bg-white px-3 py-2 text-sm";

const bankStatuses = {
  unmatched: ["neutral", "Unmatched"],
  suggested: ["teal", "Suggested"],
  partially_matched: ["warning", "Partially Matched"],
  matched: ["success", "Matched"],
  exception: ["error", "Exception"],
  ignored: ["neutral", "Ignored"],
} as const;

function BankBadge({ bank }: { bank: BankTransaction }) {
  const [variant, label] = bankStatuses[bank.reconciliation_status];
  return <StatusBadge variant={variant} label={label} />;
}

function errorMessage(error: unknown) {
  if (error instanceof ApiError && [401, 403].includes(error.status)) {
    return "Access denied. Your session or workspace permissions may have changed.";
  }
  return error instanceof Error ? error.message : "The request failed.";
}

function ErrorState({ message, retry }: { message: string; retry?: () => void }) {
  return (
    <div role="alert" className="rounded-lg border border-[#FECACA] bg-[#FEF2F2] p-3 text-sm text-[#A3182D]">
      <p>{message}</p>
      {retry && <button type="button" className={secondary + " mt-2"} onClick={retry}>Try again</button>}
    </div>
  );
}

function Money({ label, amount }: { label: string; amount: number }) {
  return (
    <div className="min-w-0">
      <dt className={muted}>{label}</dt>
      <dd className="mt-0.5 break-words font-semibold tabular">{formatInr(amount)}</dd>
    </div>
  );
}

function selectedFromUrl(ws: string) {
  const url = new URL(window.location.href);
  return url.searchParams.get("workspace") === ws ? url.searchParams.get("bank") : null;
}

function Workbench({ ctx }: { ctx: AppContextValue }) {
  const ws = ctx.workspace.id;
  const [selected, setSelected] = useState<string | null>(null);
  const [page, setPage] = useState({ offset: 0, revision: 0 });
  const [queue, setQueue] = useState<{ items: BankTransaction[]; next_offset: number | null } | null>(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);
  const queueHeading = useRef<HTMLHeadingElement>(null);
  const queueButtons = useRef(new Map<string, HTMLButtonElement>());

  useEffect(() => {
    const sync = () => setSelected(selectedFromUrl(ws));
    sync();
    window.addEventListener("popstate", sync);
    return () => window.removeEventListener("popstate", sync);
  }, [ws]);

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setError("");
    api.listBankTransactions(ws, page.offset, controller.signal).then(
      (data) => { if (!controller.signal.aborted) setQueue(data); },
      (failure) => { if (!controller.signal.aborted) setError(errorMessage(failure)); },
    ).finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [ws, page]);

  const refreshQueue = useCallback(() => setPage((current) => ({
    ...current, revision: current.revision + 1,
  })), []);

  function select(id: string | null) {
    const url = new URL(window.location.href);
    if (id) {
      url.searchParams.set("bank", id);
      url.searchParams.set("workspace", ws);
    } else {
      url.searchParams.delete("bank");
      url.searchParams.delete("workspace");
    }
    window.history.pushState(null, "", url);
    setSelected(id);
    if (!id) requestAnimationFrame(() => {
      (queueButtons.current.get(selected ?? "") ?? queueHeading.current)?.focus();
    });
  }

  return (
    <div className="grid min-w-0 items-start gap-5 lg:grid-cols-[minmax(0,2fr)_minmax(0,3fr)]">
      <section aria-labelledby="queue-heading" className={card + " p-4 " + (selected ? "hidden lg:block" : "")}>
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
          <h2 id="queue-heading" tabIndex={-1} ref={queueHeading} className="text-lg font-bold">Bank transaction queue</h2>
          <button type="button" className={secondary} onClick={refreshQueue} disabled={loading}>Refresh queue</button>
        </div>
        {error && <ErrorState message={error} retry={refreshQueue} />}
        {loading && <p role="status" className={muted}>Loading bank transactions...</p>}
        {!loading && !error && queue?.items.length === 0 && <p className={muted}>No bank credits in this workspace.</p>}
        {!error && queue && (
          <>
            <ul className="space-y-2">
              {queue.items.map((bank) => {
                const id = bank.bank_transaction_id;
                return (
                  <li key={id}>
                    <button
                      ref={(node) => { if (node) queueButtons.current.set(id, node); else queueButtons.current.delete(id); }}
                      type="button"
                      aria-pressed={selected === id}
                      onClick={() => select(id)}
                      className={`w-full rounded-lg border p-3 text-left hover:bg-[#F0FAF8] ${selected === id ? "border-[#006B61] bg-[#E6F4F2]" : "border-[#DDE4EC]"}`}
                    >
                      <span className="mb-2 flex flex-wrap items-center justify-between gap-2">
                        <span className={muted}>{formatDate(bank.txn_date)}</span><BankBadge bank={bank} />
                      </span>
                      <span className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
                        <strong className="min-w-0 break-words text-sm">{bank.raw_description}</strong>
                        <strong>{formatInr(bank.amount_minor)}</strong>
                      </span>
                      <span className={muted}>Unmatched bank cash {formatInr(bank.remaining_minor)}</span>
                    </button>
                  </li>
                );
              })}
            </ul>
            {(page.offset > 0 || queue.next_offset !== null) && (
              <div className="mt-3 flex flex-wrap gap-2" aria-label="Queue pagination">
                <button type="button" className={secondary} disabled={loading || page.offset === 0}
                  onClick={() => setPage({ offset: Math.max(0, page.offset - 25), revision: 0 })}>Previous</button>
                <button type="button" className={secondary} disabled={loading || queue.next_offset === null}
                  onClick={() => { if (queue.next_offset !== null) setPage({ offset: queue.next_offset, revision: 0 }); }}>Next</button>
              </div>
            )}
          </>
        )}
      </section>
      {selected ? (
        <Review key={selected} ctx={ctx} bankId={selected} back={() => select(null)} refreshQueue={refreshQueue} />
      ) : (
        <section className={card + " hidden p-6 lg:block"} aria-label="Bank credit review">
          <p className={muted}>Select a bank credit to review its evidence and matches.</p>
        </section>
      )}
    </div>
  );
}

interface MatchRecord {
  match: ReconciliationMatch;
  receipt: ReconciliationReceipt | null;
  invoices: InvoiceOut[];
}

interface ReviewData {
  bank: BankDetail;
  suggestions: BankSuggestions;
  matches: MatchRecord[];
}

async function loadReview(ws: string, bankId: string, signal: AbortSignal): Promise<ReviewData> {
  const [bank, suggestions] = await Promise.all([
    api.getBankTransaction(ws, bankId, signal),
    api.getBankSuggestions(ws, bankId, signal),
  ]);
  const matches = await Promise.all([...bank.active_matches, ...bank.reversed_matches].map(async ({ id }) => {
    const match = await api.getReconciliationMatch(ws, id, signal);
    const invoiceIds = [...new Set(match.allocations.map((allocation) => allocation.invoice_id))];
    const [receipt, invoices] = await Promise.all([
      match.target_type === "receipt" ? api.getReconciliationReceipt(ws, match.target_id, signal) : null,
      Promise.all(invoiceIds.map((invoiceId) => api.getInvoice(ws, invoiceId))),
    ]);
    return { match, receipt, invoices };
  }));
  return { bank, suggestions, matches };
}

type Pending = { key: string; body: ConfirmReconciliation };
type Stale = { previous: ReviewData; body: ConfirmReconciliation; oldReceipt?: ReconciliationReceipt };

function parsePaise(value: string) {
  if (!/^\d+(\.\d{1,2})?$/.test(value)) return 0;
  const [rupees, paise = ""] = value.split(".");
  const minor = Number(rupees) * 100 + Number(paise.padEnd(2, "0"));
  return Number.isSafeInteger(minor) ? minor : 0;
}

function Review({ ctx, bankId, back, refreshQueue }: {
  ctx: AppContextValue; bankId: string; back: () => void; refreshQueue: () => void;
}) {
  const ws = ctx.workspace.id;
  const writable = ["owner", "accountant"].includes(ctx.membership.role);
  const storageKey = `reconciliation:${ctx.user.id}:${ws}:${bankId}`;
  const [data, setData] = useState<ReviewData | null>(null);
  const [revision, setRevision] = useState(0);
  const [loadError, setLoadError] = useState("");
  const [loading, setLoading] = useState(true);
  const [mode, setMode] = useState<"invoice" | "receipt">("invoice");
  const [invoiceId, setInvoiceId] = useState("");
  const [receiptId, setReceiptId] = useState("");
  const [receiptRows, setReceiptRows] = useState<ReconciliationReceipt[] | null>(null);
  const [receiptError, setReceiptError] = useState("");
  const [amount, setAmount] = useState("");
  const [pending, setPending] = useState<Pending | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [feedback, setFeedback] = useState<{ text: string; error: boolean } | null>(null);
  const [stale, setStale] = useState<Stale | null>(null);
  const inFlight = useRef(false);
  const heading = useRef<HTMLHeadingElement>(null);
  const feedbackRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    heading.current?.focus();
    try {
      const saved = sessionStorage.getItem(storageKey);
      if (saved) setPending(JSON.parse(saved) as Pending);
    } catch { /* The current tab can still retry using in-memory state. */ }
  }, [storageKey]);

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setLoadError("");
    async function refresh() {
      try {
        const [current, invoice, receipt] = await Promise.all([
          loadReview(ws, bankId, controller.signal),
          stale?.body.allocations[0]
            ? api.getInvoice(ws, stale.body.allocations[0].invoice_id).catch(() => null)
            : null,
          stale?.body.existing_receipt_id
            ? api.getReconciliationReceipt(ws, stale.body.existing_receipt_id, controller.signal).catch(() => null)
            : null,
        ]);
        if (controller.signal.aborted) return;
        setData(current);
        if (stale) {
          const previous = stale.previous.bank;
          const changes = [
            `Unmatched bank cash: ${formatInr(previous.remaining_minor)} to ${formatInr(current.bank.remaining_minor)}.`,
          ];
          const selected = stale.previous.suggestions.candidates.find(
            (candidate) => candidate.invoice_id === stale.body.allocations[0]?.invoice_id,
          );
          if (selected) changes.push(invoice
            ? `Invoice outstanding: ${formatInr(selected.outstanding_minor)} to ${formatInr(invoice.outstanding_minor)}.`
            : "The selected invoice could not be refreshed.");
          if (stale.oldReceipt) changes.push(receipt
            ? `Remaining receipt bank coverage: ${formatInr(stale.oldReceipt.bank_coverage_remaining_minor)} to ${formatInr(receipt.bank_coverage_remaining_minor)}. Unapplied receipt amount: ${formatInr(receipt.payment_available_minor)}.`
            : "The selected receipt could not be refreshed.");
          setFeedback({ error: true, text: `Stale balance. ${changes.join(" ")} Review the refreshed records and select again.` });
        }
      } catch (error) {
        if (!controller.signal.aborted) setLoadError(errorMessage(error));
      } finally {
        if (!controller.signal.aborted) setLoading(false);
      }
    }
    void refresh();
    return () => controller.abort();
  }, [ws, bankId, revision, stale]);

  useEffect(() => {
    if (mode !== "receipt") return;
    const controller = new AbortController();
    setReceiptRows(null);
    setReceiptError("");
    api.listReconciliationReceipts(ws, controller.signal).then(
      (rows) => { if (!controller.signal.aborted) setReceiptRows(rows); },
      (error) => { if (!controller.signal.aborted) setReceiptError(errorMessage(error)); },
    );
    return () => controller.abort();
  }, [ws, mode, revision, stale]);

  useEffect(() => {
    if (feedback) feedbackRef.current?.focus();
  }, [feedback]);

  const bank = data?.bank;
  const candidate = data?.suggestions.candidates.find((row) => row.invoice_id === invoiceId);
  const receipts = receiptRows?.filter((receipt) =>
    receipt.status === "confirmed" && receipt.currency_code === ctx.workspace.base_currency &&
    receipt.bank_transaction_id !== bankId && receipt.bank_coverage_remaining_minor > 0 &&
    !data?.matches.some(({ match }) => match.status === "active" && match.target_type === "receipt" && match.target_id === receipt.id)
  );
  const receipt = receipts?.find((row) => row.id === receiptId);
  const minor = parsePaise(amount);
  const limit = !bank ? 0 : Math.min(bank.remaining_minor, mode === "invoice"
    ? candidate?.outstanding_minor ?? 0 : receipt?.bank_coverage_remaining_minor ?? 0);
  const eligible = bank?.direction === "credit" && bank.remaining_minor > 0 &&
    !["ignored", "exception"].includes(bank.reconciliation_status) &&
    !["confirmed_duplicate", "skipped_duplicate"].includes(bank.duplicate_review_status);
  const valid = writable && eligible && !loading && !loadError && !pending && minor > 0 && minor <= limit;

  function clearSelection() {
    setInvoiceId("");
    setReceiptId("");
    setAmount("");
  }

  function remember(value: Pending | null) {
    setPending(value);
    try {
      if (value) sessionStorage.setItem(storageKey, JSON.stringify(value));
      else sessionStorage.removeItem(storageKey);
    } catch { /* Keep the retry available in component state. */ }
  }

  async function send(attempt: Pending) {
    if (!writable || inFlight.current) return;
    inFlight.current = true;
    setSubmitting(true);
    remember(attempt);
    setFeedback(null);
    try {
      await api.confirmReconciliation(ws, attempt.key, attempt.body);
      remember(null);
      clearSelection();
      setStale(null);
      setFeedback({ error: false, text: "Match confirmed." });
      setLoading(true);
      setRevision((value) => value + 1);
      refreshQueue();
    } catch (error) {
      if (!(error instanceof ApiError) || error.status >= 500 ||
          error.message.includes("CONFLICT_IDEMPOTENCY_IN_PROGRESS")) {
        setFeedback({ error: true, text: "The confirmation outcome is uncertain. Retry the original confirmation to check the result." });
      } else {
        remember(null);
        if (error.status === 409 && error.message.includes("CONFLICT_STALE_BALANCE") && data) {
          clearSelection();
          setLoading(true);
          setStale({ previous: data, body: attempt.body, oldReceipt: receipt });
          setFeedback({ error: true, text: "Stale balance. Refreshing the bank credit and selected records..." });
          refreshQueue();
        } else {
          setFeedback({ error: true, text: errorMessage(error) });
        }
      }
    } finally {
      inFlight.current = false;
      setSubmitting(false);
    }
  }

  function confirm() {
    if (!valid || !bank) return;
    const body: ConfirmReconciliation = {
      bank_transaction_id: bankId,
      expected_bank_txn_version: bank.version,
      allocations: [],
    };
    if (mode === "invoice" && candidate) {
      body.allocations.push({
        invoice_id: candidate.invoice_id,
        amount_minor: minor,
        expected_invoice_version: candidate.invoice_version,
      });
    } else if (receipt) {
      body.existing_receipt_id = receipt.id;
      body.expected_receipt_version = receipt.version;
      body.matched_amount_minor = minor;
    } else {
      return;
    }
    void send({ key: crypto.randomUUID(), body });
  }

  return (
    <section aria-labelledby="review-heading" className={card + " space-y-4 p-4 sm:p-5"}>
      <button type="button" className={secondary} onClick={back} disabled={submitting}>Back to queue</button>
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div className="min-w-0">
          <h2 id="review-heading" ref={heading} tabIndex={-1} className="text-lg font-bold">Bank credit review</h2>
          {bank && <p className={muted + " break-words"}>{bank.raw_description} &middot; {formatDate(bank.txn_date)}</p>}
        </div>
        {bank && <BankBadge bank={bank} />}
      </div>
      {feedback && (
        <div ref={feedbackRef} tabIndex={-1} role={feedback.error ? "alert" : "status"}
          className={`rounded-lg border p-3 text-sm ${feedback.error ? "border-[#FECACA] bg-[#FEF2F2] text-[#A3182D]" : "border-[#A7E3D3] bg-[#E6F4F2] text-[#006B61]"}`}>
          {feedback.text}
        </div>
      )}
      {pending && !submitting && writable && (
        <div className="space-y-2">
          {!feedback && <p className={muted}>A previous confirmation may still be pending.</p>}
          <button type="button" className={primary} onClick={() => void send(pending)}>Retry original confirmation</button>
        </div>
      )}
      {submitting && <p role="status" className={muted}>Submitting confirmation...</p>}
      {loading && <p role="status" className={muted}>Loading bank review...</p>}
      {loadError && <ErrorState message={loadError} retry={() => setRevision((value) => value + 1)} />}
      {!loadError && data && (
        <>
          <dl className="grid grid-cols-2 gap-3 rounded-lg bg-[#F5F7FB] p-3 sm:grid-cols-3">
            <Money label="Original bank credit" amount={data.bank.amount_minor} />
            <Money label="Bank coverage" amount={data.bank.matched_minor} />
            <Money label="Unmatched bank cash" amount={data.bank.remaining_minor} />
          </dl>
          {data.matches.length > 0 && (
            <MatchHistory records={data.matches} ws={ws} bank={data.bank} writable={writable}
              refreshed={(message) => {
                if (message) setFeedback({ text: message, error: !message.startsWith("Bank match reversed") });
                setLoading(true);
                setRevision((value) => value + 1);
                refreshQueue();
              }} />
          )}
          {writable && <ReviewCaseFlag ws={ws} bankId={bankId} ambiguous={data.suggestions.review_needed} />}
          {!writable && <p className={muted}>Read-only access. An owner or accountant can confirm matches.</p>}
          {eligible && (
            <>
              {writable && (
                <fieldset disabled={submitting || !!pending || loading} className="flex flex-wrap gap-3">
                  <legend className="mb-2 text-sm font-bold">Confirmation method</legend>
                  {(["invoice", "receipt"] as const).map((option) => (
                    <label key={option} className="inline-flex min-h-10 items-center gap-2 text-sm">
                      <input type="radio" name="confirmation-method" checked={mode === option}
                        onChange={() => { setMode(option); clearSelection(); }} />
                      {option === "invoice" ? "Allocate to invoice" : "Link existing receipt"}
                    </label>
                  ))}
                </fieldset>
              )}
              {mode === "invoice" ? (
                <section aria-labelledby="candidate-heading" className="space-y-3">
                  <h3 id="candidate-heading" className="font-bold">Invoice candidates</h3>
                  {data.suggestions.review_needed && <StatusBadge variant="warning" label="Review needed" />}
                  {data.suggestions.review_needed && <p className={muted}>Multiple invoices are plausible. Compare the evidence and select the intended invoice.</p>}
                  {data.suggestions.candidates.length === 0 && <p className={muted}>No open invoice candidates.</p>}
                  <div className="grid gap-3 xl:grid-cols-2">
                    {data.suggestions.candidates.map((row) => (
                      <article key={row.invoice_id} className={`min-w-0 space-y-2 rounded-lg border p-3 ${invoiceId === row.invoice_id ? "border-[#006B61] bg-[#E6F4F2]" : "border-[#DDE4EC]"}`}>
                        <h4 className="break-words font-mono text-sm font-bold">{row.invoice_number ?? "Issued invoice"}</h4>
                        <p className={muted + " break-words"}>{row.customer_name}</p>
                        <ul className={muted + " list-disc space-y-1 break-words pl-5"}>
                          {row.evidence.map((evidence) => <li key={evidence}>{evidence}</li>)}
                        </ul>
                        <dl><Money label="Invoice outstanding" amount={row.outstanding_minor} /></dl>
                        {writable && (
                          <button type="button" className={secondary} aria-pressed={invoiceId === row.invoice_id}
                            aria-label={`Select ${row.invoice_number ?? row.invoice_id}`}
                            disabled={loading || submitting || !!pending}
                            onClick={() => {
                              setInvoiceId(row.invoice_id);
                              setAmount((Math.min(data.bank.remaining_minor, row.outstanding_minor) / 100).toFixed(2));
                            }}>Select</button>
                        )}
                      </article>
                    ))}
                  </div>
                </section>
              ) : (
                <div className="space-y-2">
                  <label htmlFor="existing-receipt" className="text-sm font-bold">Existing receipt</label>
                  {receiptError && <ErrorState message={receiptError} retry={() => setRevision((value) => value + 1)} />}
                  {!receiptRows && !receiptError && <p role="status" className={muted}>Loading receipts...</p>}
                  {receipts?.length === 0 && <p className={muted}>No receipts have eligible bank coverage.</p>}
                  <select id="existing-receipt" className={inputStyle} value={receiptId}
                    disabled={!receipts?.length || submitting || !!pending || loading}
                    onChange={(event) => {
                      const selected = receipts?.find((row) => row.id === event.target.value);
                      setReceiptId(event.target.value);
                      setAmount(selected ? (Math.min(data.bank.remaining_minor, selected.bank_coverage_remaining_minor) / 100).toFixed(2) : "");
                    }}>
                    <option value="">Select a receipt</option>
                    {receipts?.map((row) => (
                      <option key={row.id} value={row.id}>
                        {row.reference || row.id.slice(0, 8)} &middot; {formatDate(row.receipt_date)} &middot; {formatInr(row.bank_coverage_remaining_minor)} bank coverage available
                      </option>
                    ))}
                  </select>
                  {receipt && (
                    <dl className="grid gap-2 sm:grid-cols-2">
                      <Money label="Unapplied receipt amount" amount={receipt.payment_available_minor} />
                      <Money label="Remaining receipt bank coverage" amount={receipt.bank_coverage_remaining_minor} />
                    </dl>
                  )}
                </div>
              )}
              {writable && (
                <form className="space-y-3 border-t border-[#DDE4EC] pt-4" onSubmit={(event) => { event.preventDefault(); confirm(); }}>
                  <h3 className="font-bold">Confirmation impact</h3>
                  {(candidate || receipt) && (
                    <div className="max-w-56 space-y-1">
                      <label htmlFor="match-amount" className="text-sm font-semibold">{mode === "invoice" ? "Invoice allocation (INR)" : "Bank coverage (INR)"}</label>
                      <input id="match-amount" inputMode="decimal" className={inputStyle} value={amount}
                        disabled={submitting || !!pending || loading}
                        aria-describedby="amount-limit" onChange={(event) => setAmount(event.target.value)} />
                      <p id="amount-limit" className={muted}>Enter an amount up to {formatInr(limit)}.</p>
                    </div>
                  )}
                  <dl className="grid grid-cols-2 gap-3 rounded-lg bg-[#F5F7FB] p-3 sm:grid-cols-3">
                    <Money label="Bank coverage to add" amount={valid ? (mode === "invoice" ? data.bank.remaining_minor : minor) : 0} />
                    <Money label="Newly applied to invoice" amount={valid && mode === "invoice" ? minor : 0} />
                    {valid && candidate && <Money label="Invoice outstanding after match" amount={candidate.outstanding_minor - minor} />}
                    {valid && candidate && <Money label="Unapplied receipt amount after match" amount={data.bank.remaining_minor - minor} />}
                    {valid && <Money label="Unmatched bank cash after match" amount={mode === "invoice" ? 0 : data.bank.remaining_minor - minor} />}
                  </dl>
                  <button type="submit" className={primary} disabled={!valid || submitting}>Confirm Match</button>
                </form>
              )}
            </>
          )}
        </>
      )}
    </section>
  );
}

function MatchHistory({ records, ws, bank, writable, refreshed }: {
  records: MatchRecord[];
  ws: string;
  bank: BankDetail;
  writable: boolean;
  refreshed: (message?: string) => void;
}) {
  return (
    <section aria-labelledby="match-heading" className="space-y-3">
      <h3 id="match-heading" className="font-bold">Confirmed matches</h3>
      {records.map(({ match, receipt, invoices }) => (
        <article key={match.match_id} className="space-y-3 rounded-lg border border-[#DDE4EC] p-3">
          <div className="flex flex-wrap items-start justify-between gap-2">
            <div className="min-w-0">
              <h4 className="font-semibold">{match.receipt_provenance === "created" ? "Bank-created receipt" :
                match.receipt_provenance === "linked" ? "Linked existing receipt" : "Bank match"}</h4>
              <p className={muted + " break-words"}>{receipt?.reference || match.target_id.slice(0, 8)} &middot; {formatDate(match.confirmed_at)}</p>
            </div>
            <StatusBadge variant="success" label={match.status === "active" ? "Active" : "Reversed"} />
          </div>
          {match.status === "reversed" && (
            <p className={muted + " whitespace-pre-wrap break-words"}>
              Reversed {formatDate(match.reversed_at)} &middot; {match.reversal_reason}
            </p>
          )}
          <dl className="grid grid-cols-2 gap-3">
            <Money label={match.status === "active" ? "Match bank coverage" : "Reversed bank coverage"} amount={match.matched_amount_minor} />
            {receipt && <Money label="Unapplied receipt amount" amount={receipt.payment_available_minor} />}
            <Money label={match.status === "active" ? "Newly applied to invoice" : "Reversed invoice allocations"} amount={match.allocations.reduce((total, row) => total + row.amount_minor, 0)} />
          </dl>
          {invoices.map((invoice) => (
            <div key={invoice.id} className="flex flex-wrap items-start justify-between gap-2 border-t border-[#DDE4EC] pt-2">
              <Link className="min-w-0 break-words font-semibold text-[#006B61] underline" href={`/invoices/${invoice.id}`}>
                {invoice.invoice_number ?? "View invoice"}
              </Link>
              <dl><Money label="Invoice outstanding" amount={invoice.outstanding_minor} /></dl>
            </div>
          ))}
          {writable && match.status === "active" && receipt && (
            <ReverseBankMatch ws={ws} bank={bank} match={match} receipt={receipt}
              invoices={invoices} refreshed={refreshed} />
          )}
        </article>
      ))}
    </section>
  );
}

export default function ReconciliationPage() {
  return (
    <AppShell title="Reconciliation Workbench" subtitle="Review bank credits and confirm matches"
      actions={<>
        <Link href="/reconciliation/import" className={secondary}>Import statement</Link>
        <Link href="/reconciliation/exceptions" className={secondary}>Review queue</Link>
      </>}>
      {(ctx) => <Workbench key={ctx.workspace.id} ctx={ctx} />}
    </AppShell>
  );
}
