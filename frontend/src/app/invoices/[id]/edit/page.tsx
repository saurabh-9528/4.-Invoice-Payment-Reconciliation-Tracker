"use client";

import React, { useEffect, useState } from "react";
import { useParams } from "next/navigation";
import { AppContextValue, AppShell } from "@/components/AppShell";
import { InvoiceEditorForm } from "@/components/InvoiceEditorForm";
import { api, InvoiceOut } from "@/lib/api";

function EditInvoiceInner({ ctx }: { ctx: AppContextValue }) {
  const params = useParams<{ id: string }>();
  const [inv, setInv] = useState<InvoiceOut | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    api
      .getInvoice(ctx.workspace.id, params.id)
      .then(setInv)
      .catch((e) => setError(e instanceof Error ? e.message : "Failed to load invoice."));
  }, [ctx.workspace.id, params.id]);

  if (error) {
    return (
      <div role="alert" className="rounded-xl border border-[#FECACA] bg-[#FEF2F2] p-4 text-sm text-[#A3182D]">
        {error}
      </div>
    );
  }
  if (!inv) {
    return <div className="h-40 animate-pulse rounded-xl border border-[#DDE4EC] bg-white" />;
  }
  if (inv.lifecycle_status !== "draft") {
    return (
      <div role="alert" className="rounded-xl border border-[#FDE68A] bg-[#FFFBEB] p-4 text-sm text-[#854D0E]">
        This invoice is <strong>{inv.lifecycle_status}</strong> and immutable. Drafts only can be edited.
      </div>
    );
  }
  return <InvoiceEditorForm ctx={ctx} existingInvoice={inv} />;
}

export default function EditInvoicePage() {
  return (
    <AppShell title="Edit Invoice Draft" subtitle="Modify draft lines before issuing">
      {(ctx) => <EditInvoiceInner ctx={ctx} />}
    </AppShell>
  );
}
