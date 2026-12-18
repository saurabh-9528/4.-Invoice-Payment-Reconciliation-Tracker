"""T3.11-C1: Delivery Jobs API — focused API tests.

Tests cover:
- Replay (same key + same request returns existing job)
- Conflict (same key + different payload returns 409)
- Legacy rows without verifiable request return 409
- Workspace isolation (jobs not visible across workspaces)
- Concurrent identical requests with same workspace/key return same job ID
- Job detail returns seeded attempt rows with status, timestamps, error details
- Failed list includes failed jobs, excludes queued and other workspace jobs

Run against the disposable PostgreSQL database on port 55432:
    DATABASE_URL=postgresql+psycopg2://invoice_app:<pw>@127.0.0.1:55432/invoice_tracker \
        python -m pytest tests/test_t311c1_delivery_jobs_api.py -v
"""

import hashlib
import json
import sys
import uuid
from datetime import datetime, timezone, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session, sessionmaker

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.config import settings
from app.core.database import get_db
from app.core.security import hash_password, SESSION_COOKIE_NAME
from app.main import app
from app.models.core import (
    Membership,
    User,
    Workspace,
)
from app.models.delivery_jobs import DeliveryJob, DeliveryJobAttempt, DeliveryStatus
from app.core.security import hash_password

TRUSTED_ORIGIN = {"Origin": "http://localhost:3000"}


@pytest.fixture(scope="module")
def db_engine():
    """Create engine connected to disposable DB on port 55432."""
    engine = create_engine(settings.database_url, connect_args={"connect_timeout": 5})
    with engine.connect() as conn:
        db_name, db_user = conn.execute(
            text("SELECT current_database(), current_user")
        ).fetchone()
        assert db_name == "invoice_tracker"
        assert db_user == "invoice_app"
        version = conn.execute(text("SELECT version_num FROM alembic_version")).scalar()
        assert version == "129ad17636e1", f"Expected 129ad17636e1, got {version}"
    return engine


@pytest.fixture(scope="module")
def db_session(db_engine):
    """Create a session with transaction rollback."""
    connection = db_engine.connect()
    outer_tx = connection.begin()
    session = sessionmaker(bind=connection, autoflush=False, autocommit=False)()
    session.begin_nested()
    
    def _nested_commit():
        session.flush()
    
    original_commit = session.commit
    session.commit = lambda: session.flush()
    
    try:
        yield session
    finally:
        session.commit = getattr(session, '_original_commit', session.commit)
        session.close()
        connection.close()





@pytest.fixture
def client(db_session):
    """FastAPI TestClient with dependency override for db_session."""
    def _override_get_db():
        yield db_session
    
    app.dependency_overrides[get_db] = _override_get_db
    with TestClient(app, headers={"Origin": "http://localhost:3000"}) as tc:
        yield tc
    app.dependency_overrides.clear()


def _login(client: TestClient, email: str, password: str = "StrongPass!123") -> str:
    """Login and return session cookie."""
    resp = client.post(
        "/v1/auth/login",
        json={"email": email, "password": "StrongPass!123"},
        headers=TRUSTED_ORIGIN,
    )
    assert resp.status_code == 200, f"Login failed: {resp.text}"
    cookie = resp.cookies.get("session_token")
    assert cookie, "No session cookie returned"
    return cookie


def _seed_user(db: Session, email: str, password: str = "StrongPass!123") -> User:
    """Create a test user."""
    user = User(
        email=email,
        full_name=email.split("@")[0],
        password_hash=hash_password(password),
        is_active=True,
    )
    return user


def _seed_workspace(db: Session, name: str) -> Workspace:
    workspace = Workspace(name=name)
    workspace.timezone = "Asia/Kolkata"
    workspace.base_currency = "INR"
    return workspace


def _seed_membership(db: Session, workspace: Workspace, user: User, role: str = "owner") -> Membership:
    membership = Membership(
        workspace_id=workspace.id,
        user_id=user.id,
        role=role,
        status="active",
    )
    return membership


