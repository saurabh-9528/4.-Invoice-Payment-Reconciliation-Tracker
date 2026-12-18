from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from app.core.config import settings


class Base(DeclarativeBase):
    """Base class for all SQLAlchemy ORM models."""


def get_engine(database_url: str | None = None):
    """Create a SQLAlchemy engine using configured DATABASE_URL."""
    url = database_url or settings.database_url
    if not url:
        raise RuntimeError("DATABASE_URL is not configured.")
    return create_engine(url, pool_pre_ping=True)


def get_session_factory(database_url: str | None = None):
    """Create a sessionmaker bound to the configured PostgreSQL engine."""
    return sessionmaker(autocommit=False, autoflush=False, bind=get_engine(database_url))


def get_db():
    """Yield a SQLAlchemy session for FastAPI request scope."""
    session_local = get_session_factory()
    db = session_local()
    try:
        yield db
    finally:
        db.close()
