"use client";

import Link from "next/link";
import { FormEvent, useEffect, useRef, useState } from "react";
import { AppContextValue, AppShell } from "@/components/AppShell";
import { StatusBadge } from "@/components/StatusBadge";
import {
  api,
  ApiError,
  OpeningBalanceCommitResult,
  OpeningBalanceImportBatch,
  OpeningBalanceImportRow,
  OpeningBalanceRowStatus,
} from "@/lib/api";
import { formatDate, formatInr } from "@/lib/format";

const card = "min-w-0 rounded-xl border border-[#DDE4EC] bg-white p-4 sm:p-5";
const input = "mt-1 block min-w-0 w-full rounded-lg border border-[#94A3B8] bg-white p-2 text-sm";
const button = "inline-flex min-h-10 items-center rounded-lg border border-[#DDE4EC] bg-white px-3 text-sm font-semibold disabled:opacity-50";
const primary = "min-h-10 rounded-lg bg-[#006B61] px-4 text-sm font-semibold text-white disabled:bg-[#E2E8F0] disabled:text-[#53647A]";
const muted = "text-sm text-[#53647A]";

const mappingFields = [
  ["source", "Source", "Required"],
  ["source_row_reference", "Source row reference", "Required"],
  ["row_type", "Row type", "Required: opening_receivable or opening_credit"],
  ["customer_ref", "Customer reference", "Required: customer UUID or unique email"],
  ["effective_date", "Effective date", "Required: YYYY-MM-DD"],
  ["amount", "Amount", "Required: positive INR with at most two decimals"],
  ["original_issue_date", "Original issue date", "Required for opening invoices"],
  ["original_due_date", "Original due date", "Required for opening invoices"],
  ["original_invoice_number", "Original invoice number", "Optional"],
  ["description", "Description", "Optional"],
] as const;

const requiredFields = new Set([
  "source",
  "source_row_reference",
  "row_type",
  "customer_ref",
  "effective_date",
  "amount",
]);

const aliases: Record<string, string[]> = {
  source: ["source", "ledger", "ledger_source", "system"],
  source_row_reference: ["source_row_reference", "row_reference", "source_ref", "reference", "id"],
  row_type: ["row_type", "balance_type", "type", "entry_type"],
  customer_ref: ["customer_ref", "customer_id", "customer_email", "customer"],
  effective_date: ["effective_date", "effective_on", "as_of_date", "date"],
  amount: ["amount", "amount_inr", "balance", "value"],
  original_issue_date: ["original_issue_date", "invoice_issue_date", "legacy_issue_date"],
  original_due_date: ["original_due_date", "invoice_due_date", "legacy_due_date"],
  original_invoice_number: ["original_invoice_number", "legacy_invoice_number", "invoice_number"],
  description: ["description", "narrative", "narration", "details"],
};

const statusPresentation: Record<
  OpeningBalanceRowStatus,
  ["success" | "warning" | "error" | "neutral" | "teal", string]
> = {
  eligible: ["success", "Eligible"],
  invalid: ["error", "Invalid row"],
  duplicate: ["neutral", "Duplicate"],
  conflict: ["error", "Conflict"],
  committed: ["teal", "Committed"],
};

function normalizedHeader(name: string) {
  return name.replace(/^\uFEFF/, "").trim().toLowerCase().replace(/[\s-]+/g, "_");
}

function readHeaders(text: string): string[] {
  const names: string[] = [];
  let value = "";
  let quoted = false;
  for (let index = 0; index < text.length; index++) {
    const character = text[index];
    if (character === '"') {
      if (quoted && text[index + 1] === '"') {
        value += '"';
        index++;
      } else {
        quoted = !quoted;
      }
    } else if (!quoted && character === ",") {
      names.push(value.trim());
      value = "";
    } else if (!quoted && (character === "\r" || character === "\n")) {
      break;
    } else {
      value += character;
    }
  }
  if (quoted) throw new Error("The CSV header has an unclosed quote.");
  names.push(value.trim());
  if (
    names.length < 2 ||
    names.some((name) => !name) ||
    new Set(names).size !== names.length
  ) {
    throw new Error("The CSV needs a header with distinct, nonempty column names.");
  }
  return names;
}

