"use client";

import Link from "next/link";
import { useParams } from "next/navigation";
import { useEffect, useState } from "react";
import { AppContextValue, AppShell } from "@/components/AppShell";
import { StatusBadge } from "@/components/StatusBadge";
import { api, CustomerOut, ReconciliationReceipt } from "@/lib/api";
import { formatDate, formatInr } from "@/lib/format";

const card = "min-w-0 rounded-xl border border-[#DDE4EC] bg-white p-4 sm:p-5";

function typePresentation(receipt: ReconciliationReceipt) {
  if (receipt.source_type === "opening_balance") {
    return {
      badge: <StatusBadge variant="warning" label="Opening credit" />,
      title: "Opening credit",
      description:
        "Pre-system funds imported as an opening balance. This credit has no bank cash behind it and cannot become a current cash collection.",
    };
  }
  if (receipt.source_type === "bank_direct") {
    return {
      badge: <StatusBadge variant="teal" label="Bank receipt" />,
      title: "Bank receipt",
      description: "Receipt created from a confirmed bank credit.",
    };
  }
  if (receipt.source_type === "gateway") {
    return {
      badge: <StatusBadge variant="teal" label="Gateway receipt" />,
      title: "Gateway receipt",
      description: "Receipt created from a gateway payment.",
    };
  }
  return {
    badge: <StatusBadge variant="neutral" label="Manual receipt" />,
    title: "Manual receipt",
    description: "Receipt recorded directly in the workspace.",
  };
}

function ReceiptDetail({ ctx }: { ctx: AppContextValue }) {
  const params = useParams<{ id: string }>();
  const [receipt, setReceipt] = useState<ReconciliationReceipt | null>(null);
  const [customers, setCustomers] = useState<CustomerOut[]>([]);
  const [error, setError] = useState("");

  useEffect(() => {
    let cancelled = false;
    Promise.all([
      api.getReconciliationReceipt(ctx.workspace.id, params.id),
      api.listCustomers(ctx.workspace.id),
    ]).then(
      ([receiptRow, customerRows]) => {
        if (!cancelled) {
          setReceipt(receiptRow);
          setCustomers(customerRows);
        }
      },
      (failure) => {
        if (!cancelled) {
          setError(failure instanceof Error ? failure.message : "Failed to load receipt.");
        }
      },
    );
    return () => {
      cancelled = true;
    };
  }, [ctx.workspace.id, params.id]);

  if (error) {
    return (
      <div role="alert" className="rounded-xl border border-[#FECACA] bg-[#FEF2F2] p-4 text-sm text-[#A3182D]">
        {error}
      </div>
    );
  }
  if (!receipt) {
    return <div className="h-48 animate-pulse rounded-xl border border-[#DDE4EC] bg-white" />;
  }

  const presentation = typePresentation(receipt);
  const customer = customers.find((row) => row.id === receipt.customer_id);

  return (
    <div className="space-y-4">
      <section aria-labelledby="receipt-detail-heading" className={card + " space-y-4"}>
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div>
            <h2 id="receipt-detail-heading" className="text-xl font-bold text-[#142337]">
              {presentation.title}
            </h2>
            <p className="mt-1 break-words font-mono text-sm text-[#53647A]">
              {receipt.reference || receipt.id}
            </p>
          </div>
          <div className="flex flex-wrap gap-2">
            {presentation.badge}
            <StatusBadge
              variant={receipt.status === "confirmed" ? "success" : "neutral"}
              label={receipt.status === "confirmed" ? "Confirmed" : "Reversed"}
            />
          </div>
        </div>

        <p className="rounded-lg bg-[#F5F7FB] p-3 text-sm text-[#53647A]">
          {presentation.description}
        </p>

        <dl className="grid grid-cols-2 gap-3 sm:grid-cols-4">
          {[
            ["Receipt amount", formatInr(receipt.amount_minor)],
            ["Available funds", formatInr(receipt.payment_available_minor)],
            ["Bank cash remaining", formatInr(receipt.bank_coverage_remaining_minor)],
            ["Receipt date", formatDate(receipt.receipt_date)],
          ].map(([label, value]) => (
            <div key={label} className="min-w-0 rounded-lg border border-[#DDE4EC] p-3">
              <dt className="text-xs text-[#53647A]">{label}</dt>
              <dd className="tabular mt-1 break-words font-semibold">{value}</dd>
            </div>
          ))}
        </dl>

        <dl className="grid gap-3 text-sm sm:grid-cols-2">
          <div>
            <dt className="text-xs text-[#53647A]">Customer</dt>
            <dd className="mt-0.5 font-semibold">
              {customer?.name || receipt.customer_id}
            </dd>
          </div>
          <div>
            <dt className="text-xs text-[#53647A]">Source type</dt>
            <dd className="mt-0.5 font-semibold">{receipt.source_type}</dd>
          </div>
          <div>
            <dt className="text-xs text-[#53647A]">Receipt ID</dt>
            <dd className="mt-0.5 break-all font-mono text-xs">{receipt.id}</dd>
          </div>
          <div>
            <dt className="text-xs text-[#53647A]">Version</dt>
            <dd className="mt-0.5 font-semibold">{receipt.version}</dd>
          </div>
        </dl>
      </section>

      <Link
        href="/receipts"
        className="inline-flex min-h-10 items-center rounded-lg border border-[#DDE4EC] bg-white px-3 text-sm font-semibold"
      >
        Back to receipts
      </Link>
    </div>
  );
}

export default function ReceiptDetailPage() {
  return (
    <AppShell title="Receipt Detail" subtitle="Receipt provenance and available funds">
      {(ctx) => <ReceiptDetail ctx={ctx} />}
    </AppShell>
  );
}
