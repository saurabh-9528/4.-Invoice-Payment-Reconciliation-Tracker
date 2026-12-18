export const API_BASE =
  process.env.NEXT_PUBLIC_API_BASE_URL || "http://localhost:8000";

export class ApiError extends Error {
  status: number;
  caseId?: string;
  code?: string;
  constructor(status: number, message: string, caseId?: string, code?: string) {
    super(message);
    this.status = status;
    this.caseId = caseId;
    this.code = code;
  }
}

async function requestResponse(path: string, init: RequestInit = {}): Promise<Response> {
  const res = await fetch(`${API_BASE}${path}`, {
    ...init,
    credentials: "include",
    headers: {
      ...(init.body && !(init.body instanceof FormData) ? { "Content-Type": "application/json" } : {}),
      ...(init.headers || {}),
    },
  });

  if (!res.ok) {
    let msg = `Request failed (${res.status})`;
    let caseId: string | undefined;
    let code: string | undefined;
    try {
      const data = await res.json();
      code = data?.detail?.code;
      if (typeof data?.detail === "string") msg = data.detail;
      else if (data?.detail?.code === "ACTIVE_REVIEW_CASE") {
        msg = "This bank transaction already has an active review case.";
        caseId = data.detail.case_id;
      } else if (typeof data?.detail?.message === "string") {
        msg = data.detail.message;
      } else if (Array.isArray(data?.detail)) {
        msg = data.detail.map((d: { msg?: string }) => d.msg || "Validation error").join("; ");
      }
    } catch {
      // ignore non-JSON error body
    }
    throw new ApiError(res.status, msg, caseId, code);
  }
  return res;
}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  return (await requestResponse(path, init)).json() as Promise<T>;
}

export interface UserSummary {
  id: string;
  email: string;
  full_name: string;
  is_active: boolean;
}

export interface MembershipSummary {
  workspace_id: string;
  role: "owner" | "accountant" | "staff" | "auditor";
  status: string;
  can_issue_invoice: boolean;
  can_refund: boolean;
  can_export: boolean;
}

export interface MeResponse {
  user: UserSummary;
  memberships: MembershipSummary[];
}

export interface WorkspaceOut {
  id: string;
  name: string;
  base_currency: string;
  timezone: string;
  invoice_prefix: string;
  is_gst_registered: boolean;
}

export interface CustomerOut {
  id: string;
  workspace_id: string;
  name: string;
  email: string | null;
  phone: string | null;
  gstin: string | null;
  billing_address: Record<string, unknown> | null;
  is_archived: boolean;
}

export interface InvoiceLineOut {
  id: string;
  line_order: number;
  description: string;
  quantity_milli: number;
  unit_price_minor: number;
  tax_rate_bps: number;
  tax_amount_minor: number;
  line_total_minor: number;
}

export interface CreditNoteOut {
  id: string;
  credit_note_number: string;
  issue_date: string;
  amount_minor: number;
  reason: string;
  status: string;
}

export interface InvoiceOut {
  id: string;
  workspace_id: string;
  customer_id: string;
  invoice_number: string | null;
  financial_year: string | null;
  lifecycle_status: "draft" | "issued" | "void";
  payment_status: "unpaid" | "partial" | "paid";
  overdue_status: "not_applicable" | "not_overdue" | "overdue";
  issue_date: string | null;
  due_date: string | null;
  currency_code: string;
  subtotal_minor: number;
  tax_total_minor: number;
  total_minor: number;
  credit_notes_applied_minor: number;
  active_allocated_minor: number;
  outstanding_minor: number;
  supplier_snapshot: Record<string, unknown> | null;
  customer_snapshot: Record<string, unknown> | null;
  void_reason: string | null;
  voided_at: string | null;
  version: number;
  lines: InvoiceLineOut[];
  credit_notes: CreditNoteOut[];
  /** DEC-06: opening receivables count toward outstanding/aging but not new invoiced revenue. */
  is_opening_balance: boolean;
  /** DEC-06: the financial date from which an opening receivable becomes visible. */
  opening_balance_effective_date: string | null;
}

