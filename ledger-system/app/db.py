from collections.abc import Iterator

from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import DATABASE_URL

engine = create_engine(DATABASE_URL, pool_pre_ping=True, pool_size=10, max_overflow=20)
SessionLocal = sessionmaker(engine, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


def get_session() -> Iterator[Session]:
    with SessionLocal() as session:
        yield session


# DB-level guarantees. Application bugs must not be able to corrupt the ledger.
# NOTE: no '%' characters here (raw driver SQL).
_DDL = [
    # 1. Ledger tables are append-only.
    """
    CREATE OR REPLACE FUNCTION forbid_mutation() RETURNS trigger AS $$
    BEGIN
        RAISE EXCEPTION USING MESSAGE =
            TG_OP || ' not allowed on append-only table ' || TG_TABLE_NAME;
    END;
    $$ LANGUAGE plpgsql
    """,
    *[
        stmt
        for t in ("journal_transactions", "journal_entries", "audit_log")
        for stmt in (
            f"DROP TRIGGER IF EXISTS trg_{t}_append_only ON {t}",
            f"""CREATE TRIGGER trg_{t}_append_only
                BEFORE UPDATE OR DELETE ON {t}
                FOR EACH ROW EXECUTE FUNCTION forbid_mutation()""",
        )
    ],
    # 2. Every transaction must balance (credits == debits), checked at COMMIT.
    """
    CREATE OR REPLACE FUNCTION check_balanced() RETURNS trigger AS $$
    DECLARE diff bigint;
    BEGIN
        SELECT COALESCE(SUM(CASE WHEN direction = 'CREDIT' THEN amount ELSE -amount END), 0)
          INTO diff FROM journal_entries WHERE transaction_id = NEW.transaction_id;
        IF diff <> 0 THEN
            RAISE EXCEPTION USING MESSAGE =
                'unbalanced transaction ' || NEW.transaction_id::text;
        END IF;
        RETURN NULL;
    END;
    $$ LANGUAGE plpgsql
    """,
    "DROP TRIGGER IF EXISTS trg_entries_balanced ON journal_entries",
    """
    CREATE CONSTRAINT TRIGGER trg_entries_balanced
        AFTER INSERT ON journal_entries
        DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION check_balanced()
    """,
]


def init_db() -> None:
    from app import models  # noqa: F401  (registers tables on Base.metadata)

    with engine.begin() as conn:
        # Serialise concurrent startups (multiple workers).
        conn.exec_driver_sql("SELECT pg_advisory_xact_lock(7243)")
        Base.metadata.create_all(conn)
        for stmt in _DDL:
            conn.exec_driver_sql(stmt)
