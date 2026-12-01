from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.db import init_db
from app.ledger import LedgerError
from app.routes import router


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    yield


app = FastAPI(title="Double-Entry Ledger", version="1.0.0", lifespan=lifespan)
app.include_router(router)


@app.exception_handler(LedgerError)
async def ledger_error_handler(_: Request, exc: LedgerError):
    return JSONResponse(status_code=exc.status_code, content={"error": exc.code, "detail": str(exc)})
