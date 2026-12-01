from __future__ import annotations

import hashlib
import json
import uuid
from collections import defaultdict
from dataclasses import dataclass

from sqlalchemy import case, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session, selectinload

from app.models import Account, AuditLog, JournalEntry, JournalTransaction

DEBIT, CREDIT = "DEBIT", "CREDIT"


# --------------------------------------------------------------------------- errors
class LedgerError(Exception):
    status_code = 400
    code = "ledger_error"


class AccountNotFound(LedgerError):
    status_code, code = 404, "account_not_found"


class InsufficientFunds(LedgerError):
    status_code, code = 422, "insufficient_funds"


class CurrencyMismatch(LedgerError):
    status_code, code = 422, "currency_mismatch"


class UnbalancedTransaction(LedgerError):
    status_code, code = 422, "unbalanced_transaction"


class IdempotencyConflict(LedgerError):
    status_code, code = 409, "idempotency_key_reused"


@dataclass(frozen=True)
class Leg:
    account_id: uuid.UUID
    direction: str  # DEBIT | CREDIT
    amount: int  # minor units (cents), always > 0


# --------------------------------------------------------------------------- helpers
def _validate_legs(legs: list[Leg]) -> None:
    if len(legs) < 2:
        raise UnbalancedTransaction("a transaction needs at least two legs")
    if any(l.amount <= 0 or l.direction not in (DEBIT, CREDIT) for l in legs):
        raise UnbalancedTransaction("legs must have positive amounts and a valid direction")
    debits = sum(l.amount for l in legs if l.direction == DEBIT)
    credits = sum(l.amount for l in legs if l.direction == CREDIT)
    if debits != credits:
        raise UnbalancedTransaction(f"debits ({debits}) != credits ({credits})")


