"use client";

import React from "react";
import { AppShell } from "@/components/AppShell";
import { InvoiceEditorForm } from "@/components/InvoiceEditorForm";

export default function NewInvoicePage() {
  return (
    <AppShell
      title="New Invoice Draft"
      subtitle="Ordinary commercial invoice (INR · Server-computed paise totals)"
    >
      {(ctx) => <InvoiceEditorForm ctx={ctx} />}
    </AppShell>
  );
}