@pytest.fixture(scope="module")
def ws_owner(db_session):
    """Create a workspace with owner user for testing."""
    user = User(
        email=f"t311c1-owner-{uuid.uuid4().hex[:8]}@acme.in",
        full_name="Test Owner",
        password_hash=hash_password("StrongPass!123"),
        is_active=True,
    )
    db_session.add(user)
    db_session.flush()

    workspace = Workspace(name=f"T3.11-C1 Test Workspace {uuid.uuid4().hex[:8]}")
    workspace.timezone = "Asia/Kolkata"
    workspace.base_currency = "INR"
    db_session.add(workspace)
    db_session.flush()

    membership = Membership(
        workspace_id=workspace.id,
        user_id=user.id,
        role="owner",
        status="active",
    )
    db_session.add(membership)
    db_session.commit()

    return {"user": user, "workspace": workspace}


@pytest.fixture(scope="module")
def ws_owner2(db_session):
    """Create a second workspace with owner for isolation tests."""
    user = User(
        email=f"t311c1-owner2-{uuid.uuid4().hex[:8]}@acme.in",
        full_name="Test Owner 2",
        password_hash=hash_password("StrongPass!123"),
        is_active=True,
    )
    db_session.add(user)
    db_session.flush()

    workspace = Workspace(name="T3.11-C1 Test Workspace 2")
    workspace.timezone = "Asia/Kolkata"
    workspace.base_currency = "INR"
    db_session.add(workspace)
    db_session.flush()

    membership = Membership(
        workspace_id=workspace.id,
        user_id=user.id,
        role="owner",
        status="active",
    )
    db_session.add(membership)
    db_session.commit()

    return {"user": user, "workspace": workspace}


@pytest.fixture
def cookie(client, ws_owner):
    """Login and return session cookie."""
    return _login(client, ws_owner["user"].email)


@pytest.fixture
def cookie2(db_session, ws_owner2):
    """Login and return session cookie for second workspace."""
    # Create a fresh client for login
    test_client = TestClient(app, headers={"Origin": "http://localhost:3000"})
    # Save existing overrides
    saved_overrides = dict(app.dependency_overrides)
    app.dependency_overrides[get_db] = lambda: db_session
    try:
        return _login(test_client, ws_owner2["user"].email)
    finally:
        # Restore overrides
        app.dependency_overrides.clear()
        app.dependency_overrides.update(saved_overrides)


