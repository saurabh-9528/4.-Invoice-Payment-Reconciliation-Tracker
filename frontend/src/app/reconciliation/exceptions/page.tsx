"use client";

import Link from "next/link";
import { FormEvent, useEffect, useRef, useState } from "react";
import { AppContextValue, AppShell } from "@/components/AppShell";
import { reviewError, reviewTypes } from "@/components/ReviewCaseFlag";
import { StatusBadge } from "@/components/StatusBadge";
import { api, ApiError, ReviewAssignee, ReviewCase, ReviewCaseDetail } from "@/lib/api";

const field = "mt-1 block w-full rounded-lg border border-[#94A3B8] bg-white p-2 text-sm";
const button = "inline-flex min-h-10 items-center rounded-lg border border-[#DDE4EC] bg-white px-3 text-sm font-semibold disabled:opacity-50";
const primary = "min-h-10 rounded-lg bg-[#006B61] px-3 text-sm font-semibold text-white disabled:bg-[#E2E8F0] disabled:text-[#53647A]";

function label(status: ReviewCase["status"]) {
  return <StatusBadge variant={status === "resolved" ? "success" : "warning"}
    label={status[0].toUpperCase() + status.slice(1)} />;
}

function age(created: string) {
  const days = Math.max(0, Math.floor((Date.now() - new Date(created).getTime()) / 86_400_000));
  return days === 0 ? "Today" : `${days} day${days === 1 ? "" : "s"}`;
}

function Alert({ text, retry }: { text: string; retry?: () => void }) {
  return (
    <div role="alert" className="space-y-2 rounded-lg border border-[#FECACA] bg-[#FEF2F2] p-3 text-sm text-[#A3182D]">
      <p>{text}</p>
      {retry && <button type="button" className={button} onClick={retry}>Refresh review cases</button>}
    </div>
  );
}

function bankUrl(ws: string, id: string) {
  return `/reconciliation?workspace=${ws}&bank=${id}`;
}

