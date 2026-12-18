"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { AppContextValue, AppShell } from "@/components/AppShell";
import { StatusBadge } from "@/components/StatusBadge";
import { api, CustomerOut, ReconciliationReceipt } from "@/lib/api";
import { formatDate, formatInr } from "@/lib/format";

const card = "min-w-0 rounded-xl border border-[#DDE4EC] bg-white p-4 sm:p-5";

function receiptType(receipt: ReconciliationReceipt) {
  if (receipt.source_type === "opening_balance") {
    return <StatusBadge variant="warning" label="Opening credit" />;
  }
  if (receipt.source_type === "bank_direct") {
    return <StatusBadge variant="teal" label="Bank receipt" />;
  }
  if (receipt.source_type === "gateway") {
    return <StatusBadge variant="teal" label="Gateway receipt" />;
  }
  return <StatusBadge variant="neutral" label="Manual receipt" />;
}

function ReceiptsContent({ ctx }: { ctx: AppContextValue }) {
  const [receipts, setReceipts] = useState<ReconciliationReceipt[] | null>(null);
  const [customers, setCustomers] = useState<CustomerOut[]>([]);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setError("");
    Promise.all([
      api.listReconciliationReceipts(ctx.workspace.id, controller.signal),
      api.listCustomers(ctx.workspace.id),
    ]).then(
      ([receiptRows, customerRows]) => {
        if (!controller.signal.aborted) {
          setReceipts(receiptRows);
          setCustomers(customerRows);
        }
      },
      (failure) => {
        if (!controller.signal.aborted) {
          setError(failure instanceof Error ? failure.message : "Failed to load receipts.");
        }
      },
    ).finally(() => {
      if (!controller.signal.aborted) setLoading(false);
    });
    return () => controller.abort();
  }, [ctx.workspace.id]);

  const customerName = (customerId: string) =>
    customers.find((customer) => customer.id === customerId)?.name ??
    customerId.slice(0, 8);

  return (
    <div className="space-y-4">
      {error && (
        <div role="alert" className="rounded-xl border border-[#FECACA] bg-[#FEF2F2] p-4 text-sm text-[#A3182D]">
          {error}
        </div>
      )}
      {loading ? (
        <div className="h-40 animate-pulse rounded-xl border border-[#DDE4EC] bg-white" />
      ) : !receipts || receipts.length === 0 ? (
        <div className={card + " text-center text-sm text-[#53647A]"}>
          No receipts are recorded in this workspace.
        </div>
      ) : (
        <>
          <div className="hidden overflow-x-auto md:block">
            <div className="rounded-xl border border-[#DDE4EC] bg-white">
              <table className="w-full border-collapse text-sm">
                <thead>
                  <tr className="border-b border-[#DDE4EC] bg-[#F8FAFC] text-left text-xs font-semibold uppercase tracking-wider text-[#53647A]">
                    <th scope="col" className="px-4 py-3">Receipt</th>
                    <th scope="col" className="px-4 py-3">Date</th>
                    <th scope="col" className="px-4 py-3">Customer</th>
                    <th scope="col" className="px-4 py-3">Type</th>
                    <th scope="col" className="px-4 py-3 text-right">Amount</th>
                    <th scope="col" className="px-4 py-3 text-right">Available</th>
                    <th scope="col" className="px-4 py-3 text-right">Bank cash</th>
                    <th scope="col" className="px-4 py-3">Action</th>
                  </tr>
                </thead>
                <tbody>
                  {receipts.map((receipt) => (
                    <tr key={receipt.id} className="border-b border-[#DDE4EC]">
                      <th scope="row" className="px-4 py-3 font-mono text-xs font-semibold">
                        {receipt.reference || receipt.id.slice(0, 8)}
                      </th>
                      <td className="px-4 py-3 text-[#53647A]">{formatDate(receipt.receipt_date)}</td>
                      <td className="px-4 py-3">{customerName(receipt.customer_id)}</td>
                      <td className="px-4 py-3">{receiptType(receipt)}</td>
                      <td className="tabular px-4 py-3 text-right">{formatInr(receipt.amount_minor)}</td>
                      <td className="tabular px-4 py-3 text-right">{formatInr(receipt.payment_available_minor)}</td>
                      <td className="tabular px-4 py-3 text-right">{formatInr(receipt.bank_coverage_remaining_minor)}</td>
                      <td className="px-4 py-3">
                        <Link
                          href={`/receipts/${receipt.id}`}
                          className="rounded-md border border-[#DDE4EC] px-2.5 py-1 text-xs font-semibold text-[#142337] hover:bg-[#F1F5F9]"
                        >
                          View
                        </Link>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>

          <ul className="space-y-3 md:hidden">
            {receipts.map((receipt) => (
              <li key={receipt.id} className="rounded-xl border border-[#DDE4EC] bg-white p-3">
                <div className="flex flex-wrap items-start justify-between gap-2">
                  <div className="min-w-0">
                    <p className="break-words font-mono text-xs font-semibold">
                      {receipt.reference || receipt.id.slice(0, 8)}
                    </p>
                    <p className="mt-1 text-xs text-[#53647A]">
                      {formatDate(receipt.receipt_date)} · {customerName(receipt.customer_id)}
                    </p>
                  </div>
                  {receiptType(receipt)}
                </div>
                <dl className="mt-3 grid grid-cols-2 gap-3 text-sm">
                  <div>
                    <dt className="text-xs text-[#53647A]">Amount</dt>
                    <dd className="tabular font-semibold">{formatInr(receipt.amount_minor)}</dd>
                  </div>
                  <div>
                    <dt className="text-xs text-[#53647A]">Available</dt>
                    <dd className="tabular font-semibold">{formatInr(receipt.payment_available_minor)}</dd>
                  </div>
                  <div>
                    <dt className="text-xs text-[#53647A]">Bank cash</dt>
                    <dd className="tabular font-semibold">{formatInr(receipt.bank_coverage_remaining_minor)}</dd>
                  </div>
                </dl>
                <Link
                  href={`/receipts/${receipt.id}`}
                  className="mt-3 inline-flex min-h-10 items-center rounded-lg border border-[#DDE4EC] px-3 text-sm font-semibold"
                >
                  View receipt
                </Link>
              </li>
            ))}
          </ul>
        </>
      )}
    </div>
  );
}

export default function ReceiptsPage() {
  return (
    <AppShell title="Receipts" subtitle="Available funds and opening-credit records">
      {(ctx) => <ReceiptsContent ctx={ctx} />}
    </AppShell>
  );
}
