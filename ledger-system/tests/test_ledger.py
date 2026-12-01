import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.db import SessionLocal, engine
from app.ledger import (
    CurrencyMismatch,
    InsufficientFunds,
    Leg,
    UnbalancedTransaction,
    create_account,
    get_account,
    post_transaction,
    reconcile,
    transfer,
)


def _setup(funding: int = 100):
    """clearing (may go negative) funds account `a`; `b` starts empty."""
    with SessionLocal() as s:
        clearing = create_account(s, "clearing", "SGD", allow_negative=True)
    with SessionLocal() as s:
        a = create_account(s, "a", "SGD")
    with SessionLocal() as s:
        b = create_account(s, "b", "SGD")
    with SessionLocal() as s:
        transfer(s, idempotency_key=f"fund-{uuid.uuid4()}", from_id=clearing.id, to_id=a.id,
                 amount=funding, currency="SGD", description="initial funding")
    return clearing.id, a.id, b.id


def _balance(account_id) -> int:
    with SessionLocal() as s:
        return get_account(s, account_id).balance


def _xfer(frm, to, amount, key=None):
    with SessionLocal() as s:
        return transfer(s, idempotency_key=key or f"k-{uuid.uuid4()}", from_id=frm, to_id=to,
                        amount=amount, currency="SGD")


# ------------------------------------------------------------------ correctness
def test_transfer_moves_funds_and_reconciles():
    _, a, b = _setup(100)
    txn, replayed = _xfer(a, b, 30)
    assert not replayed
    assert {(e.direction, e.amount) for e in txn.entries} == {("DEBIT", 30), ("CREDIT", 30)}
    assert _balance(a) == 70 and _balance(b) == 30
    with SessionLocal() as s:
        report = reconcile(s)
    assert report["ok"], report


def test_insufficient_funds_rejected_and_nothing_persisted():
    _, a, b = _setup(100)
    with pytest.raises(InsufficientFunds):
        _xfer(a, b, 101, key="too-much-0001")
    assert _balance(a) == 100 and _balance(b) == 0
    # rejected request must not burn the idempotency key
    _xfer(a, b, 100, key="too-much-0001")
    assert _balance(b) == 100


def test_currency_mismatch_rejected():
    _, a, b = _setup(100)
    with SessionLocal() as s, pytest.raises(CurrencyMismatch):
        transfer(s, idempotency_key="usd-0001", from_id=a, to_id=b, amount=1, currency="USD")


def test_unbalanced_legs_rejected_before_touching_db():
    _, a, b = _setup(100)
    with SessionLocal() as s, pytest.raises(UnbalancedTransaction):
        post_transaction(s, idempotency_key="unbal-0001", description="", currency="SGD",
                         legs=[Leg(a, "DEBIT", 10), Leg(b, "CREDIT", 9)])


def test_multi_leg_transaction_with_fee():
    clearing, a, b = _setup(100)
    with SessionLocal() as s:
        fee = create_account(s, "fees", "SGD")
    with SessionLocal() as s:
        post_transaction(s, idempotency_key="fee-0001", description="transfer + fee", currency="SGD",
                         legs=[Leg(a, "DEBIT", 51), Leg(b, "CREDIT", 50), Leg(fee.id, "CREDIT", 1)])
    assert (_balance(a), _balance(b), _balance(fee.id)) == (49, 50, 1)


# ------------------------------------------------------------------ idempotency
def test_idempotent_replay_posts_once():
    _, a, b = _setup(100)
    t1, r1 = _xfer(a, b, 10, key="idem-0001")
    t2, r2 = _xfer(a, b, 10, key="idem-0001")
    assert (r1, r2) == (False, True)
    assert t1.id == t2.id
    assert _balance(a) == 90 and _balance(b) == 10


def test_idempotency_key_reuse_with_different_payload_conflicts():
    from app.ledger import IdempotencyConflict

    _, a, b = _setup(100)
    _xfer(a, b, 10, key="idem-0002")
    with pytest.raises(IdempotencyConflict):
        _xfer(a, b, 11, key="idem-0002")


def test_concurrent_same_idempotency_key_posts_once():
    _, a, b = _setup(100)
    with ThreadPoolExecutor(10) as ex:
        results = list(ex.map(lambda _: _xfer(a, b, 10, key="same-key-0001"), range(10)))
    assert len({t.id for t, _ in results}) == 1
    assert sum(1 for _, replayed in results if not replayed) == 1
    assert _balance(a) == 90 and _balance(b) == 10


# ------------------------------------------------------------------ concurrency
def test_concurrent_transfers_never_overdraw():
    _, a, b = _setup(100)

    def attempt(i: int) -> bool:
        try:
            _xfer(a, b, 10, key=f"race-{i:04d}")
            return True
        except InsufficientFunds:
            return False

    with ThreadPoolExecutor(20) as ex:
        results = list(ex.map(attempt, range(30)))

    assert sum(results) == 10  # exactly 100 / 10 succeed
    assert _balance(a) == 0 and _balance(b) == 100
    with SessionLocal() as s:
        assert reconcile(s)["ok"]


def test_opposing_transfers_do_not_deadlock():
    _, a, b = _setup(1000)
    _xfer(a, b, 500)  # both accounts now hold funds

    def attempt(i: int):
        frm, to = (a, b) if i % 2 == 0 else (b, a)
        _xfer(frm, to, 1, key=f"dl-{i:04d}")

    with ThreadPoolExecutor(16) as ex:
        list(ex.map(attempt, range(100)))  # raises if any worker deadlocked

    assert _balance(a) + _balance(b) == 1000
    with SessionLocal() as s:
        assert reconcile(s)["ok"]


# ------------------------------------------------------------------ DB-enforced invariants
def test_ledger_tables_are_append_only():
    _, a, b = _setup(100)
    _xfer(a, b, 10)
    for stmt in (
        "UPDATE journal_entries SET amount = 1",
        "DELETE FROM journal_entries",
        "UPDATE journal_transactions SET description = 'tampered'",
        "DELETE FROM audit_log",
    ):
        with pytest.raises(DBAPIError):
            with engine.begin() as conn:
                conn.execute(text(stmt))


def test_db_rejects_unbalanced_transaction_even_if_app_is_bypassed():
    _, a, _ = _setup(100)
    with pytest.raises(DBAPIError):
        with engine.begin() as conn:
            txn_id = uuid.uuid4()
            conn.execute(
                text("INSERT INTO journal_transactions (id, idempotency_key, request_hash, description, currency) "
                     "VALUES (:id, 'raw-bypass-0001', 'x', '', 'SGD')"),
                {"id": txn_id},
            )
            conn.execute(
                text("INSERT INTO journal_entries (transaction_id, account_id, direction, amount) "
                     "VALUES (:t, :a, 'CREDIT', 5)"),
                {"t": txn_id, "a": a},
            )  # deferred balance trigger fires at COMMIT


def test_db_rejects_negative_balance_even_if_app_is_bypassed():
    _, a, _ = _setup(100)
    with pytest.raises(DBAPIError):
        with engine.begin() as conn:
            conn.execute(text("UPDATE accounts SET balance = -1 WHERE id = :a"), {"a": a})


def test_reconcile_detects_tampered_cached_balance():
    _, a, _ = _setup(100)
    with engine.begin() as conn:
        conn.execute(text("UPDATE accounts SET balance = balance + 5 WHERE id = :a"), {"a": a})
    with SessionLocal() as s:
        report = reconcile(s)
    assert not report["ok"]
    assert report["account_mismatches"][0]["account_id"] == str(a)
