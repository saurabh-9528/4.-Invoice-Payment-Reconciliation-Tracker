# System Architecture

## 1. Proposed Stack & Evaluation (**Proposed**)

No pre-existing architecture decision was present in the workspace. The proposed stack is **Next.js (App Router) + Tailwind CSS** for the web interface, **FastAPI (Python 3.12+)** for the backend API and domain engine, and **PostgreSQL 16+** as the system of record.

| Criterion | Evaluation of Next.js + FastAPI + PostgreSQL |
|---|---|
| **Workspace Isolation** | FastAPI dependency injection extracts `(user_id, workspace_id, role)` on every authenticated request; PostgreSQL composite foreign keys `(workspace_id, id)` and optional Row-Level Security (RLS) prevent cross-tenant queries at both app and DB layers. |
| **Reliable Financial Writes** | PostgreSQL ACID transactions, `SELECT ... FOR UPDATE` row locks, `CHECK` constraints, and `BIGINT` minor-unit arithmetic guarantee zero race conditions on allocations, matches, and reversals. |
| **Maintainability** | Clear separation between TypeScript UI components and Python financial domain services/Pydantic schemas; strong static typing on both sides. |
| **Operational Cost** | A single modular FastAPI service + Next.js frontend + managed PostgreSQL + S3-compatible object storage runs at low baseline cost without microservice network/orchestration overhead. |

---

## 2. High-Level Architecture & Boundaries

```mermaid
flowchart LR
    User["Business User / Client Portal"] --> Next["Next.js Web App (SSR + SPA)"]
    Next -->|"REST JSON / File Upload (TLS)"| API["FastAPI Modular Monolith"]
    GW["Payment Gateway (Razorpay)"] -->|"HTTPS Webhook (Raw Bytes)"| API
    API -->|"ACID Transactions"| PG["PostgreSQL (Financial Records & Audit)"]
    API -->|"Enqueue Async Jobs"| Queue["Background Worker (ARQ / Redis or DB-backed)"]
    Queue --> PG
    API --> Obj["Object Storage (CSV Uploads, Invoice PDFs)"]
    Queue --> Obj
    Queue -->|"Email / Notifications"| Mail["Transactional Email Provider"]
```

### 2.1 Frontend / Backend Boundaries
- **Next.js (UI Layer):** Owns routing, layout, client-side state, form validation, accessible components, and server-side rendering for non-sensitive shells. **Never** computes authoritative invoice balances, tax totals, or reconciliation state—it renders values returned by FastAPI.
- **FastAPI (Domain & API Layer):** Owns authentication, RBAC, workspace scoping, monetary calculations, state transitions, CSV parsing, matching heuristics, webhook verification, and audit logging.
- **PostgreSQL (Persistence Layer):** Owns canonical state, uniqueness constraints, optimistic version columns, idempotency records, and append-only audit events.

### 2.2 Request Paths & Transactional Boundaries
1. **Synchronous Financial Mutations:** Commands (`POST /invoices/{id}/issue`, `POST /allocations`, `POST /reconciliation/matches`, `POST /reversals`) execute inside a single PostgreSQL transaction:
   - Validate workspace membership & role.
   - Check idempotency key (if present).
   - Acquire row locks (`FOR UPDATE`) on affected invoice(s), receipt(s), and bank transaction(s).
   - Verify period is not `closed` for the effective date.
   - Apply state/balance changes, insert `audit_events` row, and commit.
2. **Asynchronous Background Jobs:**
   - **PDF Generation:** Triggered on invoice issue; renders HTML-to-PDF (e.g., WeasyPrint) and stores in private object storage.
   - **CSV Parsing & Suggestion Refresh:** For large CSVs (`> 500` rows) or post-match candidate re-scoring.
   - **Webhook Processing & Retries:** Webhook HTTP handler verifies raw-body HMAC signature, persists the raw event to `gateway_events` (`status = pending`), returns `200 OK` fast, and enqueues processing.
   - **Reminders & Notifications:** Scheduled daily scan for due/overdue invoices with exponential backoff on email provider failure.

### 2.3 File Storage & Provider Adapters
- **Object Storage (S3-compatible):** Stores uploaded bank CSVs and generated invoice/receipt PDFs in private buckets keyed by `workspaces/{workspace_id}/...`. Access is granted only via short-lived pre-signed URLs or authenticated backend streaming.
- **Provider Adapters:** Gateway logic sits behind a `PaymentGatewayAdapter` interface (`verify_webhook`, `create_payment_link`, `normalize_event`). Initial adapter targets Razorpay; bank CSV ingestion uses a `BankCsvParser` interface supporting configurable column profiles.

---

## 3. Initial Monolith vs. Future Service Extraction (**Proposed**)

- **Initial Application (Phases 1–5):** Keep API, matching engine, PDF renderer, and worker in one repository (`backend/`) sharing domain models and migrations. Workers run as a separate OS process from the same codebase.
- **When to Extract a Service:** Only extract (e.g., dedicated PDF/reporting worker or high-throughput webhook ingestor) if CPU-bound PDF rendering degrades API p95 latency (`> 500 ms`) or webhook bursts exceed single-database connection pools.

---

## 4. Proposed Repository Layout

```text
.
├── README.md
├── docs/                           # Phase 0–5 documentation pack
├── frontend/                       # Next.js + Tailwind CSS application
│   ├── src/
│   │   ├── app/                    # App Router pages (workspace & /portal)
│   │   ├── components/             # Shared UI & finance components
│   │   ├── lib/                    # API client, currency/date formatters
│   │   └── styles/                 # Tailwind & design tokens
│   └── tests/                      # Unit, component, and Playwright E2E/visual tests
├── backend/                        # FastAPI modular monolith
│   ├── app/
│   │   ├── api/                    # Route handlers & dependency injection
│   │   ├── core/                   # Config, security, logging, DB session
│   │   ├── domain/                 # Billing, payments, reconciliation, reporting rules
│   │   ├── adapters/               # Gateway (Razorpay), CSV parsers, email, storage
│   │   ├── models/                 # SQLAlchemy / ORM models
│   │   └── workers/                # Async job handlers (webhooks, PDFs, reminders)
│   ├── alembic/                    # Forward-only PostgreSQL migrations
│   └── tests/                      # Pytest unit, concurrency, and integration tests
└── infra/                          # Docker Compose (dev/test) and deployment manifests
```
