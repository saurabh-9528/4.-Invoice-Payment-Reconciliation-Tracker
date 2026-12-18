"use client";

import { useCallback, useEffect, useMemo, useState } from "react";
import { AppContextValue, AppShell } from "@/components/AppShell";
import {
  api,
  CustomerOut,
  RecurringInterval,
  RecurringTemplateOut,
} from "@/lib/api";
import { formatDate, formatInr } from "@/lib/format";

interface LineDraft {
  description: string;
  quantity: string;
  unitPriceInr: string;
}

const INTERVAL_LABELS: Record<string, string> = {
  daily: "Daily",
  weekly: "Weekly",
  monthly: "Monthly",
  quarterly: "Quarterly",
  yearly: "Yearly",
};

const INTERVAL_PLURALS: Record<string, string> = {
  daily: "days",
  weekly: "weeks",
  monthly: "months",
  quarterly: "quarters",
  yearly: "years",
};

function formatInterval(interval: string, count: number): string {
  if (count <= 1) {
    return INTERVAL_LABELS[interval] ?? interval;
  }
  const unit = INTERVAL_PLURALS[interval] ?? `${interval}s`;
  return `Every ${count} ${unit}`;
}

function computeLineSubtotalMinor(qtyMilli: number, unitPriceMinor: number): number {
  return Math.floor((qtyMilli * unitPriceMinor + 500) / 1000);
}

function computeTemplateCycleMinor(template: RecurringTemplateOut): number {
  let total = 0;
  for (const line of template.lines) {
    if (!line.is_active) continue;
    const sub = computeLineSubtotalMinor(line.quantity_milli, line.unit_price_minor);
    const bps = line.tax_rate_bps ?? 0;
    const tax = bps > 0 ? Math.floor((sub * bps + 5000) / 10000) : 0;
    total += sub + tax;
  }
  return total;
}

export default function RecurringTemplatesPage() {
  return (
    <AppShell
      title="Recurring Templates"
      subtitle="Automated recurring invoice schedules (INR)"
    >
      {(ctx) => <RecurringTemplatesContent ctx={ctx} />}
    </AppShell>
  );
}

