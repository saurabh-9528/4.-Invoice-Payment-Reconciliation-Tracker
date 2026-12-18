"use client";

import React, { useEffect, useState } from "react";
import { useParams } from "next/navigation";
import { api, ApiError, PortalInvoiceOut, PortalPaymentOut } from "@/lib/api";
import { formatDate, formatInr } from "@/lib/format";
import { StatusBadge } from "@/components/StatusBadge";

type PortalState =
  | { status: "loading" }
  | { status: "error"; code: "unavailable" | "network" | "download"; message: string }
  | { status: "success"; invoice: PortalInvoiceOut };

type PaymentFeedbackTone = "info" | "success" | "warning" | "error";
type PaymentFeedback = { tone: PaymentFeedbackTone; message: string };

const PAYMENT_FEEDBACK_STYLES: Record<PaymentFeedbackTone, string> = {
  info: "border-[#BFDBFE] bg-[#EFF6FF] text-[#1E40AF]",
  success: "border-[#BBF7D0] bg-[#F0FDF4] text-[#166534]",
  warning: "border-[#FDE68A] bg-[#FFFBEB] text-[#854D0E]",
  error: "border-[#FECACA] bg-[#FEF2F2] text-[#A3182D]",
};

function PortalInvoiceView({ token }: { token: string }) {
  const [state, setState] = useState<PortalState>({ status: "loading" });
  const [downloadingPdf, setDownloadingPdf] = useState(false);
  const [downloadingReceipt, setDownloadingReceipt] = useState(false);
  const [downloadError, setDownloadError] = useState<string | null>(null);
  const [paying, setPaying] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  const [pendingPayment, setPendingPayment] = useState<PortalPaymentOut | null>(
    null
  );
  const [paymentFeedback, setPaymentFeedback] =
    useState<PaymentFeedback | null>(null);

  useEffect(() => {
    let cancelled = false;

    async function load() {
      try {
        const data = await api.getPortalInvoice(token);
        if (!cancelled) {
          setState({ status: "success", invoice: data });
        }
      } catch (err) {
        if (cancelled) return;
        if (err instanceof ApiError && err.status === 404) {
          setState({
            status: "error",
            code: "unavailable",
            message: "Link not found or unavailable.",
          });
        } else if (err instanceof ApiError) {
          setState({
            status: "error",
            code: "network",
            message: err.message,
          });
        } else {
          setState({
            status: "error",
            code: "network",
            message: "Failed to load invoice. Please try again.",
          });
        }
      }
    }

    load();
    return () => {
      cancelled = true;
    };
  }, [token]);

  async function handlePdfDownload() {
    setDownloadingPdf(true);
    setDownloadError(null);
    try {
      const res = await api.getPortalInvoicePdf(token);
      if (!res.ok) {
        if (res.status === 404) {
          throw new Error("Invoice PDF not available.");
        }
        throw new Error("Failed to download PDF.");
      }
      const blob = await res.blob();
      const url = window.URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `${token}-invoice.pdf`;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      window.URL.revokeObjectURL(url);
    } catch (err) {
      setDownloadError(
        err instanceof Error ? err.message : "Failed to download PDF."
      );
    } finally {
      setDownloadingPdf(false);
    }
  }

  async function handleReceiptDownload() {
    setDownloadingReceipt(true);
    setDownloadError(null);
    try {
      const res = await api.getPortalInvoiceReceipt(token);
      if (!res.ok) {
        if (res.status === 404) {
          throw new Error("Payment receipt not available for this invoice.");
        }
        throw new Error("Failed to download receipt.");
      }
      const blob = await res.blob();
      const url = window.URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `${token}-receipt.pdf`;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      window.URL.revokeObjectURL(url);
    } catch (err) {
      setDownloadError(
        err instanceof Error ? err.message : "Failed to download receipt."
      );
    } finally {
      setDownloadingReceipt(false);
    }
  }

  async function handleRefreshStatus() {
    if (refreshing || paying) return;
    setRefreshing(true);
    const hadPending = pendingPayment;
    try {
      const fresh = await api.getPortalInvoice(token);
      setState({ status: "success", invoice: fresh });
      if (fresh.payment_status === "paid" || fresh.outstanding_minor <= 0) {
        setPendingPayment(null);
        setPaymentFeedback({
          tone: "success",
          message:
            "Payment confirmed by the server. This invoice is now marked Paid.",
        });
      } else if (
        hadPending &&
        hadPending.amount_minor !== fresh.outstanding_minor
      ) {
        setPendingPayment(null);
        setPaymentFeedback({
          tone: "warning",
          message: `The outstanding balance changed to ${formatInr(
            fresh.outstanding_minor
          )}. The previous pending payment is stale; start payment again for the current amount.`,
        });
      } else if (hadPending) {
        setPendingPayment(null);
        setPaymentFeedback({
          tone: "warning",
          message: `Payment has not been confirmed. The invoice remains unpaid with an outstanding balance of ${formatInr(
            fresh.outstanding_minor
          )}.`,
        });
      } else {
        setPaymentFeedback({
          tone: "info",
          message: `Invoice status refreshed. Outstanding balance: ${formatInr(
            fresh.outstanding_minor
          )}.`,
        });
      }
    } catch (err) {
      if (err instanceof ApiError && err.status === 404) {
        setPendingPayment(null);
        setState({
          status: "error",
          code: "unavailable",
          message: "Link not found or unavailable.",
        });
      } else {
        setPaymentFeedback({
          tone: "error",
          message:
            err instanceof ApiError
              ? `Could not refresh invoice status: ${err.message}`
              : "Could not refresh invoice status. Please try again.",
        });
      }
    } finally {
      setRefreshing(false);
    }
  }

  async function handleSandboxPay() {
    if (paying || refreshing) return;
    setPaying(true);
    setPaymentFeedback(null);
    const previousPending = pendingPayment;
    try {
      const payment = await api.payPortalInvoice(token);
      setPendingPayment(payment);

      if (payment.replayed) {
        setPaymentFeedback({
          tone: "info",
          message: `Existing pending sandbox payment reused for ${formatInr(
            payment.amount_minor
          )}. No duplicate payment was created.`,
        });
      } else if (previousPending) {
        setPaymentFeedback({
          tone: "warning",
          message: `The previous pending payment was replaced. A new pending sandbox payment for ${formatInr(
            payment.amount_minor
          )} was created.`,
        });
      } else {
        setPaymentFeedback({
          tone: "info",
          message: `Sandbox payment initiated for ${formatInr(
            payment.amount_minor
          )}. It remains pending until the simulated outcome is processed.`,
        });
      }

      // Re-read the invoice from the API so the displayed balance/status never
      // relies on optimistic client-side assumptions.
      try {
        const fresh = await api.getPortalInvoice(token);
        setState({ status: "success", invoice: fresh });
        if (fresh.payment_status === "paid" || fresh.outstanding_minor <= 0) {
          setPendingPayment(null);
          setPaymentFeedback({
            tone: "success",
            message:
              "Payment confirmed by the server. This invoice is now marked Paid.",
          });
        } else if (fresh.outstanding_minor !== payment.amount_minor) {
          setPendingPayment(null);
          setPaymentFeedback({
            tone: "warning",
            message: `The outstanding balance changed to ${formatInr(
              fresh.outstanding_minor
            )}. Start payment again for the current amount.`,
          });
        }
      } catch (refreshErr) {
        if (refreshErr instanceof ApiError && refreshErr.status === 404) {
          setPendingPayment(null);
          setState({
            status: "error",
            code: "unavailable",
            message: "Link not found or unavailable.",
          });
        }
      }
    } catch (err) {
      if (err instanceof ApiError && err.status === 404) {
        setPendingPayment(null);
        setState({
          status: "error",
          code: "unavailable",
          message: "Link not found or unavailable.",
        });
        return;
      }
      if (err instanceof ApiError) {
        if (err.code === "SANDBOX_DISABLED") {
          setPaymentFeedback({
            tone: "error",
            message:
              "Sandbox payments are currently unavailable for this invoice. Please contact the sender.",
          });
          return;
        }
        if (err.code === "INVOICE_INELIGIBLE" || err.status === 409) {
          setPendingPayment(null);
          try {
            const fresh = await api.getPortalInvoice(token);
            setState({ status: "success", invoice: fresh });
            if (fresh.payment_status === "paid" || fresh.outstanding_minor <= 0) {
              setPaymentFeedback({
                tone: "success",
                message:
                  "Payment confirmed by the server. This invoice is now marked Paid.",
              });
              return;
            }
          } catch (refreshErr) {
            if (refreshErr instanceof ApiError && refreshErr.status === 404) {
              setState({
                status: "error",
                code: "unavailable",
                message: "Link not found or unavailable.",
              });
              return;
            }
          }
          setPaymentFeedback({
            tone: "warning",
            message:
              "This invoice is not currently eligible for a sandbox payment. The invoice status has been refreshed.",
          });
          return;
        }
        setPaymentFeedback({
          tone: "error",
          message: `Could not start the sandbox payment: ${err.message}`,
        });
      } else {
        setPaymentFeedback({
          tone: "error",
          message: "Could not reach the payment service. Please try again.",
        });
      }
    } finally {
      setPaying(false);
    }
  }

  if (state.status === "loading") {
    return (
      <div
        className="mx-auto max-w-3xl rounded-xl border border-[#DDE4EC] bg-white p-6 shadow-sm sm:p-8"
        role="status"
        aria-busy="true"
        aria-label="Loading invoice"
      >
        <div className="animate-pulse space-y-6">
          <div className="h-8 w-1/3 rounded bg-[#E2E8F0]" />
          <div className="grid grid-cols-1 gap-4 sm:grid-cols-3">
            <div className="h-24 rounded-lg bg-[#E2E8F0]" />
            <div className="h-24 rounded-lg bg-[#E2E8F0]" />
            <div className="h-24 rounded-lg bg-[#E2E8F0]" />
          </div>
          <div className="h-48 rounded-lg bg-[#E2E8F0]" />
        </div>
      </div>
    );
  }

  if (state.status === "error") {
    return (
      <div
        className="mx-auto max-w-lg rounded-xl border border-[#DDE4EC] bg-white p-8 text-center shadow-sm"
        role="alert"
      >
        <svg
          width="48"
          height="48"
          viewBox="0 0 24 24"
          fill="none"
          stroke="currentColor"
          strokeWidth="1.5"
          aria-hidden="true"
          className="mx-auto mb-3 text-[#53647A]"
        >
          <circle cx="12" cy="12" r="10" />
          <line x1="12" y1="8" x2="12" y2="12" />
          <line x1="12" y1="16" x2="12.01" y2="16" />
        </svg>
        <h1 className="text-lg font-semibold text-[#142337]">
          Link Not Available
        </h1>
        <p className="mx-auto mt-2 max-w-xs text-sm text-[#53647A]">
          {state.message}
        </p>
        <p className="mt-2 text-xs text-[#53647A]">
          This link may be invalid, expired, revoked, or the invoice may have
          been voided. Please contact the sender for a new link.
        </p>
      </div>
    );
  }

  const inv = state.invoice;

  const isPaid = inv.payment_status === "paid";
  const isEligibleForPay =
    inv.lifecycle_status === "issued" && !isPaid && inv.outstanding_minor > 0;
  const paymentStatusVariant = isPaid ? "success" : "warning";
  const paymentStatusLabel =
    inv.payment_status === "paid"
      ? "Paid"
      : inv.payment_status === "partial"
      ? "Partially Paid"
      : "Unpaid";

  return (
    <article className="mx-auto max-w-3xl space-y-6 rounded-xl border border-[#DDE4EC] bg-white p-6 shadow-sm sm:p-8">
      {/* Header with invoice number and status badges */}
      <header className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <h1 className="text-2xl font-bold text-[#142337]">
            Invoice {inv.invoice_number || "—"}
          </h1>
          {inv.financial_year && (
            <p className="mt-1 font-mono text-sm text-[#53647A] tabular">
              FY {inv.financial_year}
            </p>
          )}
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <StatusBadge variant="teal" label="Issued" />
          <StatusBadge
            variant={paymentStatusVariant}
            label={paymentStatusLabel}
          />
        </div>
      </header>

      {/* KPI Grid: Total, Credit Notes, Outstanding */}
      <div
        className="grid grid-cols-1 gap-4 sm:grid-cols-3"
        role="list"
        aria-label="Invoice summary"
      >
        <div className="rounded-lg border border-[#DDE4EC] bg-[#F8FAFC] p-4" role="listitem">
          <div className="text-xs font-semibold uppercase tracking-wide text-[#53647A]">
            Invoice Total
          </div>
          <div className="tabular mt-1 text-2xl font-bold text-[#142337]">
            {formatInr(inv.total_minor)}
          </div>
        </div>
        <div className="rounded-lg border border-[#DDE4EC] bg-[#F8FAFC] p-4" role="listitem">
          <div className="text-xs font-semibold uppercase tracking-wide text-[#53647A]">
            Credit Notes Applied
          </div>
          <div className="tabular mt-1 text-2xl font-bold text-[#142337]">
            {formatInr(inv.credit_notes_applied_minor)}
          </div>
        </div>
        <div className="rounded-lg border border-[#DDE4EC] bg-[#F8FAFC] p-4" role="listitem">
          <div className="text-xs font-semibold uppercase tracking-wide text-[#53647A]">
            Outstanding Balance
          </div>
          <div className="tabular mt-1 text-2xl font-bold text-[#A3182D]">
            {formatInr(inv.outstanding_minor)}
          </div>
        </div>
      </div>

      {/* Sandbox checkout (simulated payment via T4.1 portal pay API) */}
      <section
        aria-labelledby="sandbox-checkout-heading"
        className="space-y-4 rounded-lg border border-[#DDE4EC] bg-[#F8FAFC] p-4 sm:p-5"
      >
        <div className="flex flex-wrap items-start justify-between gap-2">
          <div>
            <h2
              id="sandbox-checkout-heading"
              className="text-base font-semibold text-[#142337]"
            >
              Sandbox Checkout
            </h2>
            <p className="mt-1 text-xs text-[#53647A]">
              Simulated payment only — no real money will be charged. Success
              or failure is processed from the workspace.
            </p>
          </div>
          <StatusBadge variant="teal" label="Sandbox" />
        </div>

        {isPaid ? (
          <div
            role="status"
            className="rounded-lg border border-[#BBF7D0] bg-[#F0FDF4] p-3 text-sm text-[#166534]"
          >
            Payment confirmed by the server. This invoice is paid in full.
          </div>
        ) : isEligibleForPay ? (
          <div className="space-y-3">
            <div className="flex flex-col gap-3 sm:flex-row sm:items-end sm:justify-between">
              <div>
                <div className="text-xs font-semibold uppercase tracking-wide text-[#53647A]">
                  Current amount due
                </div>
                <div className="tabular mt-0.5 text-xl font-bold text-[#142337]">
                  {formatInr(inv.outstanding_minor)}
                </div>
              </div>
              <button
                type="button"
                onClick={handleSandboxPay}
                disabled={paying || refreshing}
                aria-busy={paying}
                className="inline-flex w-full items-center justify-center rounded-lg bg-[#006B61] px-4 py-2.5 text-sm font-semibold text-white transition-colors hover:bg-[#00544C] disabled:opacity-60 sm:w-auto"
              >
                {paying
                  ? "Starting sandbox payment…"
                  : `Pay ${formatInr(inv.outstanding_minor)} in Sandbox`}
              </button>
            </div>
            <p className="text-xs text-[#53647A]">
              Paying here starts or reuses a pending sandbox payment for the
              full outstanding balance. The invoice is marked Paid only after
              the server confirms the outcome.
            </p>

            {pendingPayment && (
              <div
                role="status"
                aria-live="polite"
                className="rounded-lg border border-[#FDE68A] bg-[#FFFBEB] p-3"
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex flex-wrap items-center gap-2">
                    <StatusBadge variant="warning" label="Pending" />
                    <span className="text-sm font-semibold text-[#142337]">
                      Sandbox payment pending
                    </span>
                  </div>
                  <span className="tabular text-sm font-bold text-[#142337]">
                    {formatInr(pendingPayment.amount_minor)}
                  </span>
                </div>
                <p className="mt-2 text-xs text-[#53647A]">
                  Payment reference{" "}
                  <span className="font-mono break-all text-[#142337]">
                    {pendingPayment.payment_id}
                  </span>
                </p>
                <p className="mt-1 text-xs text-[#53647A]">
                  The invoice remains unpaid until the simulated outcome is
                  processed. Use “Refresh invoice status” after the outcome is
                  available.
                </p>
              </div>
            )}

            <div className="flex flex-wrap items-center gap-3">
              <button
                type="button"
                onClick={handleRefreshStatus}
                disabled={refreshing || paying}
                aria-busy={refreshing}
                className="inline-flex items-center justify-center rounded-lg border border-[#DDE4EC] bg-white px-3.5 py-2 text-sm font-semibold text-[#142337] transition-colors hover:bg-[#F1F5F9] disabled:opacity-60"
              >
                {refreshing ? "Refreshing…" : "Refresh invoice status"}
              </button>
              {pendingPayment && (
                <span className="text-xs text-[#53647A]">
                  Clicking Pay again reuses this pending sandbox payment.
                </span>
              )}
            </div>
          </div>
        ) : (
          <div className="space-y-3">
            <p className="text-sm text-[#53647A]">
              This invoice is not currently eligible for a sandbox payment.
              Outstanding balance:{" "}
              <span className="font-semibold text-[#142337]">
                {formatInr(inv.outstanding_minor)}
              </span>
              .
            </p>
            <button
              type="button"
              onClick={handleRefreshStatus}
              disabled={refreshing}
              aria-busy={refreshing}
              className="inline-flex items-center justify-center rounded-lg border border-[#DDE4EC] bg-white px-3.5 py-2 text-sm font-semibold text-[#142337] transition-colors hover:bg-[#F1F5F9] disabled:opacity-60"
            >
              {refreshing ? "Refreshing…" : "Refresh invoice status"}
            </button>
          </div>
        )}

        {paymentFeedback && (
          <div
            role={paymentFeedback.tone === "error" ? "alert" : "status"}
            aria-live="polite"
            className={`rounded-lg border p-3 text-sm ${PAYMENT_FEEDBACK_STYLES[paymentFeedback.tone]}`}
          >
            {paymentFeedback.message}
          </div>
        )}
      </section>

      {/* Dates and metadata */}
      <div className="grid grid-cols-1 gap-3 rounded-lg border border-[#DDE4EC] p-4 text-sm sm:grid-cols-2">
        <div>
          <div className="text-xs font-semibold uppercase tracking-wide text-[#53647A]">
            Issue Date
          </div>
          <div className="tabular mt-1 font-medium text-[#142337]">
            {formatDate(inv.issue_date)}
          </div>
        </div>
        <div>
          <div className="text-xs font-semibold uppercase tracking-wide text-[#53647A]">
            Due Date
          </div>
          <div className="tabular mt-1 font-medium text-[#142337]">
            {formatDate(inv.due_date)}
          </div>
        </div>
        <div>
          <div className="text-xs font-semibold uppercase tracking-wide text-[#53647A]">
            Currency
          </div>
          <div className="tabular mt-1 font-medium text-[#142337]">
            {inv.currency_code}
          </div>
        </div>
        <div>
          <div className="text-xs font-semibold uppercase tracking-wide text-[#53647A]">
            Status
          </div>
          <div className="tabular mt-1 font-medium capitalize text-[#142337]">
            {inv.lifecycle_status}
          </div>
        </div>
      </div>

      {/* Action buttons */}
      <div className="flex flex-col gap-3 border-t border-[#DDE4EC] pt-4 sm:flex-row">
        <button
          type="button"
          onClick={handlePdfDownload}
          disabled={downloadingPdf}
          className="inline-flex flex-1 items-center justify-center gap-2 rounded-lg bg-[#006B61] px-4 py-2.5 text-sm font-semibold text-white transition-colors hover:bg-[#00544C] disabled:opacity-60"
          aria-busy={downloadingPdf}
        >
          {downloadingPdf ? (
            <>
              <svg
                className="h-4 w-4 animate-spin"
                viewBox="0 0 24 24"
                aria-hidden="true"
              >
                <circle
                  cx="12"
                  cy="12"
                  r="10"
                  stroke="currentColor"
                  strokeWidth="3"
                  fill="none"
                  strokeDasharray="31.4 31.4"
                  strokeDashoffset="31.4"
                  strokeLinecap="round"
                />
              </svg>
              Downloading…
            </>
          ) : (
            "Download Invoice PDF"
          )}
        </button>
        {isPaid && (
          <button
            type="button"
            onClick={handleReceiptDownload}
            disabled={downloadingReceipt}
            className="inline-flex flex-1 items-center justify-center gap-2 rounded-lg border border-[#DDE4EC] bg-white px-4 py-2.5 text-sm font-semibold text-[#142337] transition-colors hover:bg-[#F1F5F9] disabled:opacity-60"
            aria-busy={downloadingReceipt}
          >
            {downloadingReceipt ? (
              <>
                <svg
                  className="h-4 w-4 animate-spin"
                  viewBox="0 0 24 24"
                  aria-hidden="true"
                >
                  <circle
                    cx="12"
                    cy="12"
                    r="10"
                    stroke="currentColor"
                    strokeWidth="3"
                    fill="none"
                    strokeDasharray="31.4 31.4"
                    strokeDashoffset="31.4"
                    strokeLinecap="round"
                  />
                </svg>
                Downloading…
              </>
            ) : (
              "Download Payment Receipt"
            )}
          </button>
        )}
      </div>

      {/* Download error banner */}
      {downloadError && (
        <div
          role="alert"
          className="rounded-lg border border-[#FECACA] bg-[#FEF2F2] p-3 text-sm text-[#A3182D]"
        >
          {downloadError}
        </div>
      )}

      {/* Footer note */}
      <footer className="border-t border-[#DDE4EC] pt-4 text-xs text-[#53647A]">
        <p>
          This is a secure client portal link. Do not share this URL. If you
          have questions about this invoice, please contact the sender directly.
        </p>
      </footer>
    </article>
  );
}

export default function PortalPage() {
  const params = useParams<{ token: string }>();
  const token = params.token;

  return (
    <main className="min-h-screen bg-[#F5F7FB] px-4 py-8 sm:px-6 lg:px-8">
      {!token ? (
        <div
          className="mx-auto max-w-lg rounded-xl border border-[#DDE4EC] bg-white p-8 text-center shadow-sm"
          role="alert"
        >
          <svg
            width="48"
            height="48"
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            strokeWidth="1.5"
            aria-hidden="true"
            className="mx-auto mb-3 text-[#53647A]"
          >
            <circle cx="12" cy="12" r="10" />
            <line x1="12" y1="8" x2="12" y2="12" />
            <line x1="12" y1="16" x2="12.01" y2="16" />
          </svg>
          <h1 className="text-lg font-semibold text-[#142337]">
            Invalid Link
          </h1>
          <p className="mt-2 text-sm text-[#53647A]">
            The portal link is missing or malformed.
          </p>
        </div>
      ) : (
        <PortalInvoiceView token={token} />
      )}
    </main>
  );
}