export interface PortalInvoiceOut {
  invoice_id: string;
  invoice_number: string | null;
  financial_year: string | null;
  lifecycle_status: string;
  payment_status: string;
  issue_date: string | null;
  due_date: string | null;
  currency_code: string;
  total_minor: number;
  outstanding_minor: number;
  credit_notes_applied_minor: number;
  pdf_url: string;
}

export interface PortalPaymentOut {
  payment_id: string;
  invoice_id: string;
  provider: string;
  status: string;
  amount_minor: number;
  currency_code: string;
  replayed: boolean;
}

export type InviteRole = "accountant" | "staff" | "auditor";
export type InvitationStatus = "pending" | "accepted" | "revoked" | "expired";

export interface InvitationOut {
  id: string;
  workspace_id: string;
  email: string;
  role: string;
  status: InvitationStatus;
  expires_at: string;
  accepted_at: string | null;
  revoked_at: string | null;
  created_at: string;
}

export interface InvitationCreateOut extends InvitationOut {
  invite_token: string;
}

export interface InvitationAcceptOut {
  workspace_id: string;
  membership_id: string;
  role: string;
  status: string;
  can_issue_invoice: boolean;
  can_refund: boolean;
  can_export: boolean;
}

export interface AgingReportOut {
  workspace_id: string;
  as_of: string;
  currency_code: string;
  total_outstanding_minor: number;
  buckets: {
    current: number;
    days_1_30: number;
    days_31_60: number;
    days_61_90: number;
    days_90_plus: number;
  };
  items: Array<{
    invoice_id: string;
    invoice_number: string | null;
    customer_id: string;
    issue_date: string;
    due_date: string;
    days_past_due: number;
    bucket: string;
    total_minor: number;
    credit_notes_applied_minor: number;
    outstanding_minor: number;
  }>;
}

export interface BankTransaction {
  bank_transaction_id: string;
  txn_date: string;
  direction: "credit" | "debit";
  amount_minor: number;
  matched_minor: number;
  remaining_minor: number;
  reconciliation_status: "unmatched" | "suggested" | "partially_matched" | "matched" | "exception" | "ignored";
  duplicate_review_status: string;
  external_txn_ref: string | null;
  raw_description: string;
  version: number;
}

export interface BankDetail extends BankTransaction {
  active_matches: Array<{ id: string; version: number }>;
  reversed_matches: Array<{ id: string; version: number }>;
}

export interface InvoiceCandidate {
  invoice_id: string;
  invoice_number: string | null;
  invoice_version: number;
  customer_name: string | null;
  outstanding_minor: number;
  evidence: string[];
}

export interface BankSuggestions {
  review_needed: boolean;
  candidates: InvoiceCandidate[];
}

export interface ReconciliationMatch {
  match_id: string;
  target_type: "receipt" | "payout";
  target_id: string;
  status: string;
  receipt_provenance: "created" | "linked" | null;
  matched_amount_minor: number;
  confirmed_at: string;
  version: number;
  reversed_at: string | null;
  reversal_reason: string | null;
  allocations: Array<{ id: string; invoice_id: string; amount_minor: number; status: string }>;
}

export interface ReconciliationReceipt {
  id: string;
  customer_id: string;
  source_type: "manual" | "bank_direct" | "gateway" | "opening_balance" | string;
  receipt_date: string;
  reference: string | null;
  status: string;
  currency_code: string;
  amount_minor: number;
  version: number;
  bank_transaction_id: string | null;
  payment_available_minor: number;
  bank_coverage_remaining_minor: number;
}

export interface ConfirmReconciliation {
  bank_transaction_id: string;
  expected_bank_txn_version: number;
  allocations: Array<{ invoice_id: string; amount_minor: number; expected_invoice_version: number }>;
  existing_receipt_id?: string;
  expected_receipt_version?: number;
  matched_amount_minor?: number;
}

