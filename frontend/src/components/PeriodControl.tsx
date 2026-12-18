"use client";

import { FormEvent, useEffect, useRef, useState } from "react";
import { AppContextValue } from "@/components/AppShell";
import { StatusBadge } from "@/components/StatusBadge";
import { api, ApiError, FinancialPeriod } from "@/lib/api";
import { formatDate } from "@/lib/format";

const control = "min-h-10 rounded-lg border border-[#94A3B8] bg-white px-3 py-2 text-sm";
const button = "min-h-10 rounded-lg bg-[#006B61] px-4 text-sm font-semibold text-white disabled:bg-[#E2E8F0] disabled:text-[#53647A]";
const label = { open: "Open", closed: "Closed", reopened: "Reopened" } as const;

function failureMessage(failure: unknown) {
  if (failure instanceof ApiError && [401, 403].includes(failure.status)) {
    return "Access denied. Check your workspace permissions.";
  }
  return failure instanceof Error ? failure.message : "Could not load the period.";
}

export function PeriodControl({ ctx, initialMonth }: { ctx: AppContextValue; initialMonth: string }) {
  const ws = ctx.workspace.id;
  const [month, setMonth] = useState(initialMonth);
  const [record, setRecord] = useState<FinancialPeriod | null>(null);
  const [reason, setReason] = useState("");
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  const [loading, setLoading] = useState(true);
  const [pending, setPending] = useState(false);
  const [revision, setRevision] = useState(0);
  const inFlight = useRef(false);
  const outcome = useRef<HTMLDivElement>(null);
  const canClose = ["owner", "accountant"].includes(ctx.membership.role);
  const canReopen = ctx.membership.role === "owner";
  const validMonth = /^\d{4}-(0[1-9]|1[0-2])$/.test(month) && !month.startsWith("0000");

  useEffect(() => {
    if (!validMonth) return;
    const controller = new AbortController();
    setRecord(null);
    setReason("");
    setLoading(true);
    api.getPeriod(ws, month, controller.signal).then(
      (period) => { if (!controller.signal.aborted) setRecord(period); },
      (failure) => { if (!controller.signal.aborted) setError(failureMessage(failure)); },
    ).finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [ws, month, revision, validMonth]);

  useEffect(() => {
    if (message) outcome.current?.focus();
  }, [message]);

  async function transition(event: FormEvent) {
    event.preventDefault();
    if (inFlight.current || !record || record.period_ym !== month || loading) return;
    const reopening = record.status === "closed";
    if (reopening ? !canReopen || !reason.trim() : !canClose) return;
    inFlight.current = true;
    setPending(true);
    setError("");
    setMessage("");
    try {
      const updated = reopening ? await api.reopenPeriod(ws, month, reason.trim()) : await api.closePeriod(ws, month);
      setRecord(updated);
      setReason("");
      setMessage(`Period ${updated.period_ym} ${updated.status}.`);
    } catch (failure) {
      setError(failureMessage(failure));
      if (failure instanceof ApiError && failure.status === 409) setRevision((value) => value + 1);
    } finally {
      inFlight.current = false;
      setPending(false);
    }
  }

  const current = record?.period_ym === month ? record : null;
  return (
    <section aria-labelledby="period-heading" className="space-y-4 rounded-xl border border-[#DDE4EC] bg-white p-4 sm:p-5">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 id="period-heading" className="text-lg font-semibold">Financial period</h2>
        {current && <StatusBadge variant={current.status === "closed" ? "warning" : "neutral"} label={label[current.status]} />}
      </div>
      <div className="flex flex-wrap items-end gap-2">
        <label htmlFor="financial-month" className="block text-sm font-semibold">Workspace month
          <input type="month" id="financial-month" value={month} onChange={(event) => {
            setMonth(event.target.value);
            setError("");
            setMessage("");
          }} disabled={pending} className={control + " mt-1 block max-w-full"} />
        </label>
        <button type="button" className={control} disabled={!validMonth || loading || pending} onClick={() => {
          setError("");
          setMessage("");
          setRevision((value) => value + 1);
        }}>Refresh period</button>
      </div>
      {!validMonth && <p className="text-sm text-[#53647A]">Choose a valid workspace month.</p>}
      {loading && validMonth && <p role="status" className="text-sm text-[#53647A]">Loading period status...</p>}
      {error && <p role="alert" className="rounded-lg bg-[#FEF2F2] p-3 text-sm text-[#A3182D]">{error}</p>}
      {message && <div ref={outcome} tabIndex={-1} role="status" className="rounded-lg bg-[#E6F4F2] p-3 text-sm text-[#006B61]">{message}</div>}
      {current && (
        <>
          {current.status === "closed" && (
            <p className="rounded-lg bg-[#FEF3C7] p-3 text-sm text-[#854D0E]">
              Financial writes effective in {current.period_ym} are blocked. A workspace owner can reopen the period.
            </p>
          )}
          {(current.status === "closed" ? canReopen : canClose) && (
            <form onSubmit={transition} className="space-y-3">
              {current.status === "closed" && (
                <label htmlFor="period-reopen-reason" className="block text-sm font-semibold">Reopen reason
                  <textarea id="period-reopen-reason" value={reason} required maxLength={2000} disabled={pending}
                    onChange={(event) => setReason(event.target.value)} className={control + " mt-1 block w-full max-w-xl"} />
                </label>
              )}
              <button type="submit" disabled={pending || loading || (current.status === "closed" && !reason.trim())} className={button}>
                {pending ? "Saving..." : current.status === "closed" ? "Reopen period" : "Close period"}
              </button>
            </form>
          )}
          {current.history.length > 0 && (
            <section aria-labelledby="period-history" className="space-y-2 border-t border-[#DDE4EC] pt-3">
              <h3 id="period-history" className="font-semibold">Period history</h3>
              <ul className="space-y-2 text-sm">
                {current.history.map((event) => (
                  <li key={event.id} className="break-words">
                    <strong>{event.action === "period.closed" ? "Closed" : "Reopened"}</strong>
                    {" by "}{event.actor_name ?? "Former member"} on {formatDate(event.created_at)}
                    {event.reason && <p className="whitespace-pre-wrap text-[#53647A]">{event.reason}</p>}
                  </li>
                ))}
              </ul>
            </section>
          )}
        </>
      )}
    </section>
  );
}