function Queue({ ctx }: { ctx: AppContextValue }) {
  const ws = ctx.workspace.id;
  const writer = ["owner", "accountant"].includes(ctx.membership.role);
  const [selected, setSelected] = useState("");
  const [status, setStatus] = useState("active");
  const [type, setType] = useState("");
  const [offset, setOffset] = useState(0);
  const [revision, setRevision] = useState(0);
  const [data, setData] = useState<{ items: ReviewCase[]; next_offset: number | null } | null>(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);
  const opener = useRef<HTMLElement | null>(null);
  const heading = useRef<HTMLHeadingElement>(null);

  useEffect(() => {
    const query = new URLSearchParams(window.location.search);
    if (query.get("workspace") === ws) setSelected(query.get("case") ?? "");
  }, [ws]);

  useEffect(() => {
    const controller = new AbortController();
    const query = new URLSearchParams({ status, offset: String(offset) });
    if (type) query.set("case_type", type);
    setError("");
    setLoading(true);
    api.listReviewCases(ws, query, controller.signal).then(
      (result) => { if (!controller.signal.aborted) setData(result); },
      (failure) => { if (!controller.signal.aborted) setError(reviewError(failure)); },
    ).finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [ws, status, type, offset, revision]);

  function close() {
    setSelected("");
    const url = new URL(window.location.href);
    url.searchParams.delete("case");
    url.searchParams.delete("workspace");
    window.history.replaceState(null, "", url);
    requestAnimationFrame(() => (opener.current?.isConnected ? opener.current : heading.current)?.focus());
  }

  function open(id: string, element: HTMLElement) {
    opener.current = element;
    setSelected(id);
  }

  const rows = data?.items ?? [];
  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-end gap-3">
        <div>
          <label className="text-sm font-semibold" htmlFor="review-status">Status</label>
          <select id="review-status" className={field} value={status} onChange={(event) => { setOffset(0); setStatus(event.target.value); }}>
            <option value="active">Active</option><option value="all">All cases</option>
            <option value="open">Open</option><option value="reopened">Reopened</option><option value="resolved">Resolved</option>
          </select>
        </div>
        <div>
          <label className="text-sm font-semibold" htmlFor="review-type">Case type</label>
          <select id="review-type" className={field} value={type} onChange={(event) => { setOffset(0); setType(event.target.value); }}>
            <option value="">All types</option>
            {Object.entries(reviewTypes).map(([key, value]) => <option key={key} value={key}>{value}</option>)}
          </select>
        </div>
        <button type="button" className={button} disabled={loading} onClick={() => setRevision((value) => value + 1)}>Refresh</button>
      </div>
      <section aria-labelledby="review-list-heading" className="space-y-3 rounded-xl border border-[#DDE4EC] bg-white p-4">
        <h2 id="review-list-heading" ref={heading} tabIndex={-1} className="text-lg font-bold">Review cases</h2>
        {!writer && <p className="text-sm text-[#53647A]">Read-only access.</p>}
        {error && <Alert text={error} retry={() => setRevision((value) => value + 1)} />}
        {loading && <p role="status" className="text-sm text-[#53647A]">Loading review cases...</p>}
        {!loading && !error && rows.length === 0 && <p className="text-sm text-[#53647A]">No cases match these filters.</p>}
        {!error && !loading && rows.length > 0 && (
          <>
            <table className="hidden w-full table-fixed text-left text-sm lg:table">
              <thead className="bg-[#F5F7FB] text-[#53647A]">
                <tr><th className="w-5/12 p-3" scope="col">Case and reason</th><th scope="col" className="p-3">Status</th>
                  <th scope="col" className="p-3">Assignee</th><th scope="col" className="p-3">Age</th><th scope="col" className="p-3">Bank credit</th></tr>
              </thead>
              <tbody>
                {rows.map((row) => (
                  <tr key={row.id} className="border-b border-[#DDE4EC]">
                    <td className="break-words p-3">
                      <button type="button" className="text-left font-semibold text-[#006B61] underline"
                        onClick={(event) => open(row.id, event.currentTarget)}>{reviewTypes[row.case_type]}</button>
                      <p className="mt-1 text-[#53647A]">{row.reason}</p>
                    </td>
                    <td className="p-3">{label(row.status)}</td><td className="break-words p-3">{row.assignee_name ?? "Unassigned"}</td>
                    <td className="p-3">{age(row.created_at)}</td>
                    <td className="p-3"><Link href={bankUrl(ws, row.bank_transaction_id)}
                      className="break-words font-semibold text-[#006B61] underline">{row.bank_description}</Link></td>
                  </tr>
                ))}
              </tbody>
            </table>
            <ul className="space-y-3 lg:hidden">
              {rows.map((row) => (
                <li key={row.id} className="space-y-2 rounded-lg border border-[#DDE4EC] p-3 text-sm">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <button type="button" className="min-h-10 font-semibold text-[#006B61] underline"
                      onClick={(event) => open(row.id, event.currentTarget)}>{reviewTypes[row.case_type]}</button>
                    {label(row.status)}
                  </div>
                  <p className="break-words">{row.reason}</p>
                  <p className="break-words text-[#53647A]">{row.assignee_name ?? "Unassigned"} &middot; {age(row.created_at)}</p>
                  <Link href={bankUrl(ws, row.bank_transaction_id)} className="break-words font-semibold text-[#006B61] underline">{row.bank_description}</Link>
                </li>
              ))}
            </ul>
          </>
        )}
        {!error && !loading && (offset > 0 || data?.next_offset != null) && (
          <div className="flex gap-2">
            <button type="button" className={button} disabled={offset === 0} onClick={() => setOffset(Math.max(0, offset - 25))}>Previous</button>
            <button type="button" className={button} disabled={data?.next_offset == null} onClick={() => setOffset(data?.next_offset ?? offset)}>Next</button>
          </div>
        )}
      </section>
      {selected && <CaseDrawer key={selected} ws={ws} id={selected} writer={writer} close={close}
        refreshQueue={() => setRevision((value) => value + 1)} />}
    </div>
  );
}