export type ReviewType = "duplicate" | "ambiguous" | "missing_reference" | "amount_difference";
export type ReviewStatus = "open" | "reopened" | "resolved";
export interface ReviewCase {
  id: string;
  bank_transaction_id: string;
  bank_description: string;
  case_type: ReviewType;
  status: ReviewStatus;
  reason: string;
  assigned_to: string | null;
  assignee_name: string | null;
  resolution_note: string | null;
  created_at: string;
  updated_at: string;
  resolved_at: string | null;
  version: number;
}
export interface ReviewCaseDetail extends ReviewCase {
  history: Array<{
    id: string;
    action: string;
    actor_name: string | null;
    actor_role: string | null;
    created_at: string;
    changes: { reason: string };
  }>;
}
export interface ReviewAssignee { id: string; name: string; role: string }

export interface ReverseBankMatch {
  reason: string;
  expected_version: number;
  expected_bank_txn_version: number;
  expected_receipt_version: number;
  expected_invoice_versions: Record<string, number>;
}

export interface FinancialPeriod {
  period_ym: string;
  status: "open" | "closed" | "reopened";
  closed_at: string | null;
  reopened_at: string | null;
  reopen_reason: string | null;
  history: Array<{
    id: string;
    action: string;
    actor_name: string | null;
    actor_role: string | null;
    created_at: string;
    reason: string | null;
    severity: string | null;
  }>;
}

export interface ImportBankAccount {
  id: string;
  account_name: string;
  bank_name: string | null;
  masked_account_no: string | null;
}
export interface ImportRow {
  row_index: number;
  txn_date: string | null;
  direction: "credit" | "debit" | null;
  amount_minor: number | null;
  reference: string | null;
  raw_description: string;
  duplicate_of: string | null;
  error_reason?: string;
}
export interface ImportPreview {
  batch_id: string;
  total_rows: number;
  replayed?: boolean;
  valid_rows: ImportRow[];
  invalid_rows: ImportRow[];
  confirmed_duplicates: ImportRow[];
  possible_duplicates: ImportRow[];
}
export interface ImportCommit {
  batch_id: string;
  accepted: number;
  skipped: number;
  rejected: number;
  imported_credits?: Array<{ id: string; description: string; amount_minor: number }>;
}
export type ImportDecision = { row_index: number; decision: "keep" | "skip" };

export type OpeningBalanceRowStatus =
  | "eligible"
  | "invalid"
  | "duplicate"
  | "conflict"
  | "committed";

/** The backend preserves unsupported raw row_type values on invalid rows. */
export type OpeningBalanceRowType = string;

export interface OpeningBalanceImportRow {
  row_index: number;
  status: OpeningBalanceRowStatus;
  source: string;
  source_row_reference: string | null;
  row_type: OpeningBalanceRowType | null;
  customer_ref: string | null;
  customer_id: string | null;
  effective_date: string | null;
  amount_minor: number | null;
  amount_inr: string | null;
  original_issue_date: string | null;
  original_due_date: string | null;
  original_invoice_number: string | null;
  description: string | null;
  errors: string[];
  invoice_id: string | null;
  receipt_id: string | null;
}

export interface OpeningBalanceImportBatch {
  batch_id: string;
  status: "preview" | "committed" | "failed" | string;
  source: string;
  filename: string;
  file_sha256: string;
  uploaded_by: string;
  created_at: string;
  updated_at: string;
  total_rows: number;
  eligible_rows: number;
  imported_rows: number;
  duplicate_rows: number;
  conflict_rows: number;
  error_rows: number;
  header: string[];
  column_mapping: Record<string, string>;
  rows: OpeningBalanceImportRow[];
  replayed: boolean;
}

export interface OpeningBalanceCommitRow {
  row_index: number;
  status: OpeningBalanceRowStatus;
  row_type: OpeningBalanceRowType | null;
  source_row_reference: string | null;
  customer_id: string | null;
  effective_date: string | null;
  amount_minor: number | null;
  invoice_id: string | null;
  receipt_id: string | null;
  errors: string[];
}

