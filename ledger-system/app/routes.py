import uuid

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response
from sqlalchemy.orm import Session

from app import ledger, schemas
from app.db import get_session
from app.paynow import build_paynow_payload

router = APIRouter()


@router.post("/accounts", response_model=schemas.AccountOut, status_code=201)
def create_account(body: schemas.AccountIn, s: Session = Depends(get_session)):
    return ledger.create_account(s, body.name, body.currency, body.allow_negative)


@router.get("/accounts/{account_id}", response_model=schemas.AccountOut)
def get_account(account_id: uuid.UUID, s: Session = Depends(get_session)):
    return ledger.get_account(s, account_id)


@router.get("/accounts/{account_id}/entries", response_model=list[schemas.EntryOut])
def account_entries(
    account_id: uuid.UUID,
    limit: int = Query(50, ge=1, le=500),
    s: Session = Depends(get_session),
):
    return ledger.list_entries(s, account_id, limit)


@router.post("/transfers", response_model=schemas.TransactionOut, status_code=201)
def create_transfer(
    body: schemas.TransferIn,
    response: Response,
    idempotency_key: str = Header(..., alias="Idempotency-Key", min_length=8, max_length=128),
    s: Session = Depends(get_session),
):
    txn, replayed = ledger.transfer(
        s,
        idempotency_key=idempotency_key,
        from_id=body.from_account_id,
        to_id=body.to_account_id,
        amount=body.amount,
        currency=body.currency,
        description=body.description,
    )
    if replayed:
        response.status_code = 200
        response.headers["Idempotent-Replayed"] = "true"
    return txn


@router.get("/transactions/{txn_id}", response_model=schemas.TransactionOut)
def get_transaction(txn_id: uuid.UUID, s: Session = Depends(get_session)):
    txn = ledger.get_transaction(s, txn_id)
    if txn is None:
        raise HTTPException(404, "transaction not found")
    return txn


@router.get("/reconciliation")
def reconciliation(s: Session = Depends(get_session)):
    return ledger.reconcile(s)


@router.post("/paynow/qr", response_model=schemas.PayNowOut)
def paynow_qr(body: schemas.PayNowIn):
    return {
        "payload": build_paynow_payload(
            proxy_type=body.proxy_type,
            proxy_value=body.proxy_value,
            merchant_name=body.merchant_name,
            amount_cents=body.amount_cents,
            editable=body.editable,
            reference=body.reference,
            expiry=body.expiry,
        )
    }
