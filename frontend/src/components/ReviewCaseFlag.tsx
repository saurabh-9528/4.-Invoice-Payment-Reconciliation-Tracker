"use client";

import Link from "next/link";
import { FormEvent, useRef, useState } from "react";
import { api, ApiError, ReviewType } from "@/lib/api";

export const reviewTypes: Record<ReviewType, string> = {
  duplicate: "Duplicate",
  ambiguous: "Ambiguous match",
  missing_reference: "Missing reference",
  amount_difference: "Amount difference",
};

export function reviewError(error: unknown) {
  if (error instanceof ApiError && [401, 403].includes(error.status)) {
    return "Access denied. Check your workspace permissions.";
  }
  return error instanceof Error ? error.message : "The request failed.";
}

export function reviewCaseUrl(ws: string, id: string) {
  return `/reconciliation/exceptions?workspace=${ws}&case=${id}`;
}

export function ReviewCaseFlag({ ws, bankId, ambiguous }: { ws: string; bankId: string; ambiguous: boolean }) {
  const [open, setOpen] = useState(false);
  const [type, setType] = useState<ReviewType>(ambiguous ? "ambiguous" : "duplicate");
  const [reason, setReason] = useState("");
  const [caseId, setCaseId] = useState("");
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const submitting = useRef(false);
  const trigger = useRef<HTMLButtonElement>(null);
  const reasonInput = useRef<HTMLTextAreaElement>(null);

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (submitting.current || !reason.trim()) return;
    submitting.current = true;
    setPending(true);
    setError("");
    try {
      const created = await api.createReviewCase(ws, bankId, { case_type: type, reason: reason.trim() });
      setCaseId(created.id);
      setOpen(false);
    } catch (failure) {
      setError(reviewError(failure));
      if (failure instanceof ApiError && failure.caseId) setCaseId(failure.caseId);
    } finally {
      submitting.current = false;
      setPending(false);
    }
  }

  return (
    <section aria-label="Flag for review" className="space-y-3 border-t border-[#DDE4EC] pt-4">
      {!caseId && (
        <button type="button" ref={trigger} aria-expanded={open} aria-controls="flag-review-form"
          disabled={pending} className="min-h-10 rounded-lg border border-[#DDE4EC] px-3 text-sm font-semibold"
          onClick={() => {
            setOpen(!open);
            if (!open) requestAnimationFrame(() => reasonInput.current?.focus());
          }}>Flag for review</button>
      )}
      {error && <p role="alert" className="rounded-lg bg-[#FEF2F2] p-3 text-sm text-[#A3182D]">{error}</p>}
      {caseId && (
        <p role="status" className="text-sm">
          {!error && "Flagged for review. "}
          <Link href={reviewCaseUrl(ws, caseId)} className="font-semibold text-[#006B61] underline">View review case</Link>
        </p>
      )}
      <div id="flag-review-form" hidden={!open || !!caseId}>
        {open && !caseId && (
          <form onSubmit={submit} className="space-y-3 rounded-lg bg-[#F5F7FB] p-3">
            <label className="block text-sm font-semibold">Case type
              <select value={type} onChange={(event) => setType(event.target.value as ReviewType)}
                disabled={pending} className="mt-1 block w-full rounded-lg border border-[#94A3B8] bg-white p-2">
                {Object.entries(reviewTypes).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
              </select>
            </label>
            <label className="block text-sm font-semibold">Reason for review
              <textarea ref={reasonInput} value={reason} onChange={(event) => setReason(event.target.value)}
                required maxLength={2000} disabled={pending}
                className="mt-1 block w-full rounded-lg border border-[#94A3B8] bg-white p-2" />
            </label>
            <div className="flex flex-wrap gap-2">
              <button type="submit" disabled={pending || !reason.trim()}
                className="min-h-10 rounded-lg bg-[#006B61] px-3 text-sm font-semibold text-white disabled:bg-[#E2E8F0] disabled:text-[#53647A]">
                {pending ? "Creating case..." : "Create review case"}
              </button>
              <button type="button" disabled={pending} className="min-h-10 rounded-lg px-3 text-sm font-semibold"
                onClick={() => { setOpen(false); requestAnimationFrame(() => trigger.current?.focus()); }}>Cancel</button>
            </div>
          </form>
        )}
      </div>
    </section>
  );
}