function errorText(error: unknown) {
  if (error instanceof ApiError && [401, 403].includes(error.status)) {
    return "Access denied for this workspace.";
  }
  if (error instanceof ApiError && error.code === "PERIOD_CLOSED") {
    return error.message;
  }
  if (error instanceof ApiError && error.code === "CUSTOMER_NOT_ELIGIBLE") {
    return error.message;
  }
  if (error instanceof ApiError && error.code === "OPENING_BALANCE_CONFLICT") {
    return error.message;
  }
  return error instanceof Error ? error.message : "The request failed.";
}

function rowTypeLabel(row: { row_type: string | null }) {
  if (row.row_type === "opening_receivable") return "Opening invoice";
  if (row.row_type === "opening_credit") return "Opening credit";
  return "Unclassified row";
}

function rowTypeBadge(row: { row_type: string | null }) {
  if (row.row_type === "opening_receivable") {
    return <StatusBadge variant="teal" label="Opening invoice" />;
  }
  if (row.row_type === "opening_credit") {
    return <StatusBadge variant="warning" label="Opening credit" />;
  }
  return <StatusBadge variant="neutral" label="Unclassified" />;
}

type CommitAttempt = { batchId: string; key: string };

function attemptStorageKey(userId: string, workspaceId: string, batchId: string) {
  return `opening-balance-commit:${userId}:${workspaceId}:${batchId}`;
}

function latestAttemptStorageKey(userId: string, workspaceId: string) {
  return `opening-balance-commit-latest:${userId}:${workspaceId}`;
}

