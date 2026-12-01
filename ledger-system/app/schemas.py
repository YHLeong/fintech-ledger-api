import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

Currency = Field(pattern=r"^[A-Z]{3}$", description="ISO 4217 code, e.g. SGD")


class AccountIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    currency: str = Currency
    allow_negative: bool = Field(False, description="Only for system/clearing accounts")


class AccountOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    name: str
    currency: str
    allow_negative: bool
    balance: int = Field(description="Minor units (cents)")
    created_at: datetime


class TransferIn(BaseModel):
    from_account_id: uuid.UUID
    to_account_id: uuid.UUID
    amount: int = Field(gt=0, le=10**12, description="Minor units (cents)")
    currency: str = Currency
    description: str = Field("", max_length=255)

    @model_validator(mode="after")
    def _distinct(self):
        if self.from_account_id == self.to_account_id:
            raise ValueError("cannot transfer to the same account")
        return self


class EntryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    transaction_id: uuid.UUID
    account_id: uuid.UUID
    direction: Literal["DEBIT", "CREDIT"]
    amount: int


class TransactionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    idempotency_key: str
    description: str
    currency: str
    created_at: datetime
    entries: list[EntryOut]


class PayNowIn(BaseModel):
    proxy_type: Literal["mobile", "uen"]
    proxy_value: str = Field(min_length=1, max_length=40, pattern=r"^[\x20-\x7E]+$")
    merchant_name: str = Field(min_length=1, max_length=25, pattern=r"^[\x20-\x7E]+$")
    amount_cents: int | None = Field(None, gt=0, le=10**10)
    editable: bool = False
    reference: str | None = Field(None, max_length=25, pattern=r"^[\x20-\x7E]+$")
    expiry: str | None = Field(None, pattern=r"^\d{8}$", description="YYYYMMDD")

    @model_validator(mode="after")
    def _mobile_format(self):
        import re

        if self.proxy_type == "mobile" and not re.fullmatch(r"\+65[3689]\d{7}", self.proxy_value):
            raise ValueError("mobile proxy must look like +6591234567")
        return self


class PayNowOut(BaseModel):
    payload: str = Field(description="Render this string as a QR code")