export interface OpeningBalanceCommitResult {
  batch_id: string;
  status: "committed" | string;
  source: string;
  total_rows: number;
  committed_rows: number;
  duplicate_rows: number;
  conflict_rows: number;
  error_rows: number;
  invoice_ids: string[];
  receipt_ids: string[];
  rows: OpeningBalanceCommitRow[];
  replayed: boolean;
}

export interface ReconciliationReportOut {
  collection: Record<string, number>;
  reconciliation: Record<string, number>;
  unmatched_bank_credits: Array<{ bank_transaction_id: string; txn_date: string; remaining_minor: number }>;
  unmatched_payouts: Array<{ payout_id: string; settlement_date: string; net_minor: number }>;
}

export interface CustomerStatementOut {
  summary: { opening_balance_minor: number; closing_balance_minor: number };
  receivable_movements: Array<{ entry_id: string; entry_date: string; description: string; receivable_delta_minor: number; running_balance_minor: number }>;
  receipts_summary: { unapplied_closing_minor: number };
  receipts: Array<{ receipt_id: string; receipt_date: string; amount_minor: number; unapplied_minor: number }>;
}

function reportPath(wsId: string, report: string, filters: Record<string, string | undefined>) {
  const query = new URLSearchParams();
  for (const [name, value] of Object.entries(filters)) {
    if (value) query.set(name, value);
  }
  return `/v1/workspaces/${encodeURIComponent(wsId)}/reports/${report}${query.size ? `?${query}` : ""}`;
}

