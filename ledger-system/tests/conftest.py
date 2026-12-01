import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.db import engine, init_db
from app.main import app


@pytest.fixture(scope="session", autouse=True)
def _schema():
    init_db()


@pytest.fixture(autouse=True)
def _clean_db():
    # TRUNCATE does not fire the row-level append-only triggers.
    with engine.begin() as conn:
        conn.execute(
            text("TRUNCATE audit_log, journal_entries, journal_transactions, accounts RESTART IDENTITY CASCADE")
        )
    yield


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c