function RecurringTemplatesContent({ ctx }: { ctx: AppContextValue }) {
  const canWriteDraft = ["owner", "accountant", "staff"].includes(ctx.membership.role);

  const [templates, setTemplates] = useState<RecurringTemplateOut[]>([]);
  const [customers, setCustomers] = useState<CustomerOut[]>([]);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);

  const [customerId, setCustomerId] = useState("");
  const [templateName, setTemplateName] = useState("");
  const [description, setDescription] = useState("");
  const [interval, setInterval] = useState<RecurringInterval>("monthly");
  const [intervalCount, setIntervalCount] = useState("1");
  const [initialScheduledDate, setInitialScheduledDate] = useState("");
  const [lines, setLines] = useState<LineDraft[]>([
    { description: "", quantity: "1", unitPriceInr: "" },
  ]);

  const [submitting, setSubmitting] = useState(false);
  const [formError, setFormError] = useState<string | null>(null);
  const [formSuccess, setFormSuccess] = useState<string | null>(null);

  const loadData = useCallback(async () => {
    setLoading(true);
    setLoadError(null);
    try {
      const [tplRows, custRows] = await Promise.all([
        api.listRecurringTemplates(ctx.workspace.id),
        api.listCustomers(ctx.workspace.id),
      ]);
      setTemplates(tplRows);
      setCustomers(custRows);
      setCustomerId((prev) => {
        if (prev && custRows.some((c) => c.id === prev && !c.is_archived)) return prev;
        return custRows.find((c) => !c.is_archived)?.id ?? "";
      });
    } catch (e: unknown) {
      setLoadError(
        e instanceof Error ? e.message : "Failed to load recurring templates"
      );
    } finally {
      setLoading(false);
    }
  }, [ctx.workspace.id]);

  useEffect(() => {
    loadData();
  }, [loadData]);

  const customerMap = useMemo(() => {
    const map = new Map<string, string>();
    for (const c of customers) {
      map.set(c.id, c.name);
    }
    return map;
  }, [customers]);

  const activeCustomers = useMemo(
    () => customers.filter((c) => !c.is_archived),
    [customers]
  );

  const previewTotalMinor = useMemo(() => {
    let total = 0;
    for (const l of lines) {
      const q = Math.round(Number(l.quantity) * 1000);
      const p = Math.round(Number(l.unitPriceInr) * 100);
      if (q > 0 && p > 0) {
        total += computeLineSubtotalMinor(q, p);
      }
    }
    return total;
  }, [lines]);

  function addLine() {
    setLines((prev) => [...prev, { description: "", quantity: "1", unitPriceInr: "" }]);
  }

  function removeLine(idx: number) {
    setLines((prev) => prev.filter((_, i) => i !== idx));
  }

  function updateLine(idx: number, patch: Partial<LineDraft>) {
    setLines((prev) => prev.map((l, i) => (i === idx ? { ...l, ...patch } : l)));
  }

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    setFormError(null);
    setFormSuccess(null);

    if (!customerId) {
      setFormError("Please select an active customer.");
      return;
    }
    if (!templateName.trim()) {
      setFormError("Please enter a template name.");
      return;
    }
    const parsedCount = Number(intervalCount);
    if (!Number.isInteger(parsedCount) || parsedCount < 1) {
      setFormError("Interval count must be a whole number of at least 1.");
      return;
    }
    if (!initialScheduledDate) {
      setFormError("Please select the first scheduled date.");
      return;
    }

    const parsedLines = lines.map((l) => ({
      description: l.description.trim(),
      quantity_milli: Math.round(Number(l.quantity) * 1000),
      unit_price_minor: Math.round(Number(l.unitPriceInr) * 100),
      tax_rate_bps: 0,
    }));

    if (
      parsedLines.some(
        (l) => !l.description || l.quantity_milli <= 0 || l.unit_price_minor <= 0
      )
    ) {
      setFormError(
        "Every line item must have a description, positive quantity, and positive unit price."
      );
      return;
    }

    setSubmitting(true);
    try {
      const created = await api.createRecurringTemplate(ctx.workspace.id, {
        customer_id: customerId,
        template_name: templateName.trim(),
        description: description.trim() ? description.trim() : null,
        interval,
        interval_count: parsedCount,
        initial_scheduled_date: initialScheduledDate,
        lines: parsedLines,
      });

      setTemplateName("");
      setDescription("");
      setInterval("monthly");
      setIntervalCount("1");
      setInitialScheduledDate("");
      setLines([{ description: "", quantity: "1", unitPriceInr: "" }]);
      setFormSuccess(
        `Created template "${created.template_name ?? "Recurring template"}"${
          created.anchor_day != null ? ` (anchor day ${created.anchor_day})` : ""
        }.`
      );
      await loadData();
    } catch (err: unknown) {
      setFormError(
        err instanceof Error ? err.message : "Failed to create recurring template"
      );
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <div className="space-y-6">
      {canWriteDraft ? (
        <section
          aria-labelledby="create-template-heading"
          className="rounded-xl border border-[#DDE4EC] bg-white p-5 shadow-sm md:p-6"
        >
          <div className="mb-4 flex flex-wrap items-start justify-between gap-2">
            <div>
              <h2
                id="create-template-heading"
                className="text-base font-semibold text-[#0F172A]"
              >
                New Recurring Template
              </h2>
              <p className="mt-1 text-xs text-[#475569]">
                Anchor day is derived automatically from the first scheduled date on the server.
              </p>
            </div>
          </div>

          <form onSubmit={handleSubmit} className="space-y-5">
            {formError && (
              <div
                role="alert"
                className="rounded-lg border border-[#FECACA] bg-[#FEF2F2] px-4 py-3 text-sm text-[#991B1B]"
              >
                {formError}
              </div>
            )}

            {formSuccess && (
              <div
                role="status"
                className="rounded-lg border border-[#A7F3D0] bg-[#ECFDF5] px-4 py-3 text-sm text-[#065F46]"
              >
                {formSuccess}
              </div>
            )}

            <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
              <div>
                <label
                  htmlFor="rt-customer"
                  className="mb-1 block text-xs font-medium uppercase text-[#475569]"
                >
                  Customer *
                </label>
                <select
                  id="rt-customer"
                  value={customerId}
                  onChange={(e) => setCustomerId(e.target.value)}
                  className="w-full rounded-lg border border-[#DDE4EC] bg-white px-3 py-2 text-sm text-[#0F172A] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#006B61]"
                  required
                >
                  {activeCustomers.length === 0 && (
                    <option value="">No active customers available</option>
                  )}
                  {activeCustomers.map((c) => (
                    <option key={c.id} value={c.id}>
                      {c.name}
                      {c.email ? ` (${c.email})` : ""}
                    </option>
                  ))}
                </select>
              </div>

              <div>
                <label
                  htmlFor="rt-name"
                  className="mb-1 block text-xs font-medium uppercase text-[#475569]"
                >
                  Template Name *
                </label>
                <input
                  id="rt-name"
                  type="text"
                  maxLength={160}
                  placeholder="Monthly Retainer"
                  value={templateName}
                  onChange={(e) => setTemplateName(e.target.value)}
                  className="w-full rounded-lg border border-[#DDE4EC] bg-white px-3 py-2 text-sm text-[#0F172A] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#006B61]"
                  required
                />
              </div>

              <div>
                <label
                  htmlFor="rt-interval"
                  className="mb-1 block text-xs font-medium uppercase text-[#475569]"
                >
                  Interval *
                </label>
                <select
                  id="rt-interval"
                  value={interval}
                  onChange={(e) => setInterval(e.target.value as RecurringInterval)}
                  className="w-full rounded-lg border border-[#DDE4EC] bg-white px-3 py-2 text-sm text-[#0F172A] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#006B61]"
                >
                  <option value="daily">Daily</option>
                  <option value="weekly">Weekly</option>
                  <option value="monthly">Monthly</option>
                  <option value="quarterly">Quarterly</option>
                  <option value="yearly">Yearly</option>
                </select>
              </div>

              <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
                <div>
                  <label
                    htmlFor="rt-interval-count"
                    className="mb-1 block text-xs font-medium uppercase text-[#475569]"
                  >
                    Every N Cycles *
                  </label>
                  <input
                    id="rt-interval-count"
                    type="number"
                    min="1"
                    step="1"
                    value={intervalCount}
                    onChange={(e) => setIntervalCount(e.target.value)}
                    className="w-full rounded-lg border border-[#DDE4EC] bg-white px-3 py-2 text-sm text-[#0F172A] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#006B61]"
                    required
                  />
                </div>

                <div>
                  <label
                    htmlFor="rt-initial-date"
                    className="mb-1 block text-xs font-medium uppercase text-[#475569]"
                  >
                    First Scheduled Date *
                  </label>
                  <input
                    id="rt-initial-date"
                    type="date"
                    value={initialScheduledDate}
                    onChange={(e) => setInitialScheduledDate(e.target.value)}
                    className="w-full rounded-lg border border-[#DDE4EC] bg-white px-3 py-2 text-sm text-[#0F172A] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#006B61]"
                    required
                  />
                </div>
              </div>

              <div className="md:col-span-2">
                <label
                  htmlFor="rt-description"
                  className="mb-1 block text-xs font-medium uppercase text-[#475569]"
                >
                  Schedule Description (Optional)
                </label>
                <input
                  id="rt-description"
                  type="text"
                  maxLength={500}
                  placeholder="Optional internal note for this schedule"
                  value={description}
                  onChange={(e) => setDescription(e.target.value)}
                  className="w-full rounded-lg border border-[#DDE4EC] bg-white px-3 py-2 text-sm text-[#0F172A] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#006B61]"
                />
              </div>
            </div>

            <div className="space-y-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <h3 className="text-sm font-semibold text-[#0F172A]">Line Items</h3>
                <button
                  type="button"
                  onClick={addLine}
                  className="rounded-lg border border-[#DDE4EC] bg-white px-3 py-1.5 text-xs font-medium text-[#0F172A] hover:bg-[#F5F7FB] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#006B61]"
                >
                  + Add Line
                </button>
              </div>

              {lines.map((line, idx) => {
                const lineSubtotal = computeLineSubtotalMinor(
                  Math.max(0, Math.round(Number(line.quantity || 0) * 1000)),
                  Math.max(0, Math.round(Number(line.unitPriceInr || 0) * 100))
                );
                return (
                  <div
                    key={idx}
                    className="grid grid-cols-1 gap-3 rounded-lg border border-[#DDE4EC] p-3 md:grid-cols-12 md:items-end"
                  >
                    <div className="md:col-span-5">
                      <label
                        htmlFor={`rt-line-desc-${idx}`}
                        className="mb-1 block text-xs font-medium text-[#475569]"
                      >
                        Item Description *
                      </label>
                      <input
                        id={`rt-line-desc-${idx}`}
                        type="text"
                        placeholder="Monthly SaaS subscription"
                        value={line.description}
                        onChange={(e) =>
                          updateLine(idx, { description: e.target.value })
                        }
                        className="w-full rounded border border-[#DDE4EC] px-2.5 py-1.5 text-sm text-[#0F172A] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#006B61]"
                        required
                      />
                    </div>

                    <div className="md:col-span-2">
                      <label
                        htmlFor={`rt-line-qty-${idx}`}
                        className="mb-1 block text-xs font-medium text-[#475569]"
                      >
                        Qty *
                      </label>
                      <input
                        id={`rt-line-qty-${idx}`}
                        type="number"
                        step="0.001"
                        min="0.001"
                        value={line.quantity}
                        onChange={(e) => updateLine(idx, { quantity: e.target.value })}
                        className="w-full rounded border border-[#DDE4EC] px-2.5 py-1.5 text-sm tabular-nums text-[#0F172A] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#006B61]"
                        required
                      />
                    </div>

                    <div className="md:col-span-3">
                      <label
                        htmlFor={`rt-line-price-${idx}`}
                        className="mb-1 block text-xs font-medium text-[#475569]"
                      >
                        Unit Price (INR) *
                      </label>
                      <input
                        id={`rt-line-price-${idx}`}
                        type="number"
                        step="0.01"
                        min="0.01"
                        placeholder="0.00"
                        value={line.unitPriceInr}
                        onChange={(e) =>
                          updateLine(idx, { unitPriceInr: e.target.value })
                        }
                        className="w-full rounded border border-[#DDE4EC] px-2.5 py-1.5 text-sm tabular-nums text-[#0F172A] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#006B61]"
                        required
                      />
                    </div>

                    <div className="flex items-center justify-between gap-2 md:col-span-2 md:flex-col md:items-end">
                      <span className="text-xs font-semibold tabular-nums text-[#0F172A]">
                        {formatInr(lineSubtotal)}
                      </span>
                      {lines.length > 1 && (
                        <button
                          type="button"
                          onClick={() => removeLine(idx)}
                          aria-label={`Remove line ${idx + 1}`}
                          className="rounded px-2 py-1 text-xs font-medium text-[#991B1B] hover:bg-[#FEF2F2] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#006B61]"
                        >
                          Remove
                        </button>
                      )}
                    </div>
                  </div>
                );
              })}
            </div>

            <div className="flex flex-wrap items-center justify-between gap-4 border-t border-[#DDE4EC] pt-4">
              <div className="text-sm text-[#475569]">
                Preview cycle total:{" "}
                <span className="font-semibold tabular-nums text-[#0F172A]">
                  {formatInr(previewTotalMinor)}
                </span>
              </div>

              <button
                type="submit"
                disabled={submitting || activeCustomers.length === 0}
                className="rounded-lg bg-[#006B61] px-5 py-2.5 text-sm font-medium text-white hover:bg-[#00574F] disabled:opacity-50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#0D1B2A] focus-visible:ring-offset-2"
              >
                {submitting ? "Creating…" : "Create Recurring Template"}
              </button>
            </div>
          </form>
        </section>
      ) : (
        <section
          aria-label="Permission notice"
          className="rounded-xl border border-[#DDE4EC] bg-white px-5 py-4 text-sm text-[#334155]"
        >
          <p>
            Signed in with read-only access (
            <span className="font-medium text-[#0F172A]">{ctx.membership.role}</span>
            ). You can view recurring schedules below; creating templates requires{" "}
            <span className="font-medium text-[#0F172A]">owner</span>,{" "}
            <span className="font-medium text-[#0F172A]">accountant</span>, or{" "}
            <span className="font-medium text-[#0F172A]">staff</span> permissions.
          </p>
        </section>
      )}

      <section
        aria-labelledby="template-list-heading"
        className="overflow-hidden rounded-xl border border-[#DDE4EC] bg-white shadow-sm"
      >
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[#DDE4EC] px-5 py-4">
          <h2 id="template-list-heading" className="text-base font-semibold text-[#0F172A]">
            Scheduled Templates
          </h2>
          <span className="text-xs font-medium text-[#475569]">
            {templates.length} {templates.length === 1 ? "template" : "templates"}
          </span>
        </div>

        {loading ? (
          <div className="p-8 text-center text-sm text-[#475569]">
            Loading recurring templates…
          </div>
        ) : loadError ? (
          <div role="alert" className="m-4 rounded-lg border border-[#FECACA] bg-[#FEF2F2] p-4 text-sm text-[#991B1B]">
            {loadError}
          </div>
        ) : templates.length === 0 ? (
          <div className="p-8 text-center text-sm text-[#475569]">
            No recurring templates configured for this workspace yet.
          </div>
        ) : (
          <>
            <div className="hidden overflow-x-auto md:block">
              <table className="w-full text-left text-sm">
                <thead className="border-b border-[#DDE4EC] bg-[#F8FAFC] text-xs font-semibold uppercase text-[#475569]">
                  <tr>
                    <th scope="col" className="px-4 py-3">Template</th>
                    <th scope="col" className="px-4 py-3">Customer</th>
                    <th scope="col" className="px-4 py-3">Interval</th>
                    <th scope="col" className="px-4 py-3">Next Run Date</th>
                    <th scope="col" className="px-4 py-3 text-right">Cycle Total</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-[#DDE4EC]">
                  {templates.map((tpl) => {
                    const customerName = tpl.customer_id
                      ? customerMap.get(tpl.customer_id) ?? tpl.customer_id
                      : "Unassigned";
                    const cycleTotalMinor = computeTemplateCycleMinor(tpl);
                    return (
                      <tr key={tpl.id} className="hover:bg-[#F8FAFC]">
                        <td className="px-4 py-3">
                          <div className="font-semibold text-[#0F172A]">
                            {tpl.template_name ?? "Untitled template"}
                          </div>
                          {tpl.description && (
                            <div className="mt-0.5 text-xs text-[#475569]">
                              {tpl.description}
                            </div>
                          )}
                        </td>
                        <td className="px-4 py-3 text-[#0F172A]">{customerName}</td>
                        <td className="px-4 py-3 text-[#0F172A]">
                          <span>{formatInterval(tpl.interval, tpl.interval_count)}</span>
                          {tpl.anchor_day != null && (
                            <span className="ml-2 inline-block rounded bg-[#EEF2F6] px-2 py-0.5 text-xs font-medium text-[#1E293B]">
                              Anchor day {tpl.anchor_day}
                            </span>
                          )}
                        </td>
                        <td className="px-4 py-3 tabular-nums text-[#0F172A]">
                          {formatDate(tpl.next_run_date)}
                        </td>
                        <td className="px-4 py-3 text-right font-semibold tabular-nums text-[#0F172A]">
                          {formatInr(cycleTotalMinor)}
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>

            <div className="space-y-3 p-3 md:hidden">
              {templates.map((tpl) => {
                const customerName = tpl.customer_id
                  ? customerMap.get(tpl.customer_id) ?? tpl.customer_id
                  : "Unassigned";
                const cycleTotalMinor = computeTemplateCycleMinor(tpl);
                return (
                  <article
                    key={tpl.id}
                    className="rounded-lg border border-[#DDE4EC] p-3.5"
                  >
                    <div className="flex items-start justify-between gap-2">
                      <div>
                        <div className="font-semibold text-[#0F172A]">
                          {tpl.template_name ?? "Untitled template"}
                        </div>
                        <div className="text-xs text-[#475569]">{customerName}</div>
                      </div>
                      <span className="font-semibold tabular-nums text-sm text-[#0F172A]">
                        {formatInr(cycleTotalMinor)}
                      </span>
                    </div>

                    {tpl.description && (
                      <p className="mt-1.5 text-xs text-[#475569]">{tpl.description}</p>
                    )}

                    <div className="mt-3 grid grid-cols-2 gap-2 text-xs">
                      <div>
                        <span className="block text-[#475569]">Interval</span>
                        <span className="font-medium text-[#0F172A]">
                          {formatInterval(tpl.interval, tpl.interval_count)}
                          {tpl.anchor_day != null ? ` (day ${tpl.anchor_day})` : ""}
                        </span>
                      </div>
                      <div>
                        <span className="block text-[#475569]">Next Run Date</span>
                        <span className="font-medium tabular-nums text-[#0F172A]">
                          {formatDate(tpl.next_run_date)}
                        </span>
                      </div>
                    </div>
                  </article>
                );
              })}
            </div>
          </>
        )}
      </section>
    </div>
  );
}
