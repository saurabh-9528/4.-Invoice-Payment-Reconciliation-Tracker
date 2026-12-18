# Security, Privacy, and Audit Design

## 1. Authentication, Authorization & Workspace Isolation (**Proposed** / **Established**)

- **Authentication (**Established** for Release 1 · `DEC-11`):** Browser-only `HttpOnly`, `SameSite=Lax`, `Secure` (required in production) session cookies backed by a server-side `sessions` table storing only the SHA-256 digest of an opaque random session ID, expiry, and revocation timestamp. Bearer token auth is disabled for workspace routes. State-changing requests (`POST`, `PATCH`, `PUT`, `DELETE`) enforce an explicit trusted-origin (`Origin`/`Referer`) CSRF check.
- **Password Hashing & Deployment Checklist:** Passwords currently use stdlib `hashlib.scrypt` (`hmac.compare_digest`, zero native dependencies). Evaluating/upgrading to `Argon2id` (`argon2-cffi`) and enabling IP/email login rate limiting remain on the deployment checklist.
- **Workspace Isolation (**Established**):** Every authenticated API request resolves `workspace_id` and verifies an active `memberships` row for `user_id`. All SQL queries include `WHERE workspace_id = :workspace_id`, backed by composite foreign keys `(workspace_id, id)` in PostgreSQL so cross-workspace linking is structurally impossible.
- **RBAC Enforcement:** Enforced at the FastAPI dependency layer per the [Role Permissions Matrix](./01-product-requirements.md#5-role-permissions-matrix).
- **Client Portal Access:** Uses a 256-bit cryptographically random token stored as a SHA-256 hash (`portal_token_hash`) on `invoices`, scoped strictly to that single invoice's read/pay/PDF actions with optional expiration and revocation on `void`.

---

## 2. File Storage, Uploads, Webhooks & Logging

- **Private Document Links:** Invoice PDFs and uploaded bank CSVs reside in private S3-compatible storage. Downloads are served via authenticated backend streams or 60-second pre-signed URLs—never public bucket URLs.
- **Upload Validation:** CSV uploads enforce max file size (`10 MB`), MIME/UTF-8 text validation, formula-injection neutralization on exported CSVs (prefixing leading `=`, `+`, `-`, `@` with `'`), and virus/extension checks.
- **Webhook Verification (**Established**):** Gateway webhooks verify `X-Razorpay-Signature` using `HMAC-SHA256` over the **unparsed raw request body bytes** and constant-time comparison (`hmac.compare_digest`). Replay/duplicate events are dropped via `(provider, provider_event_id)` uniqueness.
- **Secret Handling & Redacted Logs:** Secrets live in environment/secret manager, never in Git or client bundles. Structured JSON logs redact `Authorization`, cookies, webhook secrets, bank account numbers, customer emails/phones, and portal tokens.
- **Export Permissions:** Only `Owner`, `Accountant`, and `Auditor` (with explicit `can_export` grant) may export workspace reports or audit logs; every export emits an `audit_events` entry.

---

## 3. Immutable Audit Trail (**Established**)

Every financial mutation (`invoice.issued`, `invoice.voided`, `credit_note.issued`, `receipt.created`, `allocation.created`, `allocation.reversed`, `match.confirmed`, `match.reversed`, `period.closed`, `period.reopened`, `report.exported`) writes an append-only `audit_events` row containing `workspace_id`, `actor_id`, `actor_role`, `action`, `resource_type`, `resource_id`, `payload` (including mandatory `reason` for reversals/voids/reopens), and `created_at`.

---

## 4. Compact Threat Model

| Asset | Threat / Risk | Proposed Control | Verification Evidence |
|---|---|---|---|
| **Tenant Financial Data** | Cross-workspace IDOR (accessing another business's invoice/CSV) | Mandatory `workspace_id` membership check + composite FKs | Cross-workspace integration test (`403`/`404`) |
| **Webhook Endpoint** | Forged `payment.captured` webhook marking unpaid invoice `paid` | Raw-body `HMAC-SHA256` verification + `hmac.compare_digest` | Unit & integration tests with tampered body/signature |
| **Invoice Balances** | Concurrent match/allocation causing double-spend or over-allocation | `SELECT ... FOR UPDATE` + version check + `Idempotency-Key` | Concurrent `pytest` race-condition test (`409` on loser) |
| **CSV Exports** | CSV formula injection when opened in Excel | Sanitize cells starting with `=`, `+`, `-`, `@` on export | Unit test on CSV exporter |
| **Portal Links & PDFs** | Enumeration or unauthorized download of private invoices | 256-bit hashed tokens + private S3 bucket + short-lived URLs | Security test with invalid/revoked token |

---

## 5. Unresolved Compliance & Retention Questions (**Open**)

- **Statutory Retention Duration (**Open — Unverified**):** Any specific retention period (e.g., 8 years) is **unverified** against official Indian tax/corporate statutes for the exact records and circumstances covered by this product. Legal/CA review is required before implementing automated purge/archival rules (`DEC-09`). From a security design standpoint, `audit_events` and immutable financial records remain append-only.
- **PII Encryption at Rest:** Whether customer PAN/GSTIN or bank CSV raw files require application-level envelope encryption in addition to cloud KMS disk encryption (Phase 5).