export const api = {
  previewOpeningBalanceImport: (
    ws: string,
    file: File,
    mapping: Record<string, string>,
  ) => {
    const body = new FormData();
    body.append("file", file);
    body.append("column_mapping", JSON.stringify(mapping));
    return request<OpeningBalanceImportBatch>(
      `/v1/workspaces/${ws}/opening-balance-imports`,
      { method: "POST", body },
    );
  },
  getOpeningBalanceImport: (ws: string, batch: string) =>
    request<OpeningBalanceImportBatch>(
      `/v1/workspaces/${ws}/opening-balance-imports/${batch}`,
      { cache: "no-store" },
    ),
  commitOpeningBalanceImport: (ws: string, batch: string, key: string) =>
    request<OpeningBalanceCommitResult>(
      `/v1/workspaces/${ws}/opening-balance-imports/${batch}/commit`,
      { method: "POST", headers: { "Idempotency-Key": key } },
    ),
  downloadOpeningBalanceErrors: async (ws: string, batch: string) =>
    (await requestResponse(
      `/v1/workspaces/${ws}/opening-balance-imports/${batch}/error-csv`,
    )).blob(),
  importBankAccounts: (ws: string, signal: AbortSignal) =>
    request<ImportBankAccount[]>(`/v1/workspaces/${ws}/imports/bank-accounts`, { signal, cache: "no-store" }),
  previewBankImport: (ws: string, file: File, account: string, mapping: Record<string, string>) => {
    const body = new FormData();
    body.append("file", file);
    body.append("bank_account_id", account);
    body.append("column_mapping", JSON.stringify(mapping));
    return request<ImportPreview>(`/v1/workspaces/${ws}/imports`, { method: "POST", body });
  },
  commitBankImport: (ws: string, batch: string, key: string, decisions: ImportDecision[]) =>
    request<ImportCommit>(`/v1/workspaces/${ws}/imports/${batch}/commit`, {
      method: "POST", headers: { "Idempotency-Key": key },
      body: JSON.stringify({ duplicate_decisions: decisions }),
    }),
  downloadImportErrors: async (ws: string, batch: string) =>
    (await requestResponse(`/v1/workspaces/${ws}/imports/${batch}/error-csv`)).blob(),
  getPeriod: (ws: string, month: string, signal?: AbortSignal) =>
    request<FinancialPeriod>(`/v1/workspaces/${ws}/periods/${month}`, { cache: "no-store", signal }),
  closePeriod: (ws: string, month: string) =>
    request<FinancialPeriod>(`/v1/workspaces/${ws}/periods/${month}/close`, { method: "POST" }),
  reopenPeriod: (ws: string, month: string, reason: string) =>
    request<FinancialPeriod>(`/v1/workspaces/${ws}/periods/${month}/reopen`, {
      method: "POST", body: JSON.stringify({ reason }),
    }),
  reverseBankMatch: (ws: string, id: string, key: string, body: ReverseBankMatch) =>
    request<{ match_id: string; status: "reversed" }>(`/v1/workspaces/${ws}/reconciliations/${id}/reverse`, {
      method: "POST", headers: { "Idempotency-Key": key }, body: JSON.stringify(body),
    }),
  createReviewCase: (ws: string, bank: string, body: { case_type: ReviewType; reason: string }) =>
    request<ReviewCase>(`/v1/workspaces/${ws}/bank-transactions/${bank}/exception`, {
      method: "POST", body: JSON.stringify(body),
    }),
  listReviewCases: (ws: string, query: URLSearchParams, signal: AbortSignal) =>
    request<{ items: ReviewCase[]; next_offset: number | null }>(
      `/v1/workspaces/${ws}/review-cases?${query}`, { signal, cache: "no-store" },
    ),
  getReviewCase: (ws: string, id: string, signal?: AbortSignal) =>
    request<ReviewCaseDetail>(`/v1/workspaces/${ws}/review-cases/${id}`, { signal, cache: "no-store" }),
  listReviewAssignees: (ws: string, signal: AbortSignal) =>
    request<ReviewAssignee[]>(`/v1/workspaces/${ws}/review-cases/assignees`, { signal, cache: "no-store" }),
  changeReviewCase: (ws: string, id: string, action: "assign" | "resolve" | "reopen",
    body: { reason: string; expected_version: number; assigned_to?: string | null }) =>
    request<ReviewCase>(`/v1/workspaces/${ws}/review-cases/${id}/${action}`, {
      method: "POST", body: JSON.stringify(body),
    }),
  listBankTransactions: (wsId: string, offset = 0, signal?: AbortSignal) =>
    request<{ items: BankTransaction[]; next_offset: number | null }>(
      `/v1/workspaces/${wsId}/bank-transactions?direction=credit&limit=25&offset=${offset}`,
      { signal, cache: "no-store" }
    ),
  getBankTransaction: (wsId: string, id: string, signal?: AbortSignal) =>
    request<BankDetail>(`/v1/workspaces/${wsId}/bank-transactions/${id}`, { signal, cache: "no-store" }),
  getBankSuggestions: (wsId: string, id: string, signal?: AbortSignal) =>
    request<BankSuggestions>(`/v1/workspaces/${wsId}/bank-transactions/${id}/suggestions`, { signal, cache: "no-store" }),
  getReconciliationMatch: (wsId: string, id: string, signal?: AbortSignal) =>
    request<ReconciliationMatch>(`/v1/workspaces/${wsId}/reconciliations/${id}`, { signal, cache: "no-store" }),
  listReconciliationReceipts: (wsId: string, signal?: AbortSignal) =>
    request<ReconciliationReceipt[]>(`/v1/workspaces/${wsId}/receipts`, { signal, cache: "no-store" }),
  getReconciliationReceipt: (wsId: string, id: string, signal?: AbortSignal) =>
    request<ReconciliationReceipt>(`/v1/workspaces/${wsId}/receipts/${id}`, { signal, cache: "no-store" }),
  confirmReconciliation: (wsId: string, key: string, payload: ConfirmReconciliation) =>
    request<{ match_id: string }>(`/v1/workspaces/${wsId}/reconciliations`, {
      method: "POST",
      headers: { "Idempotency-Key": key },
      body: JSON.stringify(payload),
    }),
  login: (email: string, password: string) =>
    request<{ user: UserSummary }>("/v1/auth/login", {
      method: "POST",
      body: JSON.stringify({ email, password }),
    }),
  logout: () => request<{ status: string }>("/v1/auth/logout", { method: "POST" }),
  me: () => request<MeResponse>("/v1/auth/me"),
  getWorkspace: (wsId: string) => request<WorkspaceOut>(`/v1/workspaces/${wsId}`),
  listCustomers: (wsId: string, q = "", includeArchived = false) => {
    const params = new URLSearchParams();
    if (q) params.set("q", q);
    if (includeArchived) params.set("include_archived", "true");
    const qs = params.toString();
    return request<CustomerOut[]>(`/v1/workspaces/${wsId}/customers${qs ? `?${qs}` : ""}`);
  },
  createCustomer: (wsId: string, payload: { name: string; email?: string; phone?: string }) =>
    request<CustomerOut>(`/v1/workspaces/${wsId}/customers`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  updateCustomer: (
    wsId: string,
    custId: string,
    payload: { name?: string; email?: string; phone?: string }
  ) =>
    request<CustomerOut>(`/v1/workspaces/${wsId}/customers/${custId}`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    }),
  archiveCustomer: (wsId: string, custId: string) =>
    request<CustomerOut>(`/v1/workspaces/${wsId}/customers/${custId}/archive`, {
      method: "POST",
    }),
  listInvoices: (wsId: string, lifecycleStatus?: string) => {
    const qs = lifecycleStatus ? `?lifecycle_status=${encodeURIComponent(lifecycleStatus)}` : "";
    return request<InvoiceOut[]>(`/v1/workspaces/${wsId}/invoices${qs}`);
  },
  getInvoice: (wsId: string, invId: string) =>
    request<InvoiceOut>(`/v1/workspaces/${wsId}/invoices/${invId}`),
  createDraft: (
    wsId: string,
    payload: {
      customer_id: string;
      issue_date?: string | null;
      due_date?: string | null;
      lines: Array<{ description: string; quantity_milli: number; unit_price_minor: number }>;
    }
  ) =>
    request<InvoiceOut>(`/v1/workspaces/${wsId}/invoices`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  updateDraft: (
    wsId: string,
    invId: string,
    payload: {
      customer_id?: string;
      issue_date?: string | null;
      due_date?: string | null;
      lines?: Array<{ description: string; quantity_milli: number; unit_price_minor: number }>;
    }
  ) =>
    request<InvoiceOut>(`/v1/workspaces/${wsId}/invoices/${invId}`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    }),
  issueInvoice: (wsId: string, invId: string) =>
    request<InvoiceOut>(`/v1/workspaces/${wsId}/invoices/${invId}/issue`, {
      method: "POST",
    }),
  voidInvoice: (wsId: string, invId: string, reason: string) =>
    request<InvoiceOut>(`/v1/workspaces/${wsId}/invoices/${invId}/void`, {
      method: "POST",
      body: JSON.stringify({ reason }),
    }),
  createCreditNote: (
    wsId: string,
    invId: string,
    payload: { issue_date: string; amount_minor: number; reason: string }
  ) =>
    request<CreditNoteOut>(`/v1/workspaces/${wsId}/invoices/${invId}/credit-notes`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  getAging: (wsId: string, asOf?: string, customerId?: string) =>
    request<AgingReportOut>(reportPath(wsId, "aging", { as_of: asOf, customer_id: customerId })),
  getReconciliationReport: (wsId: string, fromDate: string, toDate: string) =>
    request<ReconciliationReportOut>(reportPath(wsId, "reconciliation", { from_date: fromDate, to_date: toDate })),
  getCustomerStatement: (wsId: string, customerId: string, fromDate: string, toDate: string) =>
    request<CustomerStatementOut>(reportPath(wsId, `customer-statements/${encodeURIComponent(customerId)}`, { from_date: fromDate, to_date: toDate })),
  exportAging: async (wsId: string, asOf: string, customerId?: string) =>
    (await requestResponse(reportPath(wsId, "aging/export.csv", { as_of: asOf, customer_id: customerId }))).blob(),
  exportReconciliation: async (wsId: string, fromDate: string, toDate: string) =>
    (await requestResponse(reportPath(wsId, "reconciliation/export.csv", { from_date: fromDate, to_date: toDate }))).blob(),
  exportCustomerStatement: async (wsId: string, customerId: string, fromDate: string, toDate: string) =>
    (await requestResponse(reportPath(wsId, `customer-statements/${encodeURIComponent(customerId)}/export.csv`, { from_date: fromDate, to_date: toDate }))).blob(),
  invoicePdfUrl: (wsId: string, invId: string) =>
    `${API_BASE}/v1/workspaces/${wsId}/invoices/${invId}/pdf`,

  // Portal API (token-based, no staff session)
  getPortalInvoice: (token: string) =>
    request<PortalInvoiceOut>(`/v1/portal/invoices/${token}`, {
      cache: "no-store",
    }),
  getPortalInvoicePdf: (token: string) =>
    requestResponse(`/v1/portal/invoices/${token}/pdf`, {
      cache: "no-store",
    }),
  getPortalInvoiceReceipt: (token: string) =>
    requestResponse(`/v1/portal/invoices/${token}/receipt`, {
      cache: "no-store",
    }),
  payPortalInvoice: (token: string) =>
    request<PortalPaymentOut>(`/v1/portal/invoices/${token}/pay`, {
      method: "POST",
      cache: "no-store",
    }),

  // Team invitations API (T3.13-A existing-account slice)
  listInvitations: (wsId: string) =>
    request<InvitationOut[]>(`/v1/workspaces/${wsId}/invitations`, {
      cache: "no-store",
    }),
  createInvitation: (wsId: string, payload: { email: string; role: InviteRole }) =>
    request<InvitationCreateOut>(`/v1/workspaces/${wsId}/invitations`, {
      method: "POST",
      body: JSON.stringify(payload),
      cache: "no-store",
    }),
  revokeInvitation: (wsId: string, invitationId: string) =>
    request<InvitationOut>(`/v1/workspaces/${wsId}/invitations/${invitationId}`, {
      method: "DELETE",
      cache: "no-store",
    }),
  acceptInvitation: (token: string) =>
    request<InvitationAcceptOut>("/v1/invitations/accept", {
      method: "POST",
      body: JSON.stringify({ token }),
      cache: "no-store",
    }),
  listRecurringTemplates: (wsId: string) =>
    request<RecurringTemplateOut[]>(`/v1/workspaces/${wsId}/recurring-templates`, {
      cache: "no-store",
    }),
  createRecurringTemplate: (wsId: string, payload: RecurringTemplateCreate) =>
    request<RecurringTemplateOut>(`/v1/workspaces/${wsId}/recurring-templates`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
};

export type RecurringInterval = "daily" | "weekly" | "monthly" | "quarterly" | "yearly";

export interface RecurringTemplateLineInput {
  description: string;
  quantity_milli: number;
  unit_price_minor: number;
  tax_rate_bps?: number;
}

export interface RecurringTemplateCreate {
  customer_id: string;
  template_name: string;
  description?: string | null;
  interval: RecurringInterval;
  interval_count: number;
  initial_scheduled_date: string;
  lines: RecurringTemplateLineInput[];
}

export interface RecurringTemplateLineOut {
  id: string;
  line_order: number;
  description: string;
  quantity_milli: number;
  unit_price_minor: number;
  tax_rate_bps: number | null;
  is_active: boolean;
}

export interface RecurringTemplateOut {
  id: string;
  workspace_id: string;
  customer_id: string | null;
  template_name: string | null;
  description: string | null;
  interval: string;
  interval_count: number;
  next_run_date: string | null;
  anchor_day: number | null;
  lines: RecurringTemplateLineOut[];
  created_at: string;
  updated_at: string;
}
