# Documentation Index

Welcome to the Phase 0 documentation pack for the **Invoice & Payment Reconciliation Tracker**. This pack is written so any developer or coding agent can implement, test, and operate the system without prior context.

## Deliverables & Suggested Reading Order

| Order | Document | Purpose | Owns Decisions For |
|---|---|---|---|
| 1 | [01-product-requirements.md](./01-product-requirements.md) | Problem, personas, journeys, scope, RBAC, `FR`/`NFR` requirements | Scope, release boundaries, permissions, performance targets |
| 2 | [02-workflows-and-financial-rules.md](./02-workflows-and-financial-rules.md) | Glossary, state machines, formulas, invariants, worked examples | Domain vocabulary, balance math, deduplication, period close |
| 3 | [03-system-architecture.md](./03-system-architecture.md) | Stack evaluation, boundaries, workers, storage, repo layout | Tech stack, monolith vs. service boundaries, directory layout |
| 4 | [04-data-model-and-erd.md](./04-data-model-and-erd.md) | Mermaid ERD, data dictionary, indexes, DB vs. service rules | Database schema, isolation constraints, migration strategy |
| 5 | [05-api-and-integrations.md](./05-api-and-integrations.md) | REST endpoints, idempotency, CSV contract, Razorpay adapter | API contracts, CSV format, webhook verification & recovery |
| 6 | [06-ui-ux-and-design-system.md](./06-ui-ux-and-design-system.md) | Design tokens, 11 screen specs, states, WCAG 2.2 AA, mockup briefs | Visual system, responsive layouts, accessibility criteria |
| 7 | [07-security-privacy-and-audit.md](./07-security-privacy-and-audit.md) | Isolation, portal tokens, signed URLs, threat model, audit log | Security controls, log redaction, audit event schema |
| 8 | [08-testing-and-acceptance.md](./08-testing-and-acceptance.md) | Test pyramid, requirement traceability, 13 acceptance scenarios | Release gates, synthetic QA fixtures, concurrency/E2E checks |
| 9 | [09-deployment-and-operations.md](./09-deployment-and-operations.md) | Environments, env vars, migrations, monitoring, PITR backups | Deployment order, rollback, backup/restore, incident recovery |
| 10 | [10-roadmap-and-release-gates.md](./10-roadmap-and-release-gates.md) | Phases 0–5, dependencies, gates, portfolio demo script | Phase sequencing, entry/exit criteria |
| 11 | [11-decisions-and-sources.md](./11-decisions-and-sources.md) | Missing baseline log, `DEC-01`–`DEC-14`, Phase 2 closure status, verified external sources | Decision status tracking (`Established` / `Proposed` / `Open`) |
| 12 | [12-phase-2-reconciliation-readiness.md](./12-phase-2-reconciliation-readiness.md) | Phase 2 readiness verdict, scope comparison, ordered task plan, void guard, CSV duplicate rules, T2.10 closure record and evidence | Phase 2 **VERIFIED — CLOSED (2026-12-12)**; live `as_of` aging (`DEC-13`), frozen snapshots deferred (`DEC-14`) |
| 13 | [13-phase-3-customer-operations-readiness.md](./13-phase-3-customer-operations-readiness.md) | Customer operations scope, ordered tasks, dependencies and acceptance checks | Founder decisions and T3.1 authorization template. Phase 3 implementation pending. |
| 14 | [14-phase-4-sandbox-chargeback-proposal.md](./14-phase-4-sandbox-chargeback-proposal.md) | Smallest `DEC-08` sandbox chargeback slice proposal: schema gaps, compensating debit, balance/status formulas, lifecycle, caps, replay, lock order, period guards, focused tests | **Proposal only — not authorized / not implemented**; approval required before implementation. |
