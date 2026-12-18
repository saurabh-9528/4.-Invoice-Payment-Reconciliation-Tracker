"use client";

import Link from "next/link";
import { FormEvent, useEffect, useRef, useState } from "react";
import { AppContextValue, AppShell } from "@/components/AppShell";
import { StatusBadge } from "@/components/StatusBadge";
import { api, ApiError, ImportBankAccount, ImportCommit, ImportDecision, ImportPreview, ImportRow } from "@/lib/api";
import { formatDate, formatInr } from "@/lib/format";

const card = "min-w-0 rounded-xl border border-[#DDE4EC] bg-white p-4 sm:p-5";
const input = "mt-1 block min-w-0 w-full rounded-lg border border-[#94A3B8] bg-white p-2 text-sm";
const button = "inline-flex min-h-10 items-center rounded-lg border border-[#DDE4EC] bg-white px-3 text-sm font-semibold disabled:opacity-50";
const primary = "min-h-10 rounded-lg bg-[#006B61] px-4 text-sm font-semibold text-white disabled:bg-[#E2E8F0] disabled:text-[#53647A]";
const muted = "text-sm text-[#53647A]";
const columns = [
  ["txn_date", "Transaction date"],
  ["description", "Description"],
  ["amount", "Signed amount"],
  ["credit", "Credit amount"],
  ["debit", "Debit amount"],
  ["reference", "Reference / UTR"],
  ["running_balance", "Running balance"],
] as const;
const aliases: Record<string, string[]> = {
  txn_date: ["txn_date", "transaction_date", "date", "value_date"],
  description: ["description", "narration", "particulars", "transaction_description"],
  amount: ["amount", "amount_inr", "transaction_amount"],
  credit: ["credit", "credit_inr", "deposit", "credit_amount"],
  debit: ["debit", "debit_inr", "withdrawal", "debit_amount"],
  reference: ["reference", "reference_no", "utr", "transaction_reference"],
  running_balance: ["running_balance", "balance", "balance_inr"],
};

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
  if (names.length < 2 || names.some((name) => !name) || new Set(names).size !== names.length) {
    throw new Error("The CSV needs a header with distinct, nonempty column names.");
  }
  return names;
}

function errorText(error: unknown) {
  if (error instanceof ApiError && [401, 403].includes(error.status)) return "Access denied for this workspace.";
  return error instanceof Error ? error.message : "The request failed.";
}

type RowKind = "valid" | "possible" | "confirmed" | "invalid";
type PreviewRow = ImportRow & { kind: RowKind };
const classifications = {
  valid: ["success", "Valid"],
  possible: ["warning", "Possible duplicate"],
  confirmed: ["neutral", "Confirmed duplicate"],
  invalid: ["error", "Invalid"],
} as const;

