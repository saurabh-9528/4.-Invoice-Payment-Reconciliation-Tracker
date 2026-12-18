from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.auth import router as auth_router
from app.api.bank_transactions import router as bank_transactions_router
from app.api.customers import router as customers_router
from app.api.delivery_jobs import router as delivery_jobs_router
from app.api.imports import router as imports_router
from app.api.invitations import (
    invitations_accept_router,
    workspace_invitations_router,
)
from app.api.invoices import router as invoices_router
from app.api.opening_balance_imports import router as opening_balance_imports_router
from app.api.payouts import router as payouts_router
from app.api.periods import router as periods_router
from app.api.portal import router as portal_router
from app.api.quotes import router as quotes_router
from app.api.receipts import router as receipts_router
from app.api.reconciliations import router as reconciliations_router
from app.api.recurring_templates import router as recurring_templates_router
from app.api.review_cases import router as review_cases_router
from app.api.reports import router as reports_router
from app.api.sandbox_payments import router as sandbox_payments_router
from app.api.workspaces import router as workspaces_router
from app.core.config import settings

app = FastAPI(
    title=settings.app_name,
    version=settings.app_version,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=list(settings.trusted_origin_set),
    allow_credentials=True,
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "X-Requested-With", "Idempotency-Key"],
)

app.include_router(auth_router)
app.include_router(workspaces_router)
app.include_router(workspace_invitations_router)
app.include_router(invitations_accept_router)
app.include_router(customers_router)
app.include_router(delivery_jobs_router)
app.include_router(invoices_router)
app.include_router(portal_router)
app.include_router(quotes_router)
app.include_router(receipts_router)
app.include_router(reconciliations_router)
app.include_router(recurring_templates_router)
app.include_router(imports_router)
app.include_router(opening_balance_imports_router)
app.include_router(bank_transactions_router)
app.include_router(reports_router)
app.include_router(periods_router)
app.include_router(review_cases_router)
app.include_router(sandbox_payments_router)
app.include_router(payouts_router)


@app.get("/health", tags=["system"])
def health_check() -> dict[str, str]:
    """Liveness probe for scaffold and service verification."""
    return {
        "status": "ok",
        "currency": settings.currency,
        "timezone": settings.timezone,
    }
