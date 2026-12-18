from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from process env and local .env files."""

    model_config = SettingsConfigDict(
        env_file=(".env", "../.env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "Invoice & Payment Reconciliation Tracker API"
    app_version: str = "0.1.0"
    app_env: str = "development"
    database_url: str = ""
    timezone: str = "Asia/Kolkata"
    currency: str = "INR"
    session_ttl_minutes: int = 60
    session_cookie_secure: bool = False
    trusted_origins: str = "http://localhost:3000,http://127.0.0.1:3000"
    # Phase 4 approved scope: in-house sandbox provider only (simulated local
    # payments, no external calls or provider credentials).
    payment_provider: str = "sandbox"

    @property
    def effective_cookie_secure(self) -> bool:
        """Always require Secure cookies in production."""
        return self.app_env.lower() == "production" or self.session_cookie_secure

    @property
    def sandbox_payments_enabled(self) -> bool:
        """True only when the in-house sandbox provider is selected."""
        return self.payment_provider.strip().lower() == "sandbox"

    @property
    def trusted_origin_set(self) -> set[str]:
        """Normalized set of allowed browser origins for CSRF verification."""
        return {o.strip().rstrip("/") for o in self.trusted_origins.split(",") if o.strip()}


settings = Settings()
