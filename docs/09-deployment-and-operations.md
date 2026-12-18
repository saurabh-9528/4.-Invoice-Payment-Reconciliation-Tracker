# Deployment and Operations Plan

**Environment Verification Note:** No cloud infrastructure, CI/CD pipelines, or live databases have been provisioned in Phase 0. All specifications below are **Proposed** design assumptions pending Phase 5 verification.

---

## 1. Environments

| Environment | Purpose | Database & Gateway Mode |
|---|---|---|
| **Development** | Local feature work & unit tests | Local PostgreSQL 16+/19 (`invoice_tracker`, role `invoice_app`) + FastAPI `uvicorn` (`http://localhost:8000`) + Next.js (`http://localhost:3000`). |

### 1.1 Reproducible Local Setup & Start Commands (Phase 1)
- **Origins & Auth:** Backend `TRUSTED_ORIGINS` defaults to `http://localhost:3000,http://127.0.0.1:3000`; Frontend `NEXT_PUBLIC_API_BASE_URL` defaults to `http://localhost:8000` using `HttpOnly` `SameSite=Lax` cookies (`credentials: "include"`).
- **Backend Setup & Start:**
  ```powershell
  python -m venv backend\.venv
  backend\.venv\Scripts\python.exe -m pip install -r backend\requirements.txt
  cd backend; .\.venv\Scripts\python.exe -m alembic upgrade head
  .\.venv\Scripts\python.exe -m app.seed_demo   # optional synthetic demo fixture (Acme Design Studio)
  .\.venv\Scripts\python.exe -m uvicorn app.main:app --host localhost --port 8000
  ```
- **Frontend Setup, Build & Start (Windows `&`-Path Workaround):**
  Because the repository folder name contains `&`, `npm run build` / `next.cmd` fails on Windows (`'Payment' is not recognized`). Invoke Next.js directly via Node while preserving the folder:
  ```powershell
  cd frontend
  npm ci
  node node_modules/next/dist/bin/next build
  node node_modules/next/dist/bin/next start -H localhost -p 3000
  ```
| **Test (CI)** | Automated `pytest` + Playwright E2E | Ephemeral PostgreSQL container per CI run; mocked gateway/email adapters. |
| **Staging** | Pre-release QA, visual review, webhook soak tests | Managed PostgreSQL + Object Storage + HTTPS endpoint; Razorpay Test Mode. |
| **Production** | Live customer workspaces | Managed PostgreSQL (PITR enabled) + Private S3 + HTTPS; Razorpay Live Mode. |

---

## 2. Environment Variables (By Purpose — No Secrets)

- **Database & Queue:** `DATABASE_URL`, `REDIS_URL`
- **Auth & Crypto:** `SESSION_SECRET_KEY`, `PORTAL_TOKEN_PEPPER`
- **Object Storage:** `S3_BUCKET`, `S3_REGION`, `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY`
- **Payment Gateway:** `RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET`, `RAZORPAY_WEBHOOK_SECRET`
- **Email & Observability:** `SMTP_OR_EMAIL_API_KEY`, `SENTRY_DSN`, `LOG_LEVEL`

---

## 3. Deployment Order, Migrations & Rollback (**Proposed**)

1. **Deployment Order:** Run forward-only `alembic upgrade head` (expand phase) -> deploy Backend API & Background Workers -> deploy Next.js Frontend -> run smoke checks (`/healthz`, `/readyz`).
2. **Migration Safety:** Schema changes follow expand-and-contract so old application pods can run safely during rolling deployment.
3. **Rollback:** Roll back application containers to the previous immutable image tag. Never run destructive `alembic downgrade` on production financial tables; fix forward if a schema issue occurs.

---

## 4. Health Checks, Workers & Monitoring

- **Health Endpoints:** `GET /healthz` (process liveness) and `GET /readyz` (verifies PostgreSQL `SELECT 1` + worker queue connectivity).
- **Worker Operations:** Background worker processes PDF generation, CSV parsing, webhook ingestion, and email reminders. Failed jobs retry with exponential backoff (up to 5 attempts) before moving to a dead-letter state (`gateway_events.status = 'failed'`).
- **Logs & Alerts:** Structured JSON logs (with PII/secrets redacted) shipped to centralized logging. Alert on: `5xx` rate `> 1%`, webhook signature failure spikes, dead-lettered `gateway_events > 0`, or DB connection pool saturation.

---

## 5. Backups, Restore Verification & Incident Recovery

- **Backups:** Automated daily PostgreSQL snapshots + continuous WAL archiving (target RPO `<= 1 hour`, RTO `<= 4 hours`). Object storage versioning enabled for CSVs and PDFs.
- **Restore Verification:** Monthly automated restore drill to an isolated staging DB followed by balance invariant checks (`QA-11`).
- **Webhook & Reconciliation Recovery:** Operators can replay failed/out-of-order `gateway_events` via an admin recovery command or reconcile against Razorpay's Settlements API if webhooks were missed during downtime.

---

## 6. Production Readiness Checklist

- [ ] Managed PostgreSQL PITR and restore drill (`QA-11`) verified.
- [ ] All secrets stored in managed secret store; zero secrets in repo/logs.
- [ ] Razorpay Live webhook signature verification tested on staging/prod-like HTTPS.
- [ ] Rate limiting, CORS, TLS, and private S3 bucket policies verified.
- [ ] All Phase 1–5 release gates passed in CI and Staging.
