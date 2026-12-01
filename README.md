# Double-Entry Ledger API
 
A payments ledger built with **FastAPI + PostgreSQL + SQLAlchemy 2.0**. Focuses on correctness under concurrency and retries: idempotent writes, row-level locking, an append-only audit trail, and database-enforced invariants.
 
## Run
 
```bash
docker compose up -d db
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload          # http://localhost:8000/docs
pytest -v                              # needs the db container running
```
 
Override the DB with `DATABASE_URL=postgresql+psycopg://user:pass@host:5432/db`.
 
## Endpoints
 
| Method | Path | Purpose |
|---|---|---|
| POST | `/accounts` | Create account (`allow_negative` only for clearing/system accounts) |
| GET | `/accounts/{id}` | Balance in minor units (cents) |
| GET | `/accounts/{id}/entries` | Latest journal entries |
| POST | `/transfers` | Move funds. **Requires `Idempotency-Key` header** |
| GET | `/transactions/{id}` | Transaction with its entries |
| GET | `/reconciliation` | Verify ledger invariants on a consistent snapshot |
| POST | `/paynow/qr` | Generate a PayNow / SGQR payload string |
 
```bash
# create accounts
curl -sX POST localhost:8000/accounts -H 'content-type: application/json' \
  -d '{"name":"clearing","currency":"SGD","allow_negative":true}'
curl -sX POST localhost:8000/accounts -H 'content-type: application/json' \
  -d '{"name":"alice","currency":"SGD"}'
 
# fund alice from clearing (S$50.00), safe to retry with the same key
curl -sX POST localhost:8000/transfers -H 'content-type: application/json' \
  -H 'Idempotency-Key: fund-0001' \
  -d '{"from_account_id":"<clearing>","to_account_id":"<alice>","amount":5000,"currency":"SGD"}'
```
 
A replayed request returns `200` with `Idempotent-Replayed: true`; the first returns `201`. Reusing a key with a different body returns `409`.
 
## Design decisions
 
| Concern | Approach |
|---|---|
| Money | `BIGINT` minor units. Never floats. |
| Double entry | Every transaction has ≥2 legs with `sum(debits) == sum(credits)`. Checked in the service **and** by a deferred constraint trigger at `COMMIT`. |
| Account model | Credit-normal: `balance = credits − debits`. Customer accounts can't go negative (`CHECK` constraint + service check). Clearing accounts can. |
| Idempotency | Unique key + `INSERT … ON CONFLICT DO NOTHING`. Concurrent duplicates block on the first and then replay its result. Request hash detects key reuse with a different payload. |
| Concurrency | `SELECT … FOR UPDATE` on account rows in **sorted id order**, so opposing transfers (A→B, B→A) can't deadlock and balances can't be overdrawn. |
| Atomicity | One DB transaction per request. A rejected request rolls back fully, including its idempotency record, so it can be retried. |
| Audit | `audit_log` (JSONB) written in the same transaction as the change. |
| Immutability | Triggers block `UPDATE`/`DELETE` on `journal_transactions`, `journal_entries`, `audit_log`. Corrections are made with reversing transactions. |
| Reconciliation | Checks cached balance vs. sum of entries, unbalanced transactions, and zero net per currency, under `REPEATABLE READ`. |
 
## Tests (`tests/`)
 
- 30 concurrent transfers against a S$1.00 balance: exactly 10 succeed, no overdraft
- 10 concurrent requests with one idempotency key: one transaction posted
- 100 opposing concurrent transfers: no deadlock
- DB rejects unbalanced entries, negative balances and ledger mutation even when the app is bypassed
- Reconciliation detects a tampered cached balance
- PayNow payload structure and CRC-16 (`"123456789"` → `29B1`)
CI runs the suite against Postgres 16 via GitHub Actions (`.github/workflows/ci.yml`).
 
## PayNow / SGQR
 
`app/paynow.py` builds an EMVCo merchant-presented payload (proxy type mobile/UEN, optional amount, editable flag, reference, expiry) with the CRC-16/CCITT-FALSE checksum. Render the string with any QR library. Validate against a real banking app before relying on it; this is a learning project, not a certified implementation.
 
## Limitations / next steps
 
- No authentication or authorisation (add OAuth2/JWT and per-account ownership checks)
- Single currency per transaction; no FX
- Balances are cached on `accounts` for speed; very high-throughput systems would shard hot accounts
- Add Alembic migrations, structured logging, rate limiting
- Stripe test-mode webhook handler that posts a ledger transaction on `payment_intent.succeeded`
- Hold/capture (pending → posted) and reversal endpoints