function OpeningBalanceImportFlow({ ctx }: { ctx: AppContextValue }) {
  const ws = ctx.workspace.id;
  const [file, setFile] = useState<File | null>(null);
  const [headers, setHeaders] = useState<string[]>([]);
  const [mapping, setMapping] = useState<Record<string, string>>({});
  const [preview, setPreview] = useState<OpeningBalanceImportBatch | null>(null);
  const [commitResult, setCommitResult] = useState<OpeningBalanceCommitResult | null>(null);
  const [confirming, setConfirming] = useState(false);
  const [attempt, setAttempt] = useState<CommitAttempt | null>(null);
  const [busy, setBusy] = useState<"preview" | "commit" | "download" | null>(null);
  const [error, setError] = useState("");
  const [uncertain, setUncertain] = useState(false);
  const run = useRef(false);
  const fileRevision = useRef(0);
  const reviewHeading = useRef<HTMLHeadingElement>(null);
  const resultHeading = useRef<HTMLHeadingElement>(null);
  const alert = useRef<HTMLDivElement>(null);

  useEffect(() => {
    let cancelled = false;
    let saved: CommitAttempt | null = null;
    try {
      const raw = window.sessionStorage.getItem(
        latestAttemptStorageKey(ctx.user.id, ws),
      );
      if (raw) {
        const parsed = JSON.parse(raw) as Partial<CommitAttempt>;
        if (parsed.batchId && parsed.key) {
          saved = { batchId: parsed.batchId, key: parsed.key };
        }
      }
    } catch {
      // The per-batch key below is still used when this page has a preview.
    }
    if (!saved) return;
    api
      .getOpeningBalanceImport(ws, saved.batchId)
      .then((batch) => {
        if (cancelled) return;
        setPreview(batch);
        if (batch.status === "preview") {
          setAttempt(saved);
          setConfirming(true);
        } else {
          clearStoredAttempt(saved.batchId);
        }
      })
      .catch(() => {
        // Keep the saved key so a later reload can retry the lookup.
      });
    return () => {
      cancelled = true;
    };
  }, [ctx.user.id, ws]);

  useEffect(() => {
    if (!preview || preview.status !== "preview") return;
    const key = attemptStorageKey(ctx.user.id, ws, preview.batch_id);
    try {
      const saved = window.sessionStorage.getItem(key);
      if (saved) setAttempt({ batchId: preview.batch_id, key: saved });
    } catch {
      // The in-memory attempt remains available for an in-tab retry.
    }
  }, [ctx.user.id, preview, ws]);

  useEffect(() => {
    if (preview) reviewHeading.current?.focus();
  }, [preview]);

  useEffect(() => {
    if (commitResult) resultHeading.current?.focus();
  }, [commitResult]);

  useEffect(() => {
    if (error) alert.current?.focus();
  }, [error]);

  function clearStoredAttempt(batchId = preview?.batch_id) {
    if (!batchId) return;
    try {
      window.sessionStorage.removeItem(
        attemptStorageKey(ctx.user.id, ws, batchId),
      );
      const latestKey = latestAttemptStorageKey(ctx.user.id, ws);
      const latest = window.sessionStorage.getItem(latestKey);
      if (latest) {
        const parsed = JSON.parse(latest) as Partial<CommitAttempt>;
        if (parsed.batchId === batchId) {
          window.sessionStorage.removeItem(latestKey);
        }
      }
    } catch {
      // Storage is a convenience; the in-memory key remains authoritative.
    }
  }

  function storeAttempt(next: CommitAttempt) {
    try {
      window.sessionStorage.setItem(
        attemptStorageKey(ctx.user.id, ws, next.batchId),
        next.key,
      );
      window.sessionStorage.setItem(
        latestAttemptStorageKey(ctx.user.id, ws),
        JSON.stringify(next),
      );
    } catch {
      // The in-memory key still guarantees an in-tab same-key retry.
    }
  }

  function resetReview() {
    setPreview(null);
    setCommitResult(null);
    setConfirming(false);
    setAttempt(null);
    setError("");
    setUncertain(false);
  }

  async function chooseFile(next: File | null) {
    const revision = ++fileRevision.current;
    resetReview();
    setFile(null);
    setHeaders([]);
    setMapping({});
    if (!next) return;
    try {
      const columnsInFile = readHeaders(await next.text());
      if (revision !== fileRevision.current) return;
      const normalized = new Map(
        columnsInFile.map((name) => [normalizedHeader(name), name]),
      );
      setHeaders(columnsInFile);
      setMapping(
        Object.fromEntries(
          mappingFields.flatMap(([key]) => {
            const match = aliases[key]
              .map((alias) => normalized.get(alias))
              .find((name): name is string => Boolean(name));
            return match ? [[key, match]] : [];
          }),
        ),
      );
      setFile(next);
    } catch (failure) {
      if (revision === fileRevision.current) setError(errorText(failure));
    }
  }

  const mappedColumns = Object.values(mapping).filter(Boolean);
  const duplicateMapping = new Set(mappedColumns).size !== mappedColumns.length;
  const missingRequired = mappingFields
    .filter(([key]) => requiredFields.has(key))
    .filter(([key]) => !mapping[key]);
  const mappingValid =
    missingRequired.length === 0 && !duplicateMapping && mappedColumns.length > 0;
  const hasPreviewErrors =
    (preview?.error_rows ?? 0) +
      (preview?.duplicate_rows ?? 0) +
      (preview?.conflict_rows ?? 0) >
    0;

  async function stage(event: FormEvent) {
    event.preventDefault();
    if (run.current || !file || !mappingValid) return;
    run.current = true;
    setBusy("preview");
    resetReview();
    setError("");
    try {
      const response = await api.previewOpeningBalanceImport(
        ws,
        file,
        Object.fromEntries(
          Object.entries(mapping).filter(([, value]) => Boolean(value)),
        ),
      );
      setPreview(response);
      setConfirming(false);
    } catch (failure) {
      setError(errorText(failure));
    } finally {
      setBusy(null);
      run.current = false;
    }
  }

  async function commit() {
    if (
      run.current ||
      !preview ||
      preview.status !== "preview" ||
      preview.eligible_rows <= 0
    ) {
      return;
    }
    run.current = true;
    const outgoing: CommitAttempt =
      attempt?.batchId === preview.batch_id
        ? attempt
        : { batchId: preview.batch_id, key: crypto.randomUUID() };
    setAttempt(outgoing);
    setBusy("commit");
    setError("");
    setUncertain(false);
    try {
      const response = await api.commitOpeningBalanceImport(
        ws,
        preview.batch_id,
        outgoing.key,
      );
      setCommitResult(response);
      setAttempt(null);
      setConfirming(false);
      clearStoredAttempt(preview.batch_id);
    } catch (failure) {
      if (!(failure instanceof ApiError) || failure.status >= 500) {
        setAttempt(outgoing);
        storeAttempt(outgoing);
        setUncertain(true);
        setError(
          "The commit outcome is uncertain. Retry the original commit with the same idempotency key to check the result.",
        );
      } else {
        setAttempt(null);
        clearStoredAttempt(preview.batch_id);
        setError(errorText(failure));
      }
    } finally {
      setBusy(null);
      run.current = false;
    }
  }

  async function downloadErrors() {
    if (run.current || !preview) return;
    run.current = true;
    setBusy("download");
    setError("");
    try {
      const batchId = commitResult?.batch_id ?? preview.batch_id;
      const url = URL.createObjectURL(
        await api.downloadOpeningBalanceErrors(ws, batchId),
      );
      const link = document.createElement("a");
      link.href = url;
      link.download = `opening-balance-${batchId}-errors.csv`;
      link.click();
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (failure) {
      setError(errorText(failure));
    } finally {
      setBusy(null);
      run.current = false;
    }
  }

  const resultRows = commitResult?.rows ?? preview?.rows ?? [];
  const committedCount =
    commitResult?.committed_rows ?? preview?.imported_rows ?? 0;
  const duplicateCount =
    commitResult?.duplicate_rows ?? preview?.duplicate_rows ?? 0;
  const conflictCount =
    commitResult?.conflict_rows ?? preview?.conflict_rows ?? 0;
  const errorCount = commitResult?.error_rows ?? preview?.error_rows ?? 0;
  const hasResultErrors = duplicateCount + conflictCount + errorCount > 0;
  const invoiceRows = resultRows.filter((row) => row.invoice_id);
  const receiptRows = resultRows.filter((row) => row.receipt_id);
  const replayedCommitted = !commitResult && preview?.status === "committed";

  useEffect(() => {
    if (replayedCommitted) resultHeading.current?.focus();
  }, [replayedCommitted]);

  return (
    <div className="space-y-4">
      <section aria-labelledby="opening-upload-heading" className={card}>
        <div className="mb-3">
          <h2 id="opening-upload-heading" className="text-lg font-bold">
            Upload and map opening-balance CSV
          </h2>
          <p className={muted + " mt-1"}>
            One file must represent one logical source. Preview classifies rows
            without creating invoices, credits, allocations, or balance changes.
          </p>
        </div>
        <form onSubmit={stage} className="space-y-4">
          <fieldset className="grid gap-3 sm:grid-cols-2" disabled={!!busy}>
            <div className="min-w-0">
              <label
                htmlFor="opening-balance-file"
                className="text-sm font-semibold"
              >
                Opening-balance CSV
              </label>
              <input
                id="opening-balance-file"
                type="file"
                accept=".csv,text/csv"
                className={input}
                onChange={(event) =>
                  void chooseFile(event.target.files?.[0] ?? null)
                }
              />
            </div>
            <div className="min-w-0 rounded-lg bg-[#F8FAFC] p-3 text-xs text-[#53647A]">
              <p className="font-semibold text-[#142337]">Supported row types</p>
              <p className="mt-1">
                <code>opening_receivable</code> creates an internal opening
                invoice. <code>opening_credit</code> creates an unapplied opening
                credit.
              </p>
            </div>
          </fieldset>

          {headers.length > 0 && (
            <fieldset disabled={!!busy}>
              <legend className="mb-1 text-sm font-bold">
                Map CSV columns
              </legend>
              <p className={muted}>
                Map every required field. Assign each CSV column to only one
                field. Original invoice dates are required for opening invoices.
              </p>
              {!mappingValid && (
                <p role="status" className="mt-2 text-sm text-[#A3182D]">
                  {missingRequired.length > 0
                    ? `Map the required fields: ${missingRequired
                        .map(([key]) => key)
                        .join(", ")}.`
                    : "Each CSV column can be assigned to only one field."}
                </p>
              )}
              <div className="mt-3 grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
                {mappingFields.map(([key, label, help]) => (
                  <div key={key} className="min-w-0">
                    <label
                      htmlFor={`opening-mapping-${key}`}
                      className="text-sm font-semibold"
                    >
                      {label}
                    </label>
                    <select
                      id={`opening-mapping-${key}`}
                      className={input}
                      value={mapping[key] ?? ""}
                      aria-describedby={`opening-mapping-help-${key}`}
                      onChange={(event) => {
                        resetReview();
                        setMapping((old) => ({
                          ...old,
                          [key]: event.target.value,
                        }));
                      }}
                    >
                      <option value="">Not mapped</option>
                      {headers.map((header) => (
                        <option key={header} value={header}>
                          {header}
                        </option>
                      ))}
                    </select>
                    <p
                      id={`opening-mapping-help-${key}`}
                      className="mt-1 text-xs text-[#53647A]"
                    >
                      {help}
                    </p>
                  </div>
                ))}
              </div>
            </fieldset>
          )}

          <button
            type="submit"
            className={primary}
            disabled={!file || !mappingValid || !!busy}
          >
            {busy === "preview" ? "Preparing preview..." : "Preview opening balances"}
          </button>
        </form>
      </section>

      {error && (
        <div
          ref={alert}
          tabIndex={-1}
          role="alert"
          className="rounded-lg border border-[#FECACA] bg-[#FEF2F2] p-3 text-sm text-[#A3182D]"
        >
          {error}
          {uncertain && (
            <p className="mt-1 text-xs">
              Do not upload a replacement file. Use the retry button below so
              the original idempotency key is reused.
            </p>
          )}
        </div>
      )}

      {preview && (
        <section
          aria-labelledby="opening-review-heading"
          className={card + " space-y-4"}
        >
          <div>
            <h2
              id="opening-review-heading"
              tabIndex={-1}
              ref={reviewHeading}
              className="text-lg font-bold"
            >
              Classified opening-balance preview
            </h2>
            <p className={muted + " mt-1"}>
              Batch {preview.batch_id} · source {preview.source} · {preview.filename}
            </p>
          </div>

          {preview.replayed && (
            <p
              role="status"
              className="rounded-lg border border-[#FDE68A] bg-[#FEF3C7] p-3 text-sm text-[#854D0E]"
            >
              {preview.status === "committed"
                ? "Identical file replay: this file was already committed. Existing results are shown and no new records were created."
                : "Identical file replay: this file was already previewed. The existing draft batch is shown and no new batch was created."}
            </p>
          )}

          <dl className="grid grid-cols-2 gap-3 rounded-lg bg-[#F5F7FB] p-3 sm:grid-cols-5">
            {[
              ["Total rows", preview.total_rows],
              ["Eligible", preview.eligible_rows],
              ["Invalid", preview.error_rows],
              ["Duplicate", preview.duplicate_rows],
              ["Conflict", preview.conflict_rows],
            ].map(([label, value]) => (
              <div key={String(label)} className="min-w-0">
                <dt className="text-xs text-[#53647A]">{label}</dt>
                <dd className="mt-0.5 text-lg font-bold tabular">{value}</dd>
              </div>
            ))}
          </dl>

          <div className="flex flex-wrap gap-2">
            {hasPreviewErrors && (
              <button
                type="button"
                className={button}
                disabled={!!busy}
                onClick={() => void downloadErrors()}
              >
                {busy === "download"
                  ? "Preparing error CSV..."
                  : "Download error CSV"}
              </button>
            )}
            {preview.status === "preview" && preview.eligible_rows > 0 && (
              <button
                type="button"
                className={primary}
                disabled={!!busy}
                onClick={() =>
                  attempt && !confirming ? void commit() : setConfirming(true)
                }
              >
                {attempt && !confirming ? "Retry original commit" : "Review and commit"}
              </button>
            )}
            {preview.status === "preview" && preview.eligible_rows === 0 && (
              <p className={muted}>No eligible rows can be committed.</p>
            )}
          </div>

          {preview.rows.length > 0 && (
            <>
              <div
                className="hidden overflow-x-auto lg:block"
                tabIndex={0}
                role="region"
                aria-label="Opening-balance preview rows"
              >
                <table className="w-full table-fixed text-left text-sm">
                  <thead className="bg-[#F5F7FB] text-[#53647A]">
                    <tr>
                      <th scope="col" className="w-[6%] p-2">Row</th>
                      <th scope="col" className="w-[15%] p-2">Type</th>
                      <th scope="col" className="w-[14%] p-2">Customer</th>
                      <th scope="col" className="w-[11%] p-2">Effective</th>
                      <th scope="col" className="w-[11%] p-2">Amount</th>
                      <th scope="col" className="w-[15%] p-2">Original dates</th>
                      <th scope="col" className="w-[13%] p-2">Classification</th>
                      <th scope="col" className="p-2">Reasons / source</th>
                    </tr>
                  </thead>
                  <tbody>
                    {preview.rows.map((row) => (
                      <tr
                        key={row.row_index}
                        className="border-b border-[#DDE4EC] align-top"
                      >
                        <th scope="row" className="p-2 font-mono">
                          {row.row_index}
                        </th>
                        <td className="p-2">{rowTypeBadge(row)}</td>
                        <td className="break-words p-2">
                          {row.customer_ref || "Unavailable"}
                        </td>
                        <td className="p-2">{formatDate(row.effective_date)}</td>
                        <td className="break-words p-2 tabular">
                          {row.amount_minor === null
                            ? "Unavailable"
                            : formatInr(row.amount_minor)}
                        </td>
                        <td className="p-2 text-xs">
                          {row.row_type === "opening_receivable" ? (
                            <>
                              <span className="block">
                                Issued {formatDate(row.original_issue_date)}
                              </span>
                              <span className="block">
                                Due {formatDate(row.original_due_date)}
                              </span>
                            </>
                          ) : (
                            "Not applicable"
                          )}
                        </td>
                        <td className="p-2">
                          <StatusBadge
                            variant={statusPresentation[row.status][0]}
                            label={statusPresentation[row.status][1]}
                          />
                        </td>
                        <td className="break-words p-2 text-xs">
                          {row.errors.length > 0 ? (
                            <ul className="list-disc space-y-1 pl-4 text-[#A3182D]">
                              {row.errors.map((reason) => (
                                <li key={reason}>{reason}</li>
                              ))}
                            </ul>
                          ) : (
                            <span className="text-[#53647A]">
                              {row.source_row_reference || "No source row reference"}
                              {row.description ? ` · ${row.description}` : ""}
                            </span>
                          )}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>

              <ul className="space-y-3 lg:hidden">
                {preview.rows.map((row) => (
                  <li
                    key={row.row_index}
                    className="space-y-2 rounded-lg border border-[#DDE4EC] p-3"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <strong className="text-sm">Row {row.row_index}</strong>
                      <StatusBadge
                        variant={statusPresentation[row.status][0]}
                        label={statusPresentation[row.status][1]}
                      />
                    </div>
                    <div className="flex flex-wrap gap-2">
                      {rowTypeBadge(row)}
                    </div>
                    <p className={muted + " break-words"}>
                      {row.customer_ref || "Customer unavailable"} · {" "}
                      {formatDate(row.effective_date)} · {" "}
                      {row.amount_minor === null
                        ? "Amount unavailable"
                        : formatInr(row.amount_minor)}
                    </p>
                    {row.row_type === "opening_receivable" && (
                      <p className={muted}>
                        Issued {formatDate(row.original_issue_date)} · Due {" "}
                        {formatDate(row.original_due_date)}
                      </p>
                    )}
                    {row.errors.length > 0 ? (
                      <ul className="list-disc space-y-1 pl-5 text-sm text-[#A3182D]">
                        {row.errors.map((reason) => (
                          <li key={reason}>{reason}</li>
                        ))}
                      </ul>
                    ) : (
                      <p className="break-words text-sm">
                        {row.source_row_reference || "No source row reference"}
                        {row.description ? ` · ${row.description}` : ""}
                      </p>
                    )}
                  </li>
                ))}
              </ul>
            </>
          )}
        </section>
      )}

      {preview && confirming && preview.status === "preview" && (
        <section aria-labelledby="opening-confirm-heading" className={card + " space-y-3"}>
          <h2 id="opening-confirm-heading" className="text-lg font-bold">
            Confirm opening-balance commit
          </h2>
          <p className={muted}>
            {preview.eligible_rows} eligible rows will be committed for source{" "}
            {preview.source}. Invalid, duplicate, and conflict rows will not be
            committed.
          </p>
          <div className="flex flex-wrap gap-2">
            <button
              type="button"
              className={primary}
              disabled={!!busy}
              onClick={() => void commit()}
            >
              {busy === "commit"
                ? "Committing..."
                : attempt
                  ? "Retry original commit"
                  : "Confirm commit"}
            </button>
            <button
              type="button"
              className={button}
              disabled={!!busy}
              onClick={() => setConfirming(false)}
            >
              Cancel
            </button>
          </div>
          {attempt && !busy && (
            <p role="status" className={muted}>
              An uncertain commit can be retried safely with its original
              idempotency key.
            </p>
          )}
        </section>
      )}

      {(commitResult || replayedCommitted) && preview && (
        <section aria-labelledby="opening-result-heading" className={card + " space-y-4"}>
          <div>
            <h2
              id="opening-result-heading"
              tabIndex={-1}
              ref={resultHeading}
              className="text-lg font-bold"
            >
              {replayedCommitted
                ? "Opening-balance import result"
                : "Opening balances committed"}
            </h2>
            <p className={muted + " mt-1"}>
              Batch {preview.batch_id} · source {preview.source}
            </p>
          </div>

          <p
            role="status"
            className="rounded-lg border border-[#A7E3D3] bg-[#E6F4F2] p-3 text-sm text-[#006B61]"
          >
            {committedCount} committed, {duplicateCount} duplicate, {" "}
            {conflictCount} conflict, {errorCount} invalid. These counts are
            returned by the backend.
          </p>

          {hasResultErrors && (
            <button
              type="button"
              className={button}
              disabled={!!busy}
              onClick={() => void downloadErrors()}
            >
              Download error CSV
            </button>
          )}

          <section aria-labelledby="opening-final-rows-heading" className="space-y-2">
            <h3 id="opening-final-rows-heading" className="font-bold">
              Final row classifications
            </h3>
            <p className={muted}>
              Commit-time duplicate and conflict classifications are included
              here.
            </p>
            {resultRows.length === 0 ? (
              <p className={muted}>No classified rows are available.</p>
            ) : (
              <>
                <div
                  className="hidden overflow-x-auto lg:block"
                  tabIndex={0}
                  role="region"
                  aria-label="Final opening-balance row classifications"
                >
                  <table className="w-full table-fixed text-left text-sm">
                    <thead className="bg-[#F5F7FB] text-[#53647A]">
                      <tr>
                        <th scope="col" className="w-[8%] p-2">Row</th>
                        <th scope="col" className="w-[18%] p-2">Type</th>
                        <th scope="col" className="w-[18%] p-2">Source reference</th>
                        <th scope="col" className="w-[12%] p-2">Effective</th>
                        <th scope="col" className="w-[14%] p-2">Amount</th>
                        <th scope="col" className="w-[14%] p-2">Status</th>
                        <th scope="col" className="p-2">Reasons</th>
                      </tr>
                    </thead>
                    <tbody>
                      {resultRows.map((row) => (
                        <tr key={row.row_index} className="border-b border-[#DDE4EC] align-top">
                          <th scope="row" className="p-2 font-mono">{row.row_index}</th>
                          <td className="p-2">{rowTypeLabel(row)}</td>
                          <td className="break-words p-2">
                            {row.source_row_reference || "Unavailable"}
                          </td>
                          <td className="p-2">{formatDate(row.effective_date)}</td>
                          <td className="tabular p-2">
                            {row.amount_minor === null
                              ? "Unavailable"
                              : formatInr(row.amount_minor)}
                          </td>
                          <td className="p-2">
                            <StatusBadge
                              variant={statusPresentation[row.status][0]}
                              label={statusPresentation[row.status][1]}
                            />
                          </td>
                          <td className="break-words p-2 text-xs">
                            {row.errors.length > 0 ? (
                              <ul className="list-disc space-y-1 pl-4 text-[#A3182D]">
                                {row.errors.map((reason) => (
                                  <li key={reason}>{reason}</li>
                                ))}
                              </ul>
                            ) : (
                              <span className="text-[#53647A]">None</span>
                            )}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
                <ul className="space-y-2 lg:hidden">
                  {resultRows.map((row) => (
                    <li key={row.row_index} className="rounded-lg border border-[#DDE4EC] p-3">
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <strong className="text-sm">Row {row.row_index}</strong>
                        <StatusBadge
                          variant={statusPresentation[row.status][0]}
                          label={statusPresentation[row.status][1]}
                        />
                      </div>
                      <div className="mt-2 flex flex-wrap gap-2">{rowTypeBadge(row)}</div>
                      <p className={muted + " mt-2 break-words"}>
                        {row.source_row_reference || "Source reference unavailable"} · {" "}
                        {formatDate(row.effective_date)} · {" "}
                        {row.amount_minor === null
                          ? "Amount unavailable"
                          : formatInr(row.amount_minor)}
                      </p>
                      {row.errors.length > 0 && (
                        <ul className="list-disc space-y-1 pl-5 text-sm text-[#A3182D]">
                          {row.errors.map((reason) => (
                            <li key={reason}>{reason}</li>
                          ))}
                        </ul>
                      )}
                    </li>
                  ))}
                </ul>
              </>
            )}
          </section>

          <div className="grid gap-4 lg:grid-cols-2">
            <section aria-labelledby="opening-invoice-results-heading">
              <h3 id="opening-invoice-results-heading" className="font-bold">
                Opening invoices ({invoiceRows.length})
              </h3>
              {invoiceRows.length === 0 ? (
                <p className={muted + " mt-1"}>No opening invoices were created.</p>
              ) : (
                <ul className="mt-2 space-y-2">
                  {invoiceRows.map((row) => (
                    <li
                      key={row.row_index}
                      className="rounded-lg border border-[#DDE4EC] p-3"
                    >
                      <Link
                        className="break-words font-semibold text-[#006B61] underline"
                        href={`/invoices/${row.invoice_id}`}
                      >
                        Open opening invoice from row {row.row_index}
                      </Link>
                      <p className={muted + " mt-1 break-words"}>
                        {row.amount_minor === null
                          ? "Amount unavailable"
                          : formatInr(row.amount_minor)}{" "}
                        · effective {formatDate(row.effective_date)}
                      </p>
                    </li>
                  ))}
                </ul>
              )}
            </section>

            <section aria-labelledby="opening-credit-results-heading">
              <h3 id="opening-credit-results-heading" className="font-bold">
                Opening credits ({receiptRows.length})
              </h3>
              {receiptRows.length === 0 ? (
                <p className={muted + " mt-1"}>No opening credits were created.</p>
              ) : (
                <ul className="mt-2 space-y-2">
                  {receiptRows.map((row) => (
                    <li
                      key={row.row_index}
                      className="rounded-lg border border-[#DDE4EC] p-3"
                    >
                      <Link
                        className="break-words font-semibold text-[#006B61] underline"
                        href={`/receipts/${row.receipt_id}`}
                      >
                        Open opening credit from row {row.row_index}
                      </Link>
                      <p className={muted + " mt-1 break-words"}>
                        {row.amount_minor === null
                          ? "Amount unavailable"
                          : formatInr(row.amount_minor)}{" "}
                        · effective {formatDate(row.effective_date)}
                      </p>
                    </li>
                  ))}
                </ul>
              )}
            </section>
          </div>
        </section>
      )}
    </div>
  );
}

export default function OpeningBalanceImportPage() {
  return (
    <AppShell
      title="Opening Balance Import"
      subtitle="Import legacy receivables and credits with classified review"
      actions={
        <Link href="/invoices" className={button}>
          View invoices
        </Link>
      }
    >
      {(ctx) =>
        ["owner", "accountant"].includes(ctx.membership.role) ? (
          <OpeningBalanceImportFlow key={ctx.workspace.id} ctx={ctx} />
        ) : (
          <p role="alert" className={card}>
            An Owner or Accountant can import opening balances. Staff and Auditor
            roles can view already-committed opening records, but they cannot
            import them.
          </p>
        )
      }
    </AppShell>
  );
}