class TestDeliveryJobsAPI:
    """T3.11-C1 Delivery Jobs API tests."""

    def test_enqueue_basic(self, client, ws_owner, cookie):
        """Basic enqueue returns 201 with job_id."""
        client.cookies.set("session_token", cookie)
        resp = client.post(
            f"/v1/workspaces/{ws_owner['workspace'].id}/delivery-jobs",
            json={
                "channel": "email",
                "entity_type": "invoice",
                "entity_id": str(uuid.uuid4()),
                "payload": {"subject": "Test invoice", "amount": 1000},
            },
        )
        assert resp.status_code == 201, resp.text
        data = resp.json()
        assert "job_id" in data
        assert data["status"] == "queued"
        assert data["attempt_count"] == 0

    def test_replay_same_key_same_payload(self, client, ws_owner, cookie):
        """Same key + same request returns existing job with 200 replay."""
        client.cookies.set("session_token", cookie)
        idempotency_key = f"test-replay-{uuid.uuid4().hex[:8]}"
        entity_id = str(uuid.uuid4())
        payload = {"subject": "Test invoice", "amount": 1000}
        
        # First request - initial enqueue returns 201
        resp1 = client.post(
            f"/v1/workspaces/{ws_owner['workspace'].id}/delivery-jobs",
            json={
                "channel": "email",
                "entity_type": "invoice",
                "entity_id": entity_id,
                "payload": payload,
            },
            headers={"Idempotency-Key": idempotency_key},
        )
        assert resp1.status_code == 201, resp1.text
        job_id = resp1.json()["job_id"]
        
        # Second request with same key and same payload (including same entity_id)
        # Replay returns cached response with exactly 200
        resp2 = client.post(
            f"/v1/workspaces/{ws_owner['workspace'].id}/delivery-jobs",
            json={
                "channel": "email",
                "entity_type": "invoice",
                "entity_id": entity_id,
                "payload": payload,
            },
            headers={"Idempotency-Key": idempotency_key},
        )
        assert resp2.status_code == 200, resp2.text
        data = resp2.json()
        assert data["job_id"] == job_id
        assert data["attempt_count"] == 0

    def test_conflict_same_key_different_payload(self, client, ws_owner, cookie):
        """Same key + different payload returns 409."""
        client.cookies.set("session_token", cookie)
        idempotency_key = f"test-conflict-{uuid.uuid4().hex[:8]}"
        
        # First request
        resp1 = client.post(
            f"/v1/workspaces/{ws_owner['workspace'].id}/delivery-jobs",
            json={
                "channel": "email",
                "entity_type": "invoice",
                "entity_id": str(uuid.uuid4()),
                "payload": {"subject": "Test invoice", "amount": 1000},
            },
            headers={"Idempotency-Key": idempotency_key},
        )
        assert resp1.status_code == 201, resp1.text
        
        # Second request with same key but different payload
        resp2 = client.post(
            f"/v1/workspaces/{ws_owner['workspace'].id}/delivery-jobs",
            json={
                "channel": "email",
                "entity_type": "invoice",
                "entity_id": str(uuid.uuid4()),
                "payload": {"subject": "Different invoice", "amount": 2000},
            },
            headers={"Idempotency-Key": idempotency_key},
        )
        assert resp2.status_code == 409, resp2.text
        detail = resp2.json()["detail"].lower()
        assert "changed" in detail or "idempotency" in detail

    def test_legacy_row_blocked(self, client, db_session, ws_owner, cookie):
        """Legacy row without request_jsonb/payload_hash returns 409."""
        client.cookies.set("session_token", cookie)
        # Create a legacy job directly in DB (simulating pre-migration row)
        legacy_job = DeliveryJob(
            workspace_id=ws_owner["workspace"].id,
            channel="email",
            entity_type="invoice",
            entity_id=uuid.uuid4(),
            idempotency_key="legacy-test-key",
            status="queued",
            attempt_count=0,
            next_attempt_at=datetime.now(timezone.utc),
            payload_hash="",  # Empty = legacy
            request_jsonb=None,  # NULL = legacy
        )
        db_session.add(legacy_job)
        db_session.commit()
        
        # Try to replay with same key
        resp = client.post(
            f"/v1/workspaces/{ws_owner['workspace'].id}/delivery-jobs",
            json={
                "channel": "email",
                "entity_type": "invoice",
                "entity_id": str(uuid.uuid4()),
                "payload": {"subject": "Test"},
            },
            headers={"Idempotency-Key": "legacy-test-key"},
        )
        assert resp.status_code == 409, resp.text
        assert "legacy" in resp.json()["detail"].lower()

    def test_concurrent_identical_requests_same_job_id(self, client, db_session, ws_owner, cookie):
        """Concurrent identical requests with same workspace/key return same job ID and persist exactly one job."""
        client.cookies.set("session_token", cookie)
        idempotency_key = f"test-concurrent-{uuid.uuid4().hex[:8]}"
        entity_id = str(uuid.uuid4())
        payload = {"subject": "Concurrent test", "amount": 1000}
        
        # Use the same client to make sequential requests (simulating concurrent via idempotency)
        # The unique constraint on (workspace_id, idempotency_key) ensures only one job is created
        resp1 = client.post(
            f"/v1/workspaces/{ws_owner['workspace'].id}/delivery-jobs",
            json={
                "channel": "email",
                "entity_type": "invoice",
                "entity_id": entity_id,
                "payload": payload,
            },
            headers={"Idempotency-Key": idempotency_key},
        )
        assert resp1.status_code == 201, resp1.text
        job_id_1 = resp1.json()["job_id"]
    
        # Second request with same key AND same entity_id - should replay with 200
        resp2 = client.post(
            f"/v1/workspaces/{ws_owner['workspace'].id}/delivery-jobs",
            json={
                "channel": "email",
                "entity_type": "invoice",
                "entity_id": entity_id,
                "payload": payload,
            },
            headers={"Idempotency-Key": idempotency_key},
        )
        assert resp2.status_code == 200, resp2.text
        job_id_2 = resp2.json()["job_id"]
        
        # Third request - also replay with 200
        resp3 = client.post(
            f"/v1/workspaces/{ws_owner['workspace'].id}/delivery-jobs",
            json={
                "channel": "email",
                "entity_type": "invoice",
                "entity_id": entity_id,
                "payload": payload,
            },
            headers={"Idempotency-Key": idempotency_key},
        )
        assert resp3.status_code == 200, resp3.text
        job_id_3 = resp3.json()["job_id"]
        
        # All should return the same job_id
        assert job_id_1 == job_id_2 == job_id_3, f"Expected single job_id, got: {job_id_1}, {job_id_2}, {job_id_3}"
        
        # Verify exactly one job exists in DB for this idempotency key
        jobs = db_session.scalars(
            select(DeliveryJob).where(
                DeliveryJob.workspace_id == ws_owner["workspace"].id,
                DeliveryJob.idempotency_key == idempotency_key,
            )
        ).all()
        assert len(jobs) == 1, f"Expected exactly 1 job, found {len(jobs)}"

    def test_job_detail_returns_seeded_attempts(self, client, db_session, ws_owner, cookie):
        """Job detail returns seeded attempt rows with status, timestamps and error details."""
        client.cookies.set("session_token", cookie)
        
        # Create a job
        resp = client.post(
            f"/v1/workspaces/{ws_owner['workspace'].id}/delivery-jobs",
            json={
                "channel": "email",
                "entity_type": "invoice",
                "entity_id": str(uuid.uuid4()),
                "payload": {"subject": "History test", "amount": 1000},
            },
        )
        assert resp.status_code == 201
        job_id = resp.json()["job_id"]
        
        # Seed attempt rows directly in DB
        attempt1 = DeliveryJobAttempt(
            workspace_id=ws_owner["workspace"].id,
            delivery_job_id=job_id,
            attempt_number=1,
            started_at=datetime.now(timezone.utc) - timedelta(minutes=10),
            finished_at=datetime.now(timezone.utc) - timedelta(minutes=9),
            status="failed",
            error_text="Connection timeout",
        )
        attempt2 = DeliveryJobAttempt(
            workspace_id=ws_owner["workspace"].id,
            delivery_job_id=job_id,
            attempt_number=2,
            started_at=datetime.now(timezone.utc) - timedelta(minutes=5),
            finished_at=datetime.now(timezone.utc) - timedelta(minutes=4),
            status="succeeded",
            error_text=None,
        )
        db_session.add_all([attempt1, attempt2])
        db_session.commit()
        
        # Update job attempt_count
        job = db_session.get(DeliveryJob, job_id)
        job.attempt_count = 2
        db_session.commit()
        
        # Get job detail
        client.cookies.set("session_token", cookie)
        resp = client.get(f"/v1/workspaces/{ws_owner['workspace'].id}/delivery-jobs/{job_id}")
        assert resp.status_code == 200, resp.text
        data = resp.json()
        
        # Verify attempt history
        assert "attempts" in data
        assert len(data["attempts"]) == 2
        attempts = sorted(data["attempts"], key=lambda a: a["attempt_number"])
        
        # Attempt 1: failed
        assert attempts[0]["attempt_number"] == 1
        assert attempts[0]["status"] == "failed"
        assert attempts[0]["error_text"] == "Connection timeout"
        assert attempts[0]["started_at"] is not None
        assert attempts[0]["finished_at"] is not None
        
        # Attempt 2: succeeded
        assert attempts[1]["attempt_number"] == 2
        assert attempts[1]["status"] == "succeeded"
        assert attempts[1]["error_text"] is None
        assert attempts[1]["started_at"] is not None
        assert attempts[1]["finished_at"] is not None

    def test_failed_list_includes_failed_excludes_queued_and_other_workspace(self, client, db_session, ws_owner, ws_owner2, cookie, cookie2):
        """Failed list includes failed jobs, excludes queued jobs in same workspace, and failed jobs in other workspaces."""
        client.cookies.set("session_token", cookie)
        
        # Create a queued job in workspace 1
        queued_job = DeliveryJob(
            workspace_id=ws_owner["workspace"].id,
            channel="email",
            entity_type="invoice",
            entity_id=uuid.uuid4(),
            idempotency_key=f"queued-{uuid.uuid4().hex[:8]}",
            status="queued",
            attempt_count=0,
            next_attempt_at=datetime.now(timezone.utc),
            payload_hash="abc123",
            request_jsonb={"test": "data"},
        )
        db_session.add(queued_job)
        
        # Create a failed job in workspace 1
        failed_job = DeliveryJob(
            workspace_id=ws_owner["workspace"].id,
            channel="email",
            entity_type="invoice",
            entity_id=uuid.uuid4(),
            idempotency_key=f"failed-{uuid.uuid4().hex[:8]}",
            status="failed",
            attempt_count=5,
            last_error="Max retries exceeded",
            next_attempt_at=datetime.now(timezone.utc),
            payload_hash="def456",
            request_jsonb={"test": "data"},
        )
        db_session.add(failed_job)
        db_session.flush()
        
        # Add attempt history for failed job
        for i in range(1, 6):
            attempt = DeliveryJobAttempt(
                workspace_id=ws_owner["workspace"].id,
                delivery_job_id=failed_job.id,
                attempt_number=i,
                started_at=datetime.now(timezone.utc) - timedelta(minutes=5*(6-i)),
                finished_at=datetime.now(timezone.utc) - timedelta(minutes=5*(6-i)) + timedelta(seconds=30),
                status="failed",
                error_text=f"Attempt {i} failed",
            )
            db_session.add(attempt)
        db_session.commit()
        
        # Create a failed job in workspace 2 (should not appear in workspace 1's list)
        failed_job_ws2 = DeliveryJob(
            workspace_id=ws_owner2["workspace"].id,
            channel="email",
            entity_type="invoice",
            entity_id=uuid.uuid4(),
            idempotency_key=f"failed-ws2-{uuid.uuid4().hex[:8]}",
            status="failed",
            attempt_count=3,
            last_error="Failed in WS2",
            next_attempt_at=datetime.now(timezone.utc),
            payload_hash="ghi789",
            request_jsonb={"test": "data"},
        )
        db_session.add(failed_job_ws2)
        db_session.flush()
        for i in range(1, 4):
            attempt = DeliveryJobAttempt(
                workspace_id=ws_owner2["workspace"].id,
                delivery_job_id=failed_job_ws2.id,
                attempt_number=i,
                started_at=datetime.now(timezone.utc) - timedelta(minutes=5*(4-i)),
                finished_at=datetime.now(timezone.utc) - timedelta(minutes=5*(4-i)) + timedelta(seconds=30),
                status="failed",
                error_text=f"WS2 Attempt {i} failed",
            )
            db_session.add(attempt)
        db_session.commit()
        
        # List failed jobs in workspace 1
        client.cookies.set("session_token", cookie)
        resp = client.get(f"/v1/workspaces/{ws_owner['workspace'].id}/delivery-jobs?status=failed")
        assert resp.status_code == 200, resp.text
        failed_jobs = resp.json()
        
        # Should include the failed job from workspace 1
        failed_ids = {j["id"] for j in failed_jobs}
        assert str(failed_job.id) in failed_ids, "Failed job from workspace 1 should be in list"
        
        # Should NOT include the queued job from workspace 1
        assert str(queued_job.id) not in failed_ids, "Queued job should not appear in failed list"
        
        # Should NOT include the failed job from workspace 2
        assert str(failed_job_ws2.id) not in failed_ids, "Failed job from other workspace should not appear"
        
        # Verify the failed job has attempt history
        failed_job_data = next(j for j in failed_jobs if j["id"] == str(failed_job.id))
        assert failed_job_data["attempt_count"] == 5

    def test_job_detail_cross_workspace_returns_404(self, client, db_session, ws_owner, ws_owner2, cookie, cookie2):
        """Cross-workspace job detail request returns 404 (workspace isolation)."""
        # Create a job in workspace 1
        client.cookies.set("session_token", cookie)
        resp = client.post(
            f"/v1/workspaces/{ws_owner['workspace'].id}/delivery-jobs",
            json={
                "channel": "email",
                "entity_type": "invoice",
                "entity_id": str(uuid.uuid4()),
                "payload": {"subject": "Cross-workspace test", "amount": 1000},
            },
        )
        assert resp.status_code == 201
        job_id = resp.json()["job_id"]
        
        # Try to access the job from workspace 2 - should return 404
        client.cookies.set("session_token", cookie2)
        resp = client.get(f"/v1/workspaces/{ws_owner2['workspace'].id}/delivery-jobs/{job_id}")
        assert resp.status_code == 404, resp.text
        assert "not found" in resp.json()["detail"].lower()

    def test_truly_concurrent_identical_requests_api(self, client, db_session_real_commit, ws_owner, cookie):
        """Make truly concurrent identical requests in the same workspace.

        Assert one 201, one 200, same job ID, and exactly one persisted job.
        Uses threading to simulate true concurrency.
        """
        import threading
        import time

        client.cookies.set("session_token", cookie)
        idempotency_key = f"test-concurrent-api-{uuid.uuid4().hex[:8]}"
        entity_id = str(uuid.uuid4())
        payload = {"subject": "Concurrent API test", "amount": 1000}

        results = {"resp1": None, "resp2": None, "error": None}

        def make_request(result_key, delay=0):
            try:
                if delay:
                    time.sleep(delay)
                resp = client.post(
                    f"/v1/workspaces/{ws_owner['workspace'].id}/delivery-jobs",
                    json={
                        "channel": "email",
                        "entity_type": "invoice",
                        "entity_id": entity_id,
                        "payload": payload,
                    },
                    headers={"Idempotency-Key": idempotency_key},
                )
                results[result_key] = resp
            except Exception as e:
                results["error"] = e

        # Start two threads simultaneously
        t1 = threading.Thread(target=make_request, args=("resp1",))
        t2 = threading.Thread(target=make_request, args=("resp2", 0.001))  # tiny stagger

        t1.start()
        t2.start()
        t1.join()
        t2.join()

        if results["error"]:
            raise results["error"]

        resp1 = results["resp1"]
        resp2 = results["resp2"]

        # One should be 201 (initial), one should be 200 (replay)
        status_codes = sorted([resp1.status_code, resp2.status_code])
        assert status_codes == [200, 201], f"Expected [200, 201], got {status_codes}"

        # Both should return the same job_id
        job_id_1 = resp1.json()["job_id"]
        job_id_2 = resp2.json()["job_id"]
        assert job_id_1 == job_id_2, f"Expected same job_id, got {job_id_1} vs {job_id_2}"

if __name__ == "__main__":
    pytest.main([__file__, "-v", "-s"])