function CaseDrawer({ ws, id, writer, close, refreshQueue }: {
  ws: string; id: string; writer: boolean; close: () => void; refreshQueue: () => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const busy = useRef(false);
  const [current, setCurrent] = useState<ReviewCaseDetail | null>(null);
  const [assignees, setAssignees] = useState<ReviewAssignee[]>([]);
  const [assigneeError, setAssigneeError] = useState("");
  const [assignee, setAssignee] = useState("");
  const [action, setAction] = useState<"assign" | "resolve" | "reopen">("assign");
  const [reason, setReason] = useState("");
  const [revision, setRevision] = useState(0);
  const [loading, setLoading] = useState(true);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const [feedback, setFeedback] = useState("");
  const [conflict, setConflict] = useState(false);

  useEffect(() => { dialog.current?.showModal(); }, []);

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setError("");
    api.getReviewCase(ws, id, controller.signal).then(
      (record) => {
        if (controller.signal.aborted) return;
        setCurrent(record);
        setAssignee(record.assigned_to ?? "");
        setAction(record.status === "resolved" ? "reopen" : "assign");
      },
      (failure) => {
        if (!controller.signal.aborted) {
          setCurrent(null);
          setError(reviewError(failure));
        }
      },
    ).finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [ws, id, revision]);

  useEffect(() => {
    if (!writer) return;
    const controller = new AbortController();
    setAssigneeError("");
    api.listReviewAssignees(ws, controller.signal).then(
      (rows) => { if (!controller.signal.aborted) setAssignees(rows); },
      (failure) => { if (!controller.signal.aborted) setAssigneeError(reviewError(failure)); },
    );
    return () => controller.abort();
  }, [ws, writer, revision]);

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (!writer || !current || busy.current || loading || !reason.trim()) return;
    busy.current = true;
    setPending(true);
    setFeedback("");
    setConflict(false);
    try {
      await api.changeReviewCase(ws, id, action, {
        reason: reason.trim(), expected_version: current.version,
        ...(action === "assign" ? { assigned_to: assignee || null } : {}),
      });
      setReason("");
      setFeedback(action === "assign" ? "Assignment saved." : action === "resolve" ? "Case resolved." : "Case reopened.");
      setLoading(true);
      setRevision((value) => value + 1);
      refreshQueue();
    } catch (failure) {
      setError(reviewError(failure));
      setConflict(failure instanceof ApiError && failure.status === 409);
    } finally {
      busy.current = false;
      setPending(false);
    }
  }

  function refresh() {
    setReason("");
    setConflict(false);
    setRevision((value) => value + 1);
    refreshQueue();
  }

  return (
    <dialog ref={dialog} aria-labelledby="case-title" onCancel={(event) => { event.preventDefault(); if (!pending) close(); }}
      className="fixed inset-y-0 right-0 left-auto m-0 h-dvh max-h-none w-full max-w-none overflow-y-auto overscroll-contain bg-white text-[#142337] shadow-xl backdrop:bg-[#102138]/55 sm:max-w-lg">
      <div className="space-y-4 p-4 sm:p-6">
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[#DDE4EC] pb-3">
          <h2 id="case-title" className="text-xl font-bold">Review case</h2>
          <button type="button" className={button} disabled={pending} onClick={close} autoFocus>Close review case</button>
        </div>
        {loading && <p role="status" className="text-sm">Loading review case...</p>}
        {feedback && <p role="status" className="rounded-lg bg-[#E6F4F2] p-3 text-sm text-[#006B61]">{feedback}</p>}
        {error && <Alert text={error} retry={refresh} />}
        {current && (
          <>
            <div className="space-y-2 rounded-lg bg-[#F5F7FB] p-3">
              <div className="flex flex-wrap justify-between gap-2">
                <h3 className="font-bold">{reviewTypes[current.case_type]}</h3>{label(current.status)}
              </div>
              <p className="whitespace-pre-wrap break-words text-sm">{current.reason}</p>
              <p className="break-words text-sm text-[#53647A]">Assignee {current.assignee_name ?? "Unassigned"} &middot; {age(current.created_at)}</p>
              <Link href={bankUrl(ws, current.bank_transaction_id)} className="break-words text-sm font-semibold text-[#006B61] underline">
                Back to bank transaction ? {current.bank_description}
              </Link>
            </div>
            {writer && (
              <form className="space-y-3" onSubmit={submit}>
                <h3 className="font-bold">Case action</h3>
                {current.status !== "resolved" && (
                  <div>
                    <label className="text-sm font-semibold" htmlFor="review-action">Action</label>
                    <select id="review-action" className={field} value={action} disabled={pending || loading || conflict}
                      onChange={(event) => { setReason(""); setAction(event.target.value as "assign" | "resolve"); }}>
                      <option value="assign">Assign</option><option value="resolve">Resolve</option>
                    </select>
                  </div>
                )}
                {action === "assign" && (
                  <>
                    {assigneeError && <Alert text={assigneeError} retry={refresh} />}
                    <div>
                      <label className="text-sm font-semibold" htmlFor="review-assignee">Assignee</label>
                      <select id="review-assignee" className={field} value={assignee} disabled={pending || loading || conflict || !!assigneeError}
                        onChange={(event) => setAssignee(event.target.value)}>
                        <option value="">Unassigned</option>
                        {current.assigned_to && !assignees.some((row) => row.id === current.assigned_to) && (
                          <option value={current.assigned_to}>{current.assignee_name ?? "Current assignee"} (unavailable)</option>
                        )}
                        {assignees.map((row) => <option key={row.id} value={row.id}>{row.name} &middot; {row.role}</option>)}
                      </select>
                    </div>
                  </>
                )}
                <label className="block text-sm font-semibold">{action === "resolve" ? "Resolution note" : action === "reopen" ? "Reopen reason" : "Assignment reason"}
                  <textarea className={field} value={reason} disabled={pending || loading || conflict} required maxLength={2000}
                    onChange={(event) => setReason(event.target.value)} />
                </label>
                <button type="submit" className={primary}
                  disabled={pending || loading || conflict || !reason.trim() ||
                    (action === "assign" && ((assignee || null) === current.assigned_to || !!assigneeError))}>
                  {pending ? "Saving..." : action === "assign" ? "Save assignment" : action === "resolve" ? "Resolve case" : "Reopen case"}
                </button>
              </form>
            )}
            <section aria-labelledby="history-heading" className="space-y-2 border-t border-[#DDE4EC] pt-3">
              <h3 id="history-heading" className="font-bold">Decision history</h3>
              <ol className="space-y-2">
                {current.history.map((event) => (
                  <li key={event.id} className="space-y-1 rounded-lg border border-[#DDE4EC] p-3 text-sm">
                    <p className="font-semibold capitalize">{event.action.replace("review_case.", "")}</p>
                    <p className="break-words text-[#53647A]">{event.actor_name ?? "Former member"} &middot; {new Date(event.created_at).toLocaleString("en-IN")}</p>
                    <p className="whitespace-pre-wrap break-words">{event.changes.reason}</p>
                  </li>
                ))}
              </ol>
            </section>
          </>
        )}
      </div>
    </dialog>
  );
}

export default function ExceptionsPage() {
  return <AppShell title="Review Queue" subtitle="Assign and track bank transaction review cases"
    actions={<Link href="/reconciliation" className={button}>Reconciliation Workbench</Link>}>
    {(ctx) => <Queue key={ctx.workspace.id} ctx={ctx} />}
  </AppShell>;
}