function ImportFlow({ ctx }: { ctx: AppContextValue }) {
  const ws = ctx.workspace.id;
  const [accounts, setAccounts] = useState<ImportBankAccount[] | null>(null);
  const [account, setAccount] = useState("");
  const [file, setFile] = useState<File | null>(null);
  const [headers, setHeaders] = useState<string[]>([]);
  const [mapping, setMapping] = useState<Record<string, string>>({});
  const [preview, setPreview] = useState<ImportPreview | null>(null);
  const [decisions, setDecisions] = useState<Record<number, ImportDecision["decision"]>>({});
  const [committed, setCommitted] = useState<ImportCommit | null>(null);
  const [attempt, setAttempt] = useState<{ key: string; decisions: ImportDecision[] } | null>(null);
  const [busy, setBusy] = useState<"preview" | "commit" | "download" | null>(null);
  const [error, setError] = useState("");
  const [accountError, setAccountError] = useState("");
  const [accountRevision, setAccountRevision] = useState(0);
  const run = useRef(false);
  const fileRevision = useRef(0);
  const reviewHeading = useRef<HTMLHeadingElement>(null);
  const committedHeading = useRef<HTMLHeadingElement>(null);
  const alert = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const controller = new AbortController();
    setAccountError("");
    api.importBankAccounts(ws, controller.signal).then(
      (rows) => { if (!controller.signal.aborted) setAccounts(rows); },
      (failure) => { if (!controller.signal.aborted) setAccountError(errorText(failure)); },
    );
    return () => controller.abort();
  }, [ws, accountRevision]);
  useEffect(() => { if (preview) reviewHeading.current?.focus(); }, [preview]);
  useEffect(() => { if (committed) committedHeading.current?.focus(); }, [committed]);
  useEffect(() => { if (error) alert.current?.focus(); }, [error]);

  function resetReview() {
    setPreview(null);
    setDecisions({});
    setCommitted(null);
    setError("");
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
      setHeaders(columnsInFile);
      setMapping(Object.fromEntries(columns.flatMap(([key]) => {
        const match = columnsInFile.find((name) => aliases[key].includes(name.toLowerCase().replace(/\s+/g, "_")));
        return match ? [[key, match]] : [];
      })));
      setFile(next);
    } catch (failure) {
      if (revision === fileRevision.current) setError(errorText(failure));
    }
  }

  const splitAmounts = !!(mapping.credit || mapping.debit);
  const mappingValid = !!(mapping.txn_date && mapping.description) && (!!mapping.amount !== splitAmounts) &&
    new Set(Object.values(mapping).filter(Boolean)).size === Object.values(mapping).filter(Boolean).length;

  async function stage(event: FormEvent) {
    event.preventDefault();
    if (run.current || attempt || !file || !account || !mappingValid) return;
    run.current = true;
    setBusy("preview");
    resetReview();
    try {
      setPreview(await api.previewBankImport(ws, file, account,
        Object.fromEntries(Object.entries(mapping).filter(([, value]) => value))));
    } catch (failure) {
      setError(errorText(failure));
    } finally {
      setBusy(null);
      run.current = false;
    }
  }

  const waitingDecisions = preview?.possible_duplicates.filter((row) => !decisions[row.row_index]).length ?? 0;
  const willImport = (preview?.valid_rows.length ?? 0) + Object.values(decisions).filter((decision) => decision === "keep").length;
  const willSkip = (preview?.confirmed_duplicates.length ?? 0) + Object.values(decisions).filter((decision) => decision === "skip").length;

  async function commit() {
    if (run.current || !preview || preview.replayed || committed || waitingDecisions) return;
    run.current = true;
    const outgoing = attempt ?? {
      key: crypto.randomUUID(),
      decisions: Object.entries(decisions).map(([row, decision]) => ({ row_index: Number(row), decision })),
    };
    setBusy("commit");
    setError("");
    try {
      setCommitted(await api.commitBankImport(ws, preview.batch_id, outgoing.key, outgoing.decisions));
      setAttempt(null);
    } catch (failure) {
      if (!(failure instanceof ApiError) || failure.status >= 500) {
        setAttempt(outgoing);
        setError("The commit outcome is uncertain. Retry the original commit to check the result.");
      } else {
        setAttempt(null);
        setError(errorText(failure));
      }
    } finally {
      setBusy(null);
      run.current = false;
    }
  }

  async function download() {
    if (run.current || !preview) return;
    run.current = true;
    setBusy("download");
    setError("");
    try {
      const url = URL.createObjectURL(await api.downloadImportErrors(ws, preview.batch_id));
      const link = document.createElement("a");
      link.href = url;
      link.download = `import-${preview.batch_id}-errors.csv`;
      link.click();
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (failure) {
      setError(errorText(failure));
    } finally {
      setBusy(null);
      run.current = false;
    }
  }

  const rows: PreviewRow[] = preview ? [
    ...preview.valid_rows.map((row): PreviewRow => ({ ...row, kind: "valid" })),
    ...preview.possible_duplicates.map((row): PreviewRow => ({ ...row, kind: "possible" })),
    ...preview.confirmed_duplicates.map((row): PreviewRow => ({ ...row, kind: "confirmed" })),
    ...preview.invalid_rows.map((row): PreviewRow => ({ ...row, kind: "invalid" })),
  ].sort((a, b) => a.row_index - b.row_index) : [];

  function rowAction(row: PreviewRow, id: string) {
    if (row.kind === "possible" && !committed) {
      return (
        <div>
          <label htmlFor={id} className="text-sm font-semibold">Row {row.row_index + 1} decision</label>
          <select id={id} className={input} value={decisions[row.row_index] ?? ""} disabled={!!busy || !!attempt}
            onChange={(event) => {
              const decision = event.target.value as ImportDecision["decision"] | "";
              setDecisions((previous) => {
                const next = { ...previous };
                if (decision) next[row.row_index] = decision;
                else delete next[row.row_index];
                return next;
              });
            }}>
            <option value="">Choose</option><option value="keep">Keep as new</option><option value="skip">Skip as duplicate</option>
          </select>
        </div>
      );
    }
    return <span className={muted}>{row.kind === "valid" ? (committed ? "Imported" : "Will import") :
      row.kind === "invalid" ? "Excluded" : row.kind === "confirmed" || decisions[row.row_index] !== "keep" ? "Skipped" : "Imported"}</span>;
  }

  function description(row: PreviewRow) {
    return (
      <div className="min-w-0 break-words">
        <p className="font-semibold">{row.raw_description || "Missing description"}</p>
        {row.reference && <p className={muted}>{row.reference}</p>}
        {row.error_reason && <p className="text-sm text-[#A3182D]">{row.error_reason}</p>}
        {row.kind === "possible" && <p className={muted}>Overlapping transaction. Check the source before keeping it.</p>}
      </div>
    );
  }

  return (
    <div className="space-y-4">
      <section aria-labelledby="upload-heading" className={card}>
        <h2 id="upload-heading" className="mb-3 text-lg font-bold">Statement and column mapping</h2>
        {accountError && <p role="alert" className="mb-2 text-sm text-[#A3182D]">{accountError} <button type="button" className={button} onClick={() => setAccountRevision((value) => value + 1)}>Retry accounts</button></p>}
        {!accounts && !accountError && <p role="status" className={muted}>Loading bank accounts...</p>}
        {accounts?.length === 0 && <p className={muted}>No bank accounts are configured for this workspace.</p>}
        {accounts && accounts.length > 0 && (
          <form onSubmit={stage} className="space-y-4">
            <fieldset className="grid gap-3 sm:grid-cols-2" disabled={!!busy || !!attempt}>
              <div className="min-w-0">
                <label className="text-sm font-semibold" htmlFor="import-account">Bank account</label>
                <select id="import-account" className={input} value={account} onChange={(event) => { resetReview(); setAccount(event.target.value); }} required>
                  <option value="">Select bank account</option>
                  {accounts.map((row) => <option key={row.id} value={row.id}>{[row.account_name, row.bank_name, row.masked_account_no].filter(Boolean).join(" / ")}</option>)}
                </select>
              </div>
              <div className="min-w-0">
                <label className="text-sm font-semibold" htmlFor="statement-file">Statement CSV</label>
                <input id="statement-file" type="file" accept=".csv,text/csv" className={input}
                  onChange={(event) => void chooseFile(event.target.files?.[0] ?? null)} />
              </div>
            </fieldset>
            {headers.length > 0 && (
              <fieldset disabled={!!busy || !!attempt}>
                <legend className="mb-1 text-sm font-bold">Map statement columns</legend>
                <p className={muted}>Map date and description, then choose a signed amount or separate credit and debit columns. Assign each column once.</p>
                <div className="mt-2 grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
                  {columns.map(([key, label]) => (
                    <div key={key} className="min-w-0">
                      <label className="text-sm font-semibold" htmlFor={"mapping-" + key}>{label}</label>
                      <select id={"mapping-" + key} className={input} value={mapping[key] ?? ""}
                        onChange={(event) => { resetReview(); setMapping((old) => ({ ...old, [key]: event.target.value })); }}>
                        <option value="">Not mapped</option>
                        {headers.map((header) => <option key={header} value={header}>{header}</option>)}
                      </select>
                    </div>
                  ))}
                </div>
              </fieldset>
            )}
            <button type="submit" className={primary} disabled={!account || !file || !mappingValid || !!busy || !!attempt}>{busy === "preview" ? "Preparing preview..." : "Preview statement"}</button>
          </form>
        )}
      </section>
      {error && <div ref={alert} tabIndex={-1} role="alert" className="rounded-lg bg-[#FEF2F2] p-3 text-sm text-[#A3182D]">{error}</div>}
      {preview && (
        <section aria-labelledby="review-import-heading" className={card + " space-y-4"}>
          <h2 id="review-import-heading" tabIndex={-1} ref={reviewHeading} className="text-lg font-bold">Row-level preview and duplicate decisions</h2>
          {preview.replayed && <p role="status" className="rounded-lg bg-[#FEF3C7] p-3 text-sm text-[#854D0E]">Identical file already imported. No rows were added.</p>}
          {!preview.replayed && !committed && (
            <p role="status" className="rounded-lg bg-[#E6F4F2] p-3 text-sm text-[#006B61]">
              {willImport} to import, {willSkip} to skip, {preview.invalid_rows.length} invalid, {waitingDecisions} awaiting review.
            </p>
          )}
          <div className="flex flex-wrap gap-2">
            {preview.invalid_rows.length > 0 && <button type="button" className={button} disabled={!!busy} onClick={() => void download()}>Download error CSV</button>}
            {!preview.replayed && !committed && (
              <button type="button" className={primary} disabled={!!busy || waitingDecisions > 0}
                onClick={() => void commit()}>{busy === "commit" ? "Committing..." : attempt ? "Retry original commit" : "Commit statement"}</button>
            )}
          </div>
          {rows.length === 0 && <p className={muted}>No statement rows to review.</p>}
          {rows.length > 0 && (
            <>
              <table className="hidden w-full table-fixed text-left text-sm lg:table">
                <thead className="bg-[#F5F7FB] text-[#53647A]">
                  <tr><th scope="col" className="w-[7%] p-2">Row</th><th scope="col" className="w-[12%] p-2">Date</th><th scope="col" className="w-[29%] p-2">Description / reference</th>
                    <th scope="col" className="w-[14%] p-2">Amount</th><th scope="col" className="w-[19%] p-2">Classification</th><th scope="col" className="p-2">Action</th></tr>
                </thead>
                <tbody>
                  {rows.map((row) => (
                    <tr key={row.row_index} className="border-b border-[#DDE4EC] align-top">
                      <th scope="row" className="p-2 font-mono">{row.row_index + 1}</th>
                      <td className="p-2">{formatDate(row.txn_date)}</td>
                      <td className="p-2">{description(row)}</td>
                      <td className="break-words p-2">{row.amount_minor === null ? "Unavailable" : formatInr(row.direction === "debit" ? -row.amount_minor : row.amount_minor)}</td>
                      <td className="p-2"><StatusBadge variant={classifications[row.kind][0]} label={classifications[row.kind][1]} /></td>
                      <td className="p-2">{rowAction(row, "desktop-decision-" + row.row_index)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
              <ul className="space-y-3 lg:hidden">
                {rows.map((row) => (
                  <li key={row.row_index} className="space-y-2 rounded-lg border border-[#DDE4EC] p-3">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <strong className="text-sm">Row {row.row_index + 1}</strong>
                      <StatusBadge variant={classifications[row.kind][0]} label={classifications[row.kind][1]} />
                    </div>
                    <p className={muted}>{formatDate(row.txn_date)}{row.amount_minor !== null ? " / " + formatInr(row.direction === "debit" ? -row.amount_minor : row.amount_minor) : ""}</p>
                    {description(row)}
                    {rowAction(row, "mobile-decision-" + row.row_index)}
                  </li>
                ))}
              </ul>
            </>
          )}
        </section>
      )}
      {committed && (
        <section aria-labelledby="import-complete" className={card + " space-y-3"}>
          <h2 id="import-complete" ref={committedHeading} tabIndex={-1} className="text-lg font-bold">Statement committed</h2>
          <p className={muted}>{committed.accepted} imported, {committed.skipped} skipped, {committed.rejected} rejected.</p>
          {committed.imported_credits?.length ? (
            <ul className="space-y-2">
              {committed.imported_credits.map((credit) => (
                <li key={credit.id}>
                  <Link className="break-words text-sm font-semibold text-[#006B61] underline"
                    href={`/reconciliation?workspace=${ws}&bank=${credit.id}`}>
                    Open {credit.description} &middot; {formatInr(credit.amount_minor)}
                  </Link>
                </li>
              ))}
            </ul>
          ) : <Link href="/reconciliation" className={button}>Open Workbench</Link>}
        </section>
      )}
    </div>
  );
}

export default function BankImportPage() {
  return (
    <AppShell title="Bank CSV Import Review" actions={<Link href="/reconciliation" className={button}>Reconciliation Workbench</Link>}>
      {(ctx) => ["owner", "accountant"].includes(ctx.membership.role)
        ? <ImportFlow key={ctx.workspace.id} ctx={ctx} />
        : <p role="alert" className={card}>An Owner or Accountant can import bank statements.</p>}
    </AppShell>
  );
}