def _hash_request(description: str, currency: str, legs: list[Leg]) -> str:
    canonical = json.dumps(
        {
            "d": description,
            "c": currency,
            "l": sorted([str(l.account_id), l.direction, l.amount] for l in legs),
        },
        sort_keys=True,
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def _load(session: Session, txn_id: uuid.UUID) -> JournalTransaction:
    return session.execute(
        select(JournalTransaction)
        .options(selectinload(JournalTransaction.entries))
        .where(JournalTransaction.id == txn_id)
        .execution_options(populate_existing=True)
    ).scalar_one()


# --------------------------------------------------------------------------- accounts
def create_account(session: Session, name: str, currency: str, allow_negative: bool = False) -> Account:
    with session.begin():
        acct = Account(name=name, currency=currency, allow_negative=allow_negative)
        session.add(acct)
        session.flush()
        session.add(
            AuditLog(
                event="account.created",
                entity_id=acct.id,
                payload={"name": name, "currency": currency, "allow_negative": allow_negative},
            )
        )
        return acct


def get_account(session: Session, account_id: uuid.UUID) -> Account:
    with session.begin():
        acct = session.get(Account, account_id)
        if acct is None:
            raise AccountNotFound(str(account_id))
        return acct


def list_entries(session: Session, account_id: uuid.UUID, limit: int = 50) -> list[JournalEntry]:
    with session.begin():
        if session.get(Account, account_id) is None:
            raise AccountNotFound(str(account_id))
        return list(
            session.execute(
                select(JournalEntry)
                .where(JournalEntry.account_id == account_id)
                .order_by(JournalEntry.id.desc())
                .limit(limit)
            ).scalars()
        )


def get_transaction(session: Session, txn_id: uuid.UUID) -> JournalTransaction | None:
    with session.begin():
        found = session.execute(
            select(JournalTransaction.id).where(JournalTransaction.id == txn_id)
        ).scalar_one_or_none()
        return _load(session, found) if found else None


# --------------------------------------------------------------------------- posting
def post_transaction(
    session: Session,
    *,
    idempotency_key: str,
    description: str,
    currency: str,
    legs: list[Leg],
) -> tuple[JournalTransaction, bool]:
    """
    Atomically post a balanced, multi-leg transaction.

    Returns (transaction, replayed). `replayed` is True when the idempotency key
    was already used with an identical request; the original result is returned
    and nothing is posted twice.

    Concurrency model:
      * INSERT ... ON CONFLICT DO NOTHING on the unique idempotency key. A
        concurrent request with the same key blocks until the first one
        commits/rolls back, so exactly one wins.
      * Account rows are locked with SELECT ... FOR UPDATE in sorted id order,
        which prevents both lost updates and deadlocks between opposing transfers.
      * Failed requests roll back everything (including the idempotency row), so
        a client may retry a rejected request with the same key.
    """
    _validate_legs(legs)
    request_hash = _hash_request(description, currency, legs)

    with session.begin():
        new_id = session.execute(
            pg_insert(JournalTransaction)
            .values(
                id=uuid.uuid4(),
                idempotency_key=idempotency_key,
                request_hash=request_hash,
                description=description,
                currency=currency,
            )
            .on_conflict_do_nothing(index_elements=["idempotency_key"])
            .returning(JournalTransaction.id)
        ).scalar_one_or_none()

        if new_id is None:  # replay (or concurrent duplicate that lost the race)
            existing = session.execute(
                select(JournalTransaction).where(JournalTransaction.idempotency_key == idempotency_key)
            ).scalar_one()
            if existing.request_hash != request_hash:
                raise IdempotencyConflict("idempotency key was used with a different request")
            return _load(session, existing.id), True

        account_ids = sorted({l.account_id for l in legs})
        locked = {
            a.id: a
            for a in session.execute(
                select(Account)
                .where(Account.id.in_(account_ids))
                .order_by(Account.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            ).scalars()
        }
        missing = set(account_ids) - locked.keys()
        if missing:
            raise AccountNotFound(", ".join(sorted(map(str, missing))))

        deltas: dict[uuid.UUID, int] = defaultdict(int)
        for leg in legs:
            if locked[leg.account_id].currency != currency:
                raise CurrencyMismatch(f"account {leg.account_id} is not a {currency} account")
            deltas[leg.account_id] += leg.amount if leg.direction == CREDIT else -leg.amount

        for acct_id, delta in deltas.items():
            acct = locked[acct_id]
            new_balance = acct.balance + delta
            if new_balance < 0 and not acct.allow_negative:
                raise InsufficientFunds(f"account {acct_id} has {acct.balance}, needs {-delta}")
            acct.balance = new_balance

        session.add_all(
            JournalEntry(transaction_id=new_id, account_id=l.account_id, direction=l.direction, amount=l.amount)
            for l in legs
        )
        session.add(
            AuditLog(
                event="transaction.posted",
                entity_id=new_id,
                payload={
                    "idempotency_key": idempotency_key,
                    "currency": currency,
                    "legs": [
                        {"account_id": str(l.account_id), "direction": l.direction, "amount": l.amount}
                        for l in legs
                    ],
                },
            )
        )
        session.flush()
        return _load(session, new_id), False


def transfer(
    session: Session,
    *,
    idempotency_key: str,
    from_id: uuid.UUID,
    to_id: uuid.UUID,
    amount: int,
    currency: str,
    description: str = "",
) -> tuple[JournalTransaction, bool]:
    return post_transaction(
        session,
        idempotency_key=idempotency_key,
        description=description,
        currency=currency,
        legs=[Leg(from_id, DEBIT, amount), Leg(to_id, CREDIT, amount)],
    )


# --------------------------------------------------------------------------- reconciliation
def reconcile(session: Session) -> dict:
    """
    Verify ledger invariants on a consistent snapshot:
      1. cached account balance == sum(entries) for every account
      2. every transaction balances (credits == debits)
      3. net balance per currency across all accounts == 0
    """
    signed = case((JournalEntry.direction == CREDIT, JournalEntry.amount), else_=-JournalEntry.amount)

    with session.begin():
        session.connection(execution_options={"isolation_level": "REPEATABLE READ"})

        rows = session.execute(
            select(Account.id, Account.balance, func.coalesce(func.sum(signed), 0))
            .outerjoin(JournalEntry, JournalEntry.account_id == Account.id)
            .group_by(Account.id)
        ).all()
        mismatches = [
            {"account_id": str(i), "cached": cached, "derived": int(derived)}
            for i, cached, derived in rows
            if cached != int(derived)
        ]

        unbalanced = [
            str(t)
            for t in session.execute(
                select(JournalEntry.transaction_id)
                .group_by(JournalEntry.transaction_id)
                .having(func.sum(signed) != 0)
            ).scalars()
        ]

        net = {
            cur: int(total)
            for cur, total in session.execute(
                select(Account.currency, func.sum(Account.balance)).group_by(Account.currency)
            ).all()
        }

    return {
        "ok": not mismatches and not unbalanced and all(v == 0 for v in net.values()),
        "account_mismatches": mismatches,
        "unbalanced_transactions": unbalanced,
        "net_by_currency": net,
    }
