import os
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Annotated
from uuid import UUID

from fastapi import Depends, FastAPI, Header, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from psycopg import Connection
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from pydantic import BaseModel, Field

from . import service

HERE = Path(__file__).parent
MAX_AMOUNT = 10**12  # keeps every balance far inside bigint and JavaScript's safe integers


@asynccontextmanager
async def lifespan(app: FastAPI):
    with ConnectionPool(os.environ["DATABASE_URL"], min_size=1, max_size=10,
                        kwargs={"row_factory": dict_row}) as pool:
        with pool.connection() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(4217)")  # one worker migrates at a time
            conn.execute((HERE / "schema.sql").read_text(encoding="utf-8"))
        app.state.pool = pool
        yield


app = FastAPI(title="Payments Ledger", version="1.0.0", lifespan=lifespan,
              description="Double-entry ledger with idempotent transfers. Amounts are in minor units.")


@app.exception_handler(service.LedgerError)
def ledger_error(_: Request, e: service.LedgerError):
    return JSONResponse({"code": e.code, "message": e.message}, status_code=e.status)


# scope="function": commit before the response is sent, so a 201 always means "stored".
def db(request: Request):
    with request.app.state.pool.connection() as conn:
        yield conn


Db = Annotated[Connection, Depends(db, scope="function")]
Key = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=200)]


class AccountIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    currency: str = Field(pattern="^[A-Z]{3}$", examples=["AED"])


class Account(AccountIn):
    id: UUID
    is_external: bool
    balance: int
    created_at: datetime


class TransferIn(BaseModel):
    from_account: UUID
    to_account: UUID
    amount: int = Field(gt=0, le=MAX_AMOUNT, strict=True, description="Minor units: 1050 = 10.50 AED")
    currency: str = Field(pattern="^[A-Z]{3}$", examples=["AED"])
    description: str = Field(default="", max_length=200)


class Transfer(TransferIn):
    id: UUID
    idempotency_key: str
    reverses: UUID | None
    created_at: datetime


class Entry(BaseModel):
    id: int
    transfer_id: UUID
    amount: int
    balance_after: int
    description: str
    created_at: datetime


@app.post("/api/accounts", status_code=201, response_model=Account)
def create_account(body: AccountIn, conn: Db):
    return service.create_account(conn, body.name, body.currency)


@app.get("/api/accounts", response_model=list[Account])
def list_accounts(conn: Db):
    return conn.execute("SELECT * FROM accounts ORDER BY is_external, created_at, id LIMIT 200").fetchall()


@app.get("/api/accounts/{account_id}", response_model=Account)
def get_account(account_id: UUID, conn: Db):
    return service.get_account(conn, account_id)


@app.get("/api/accounts/{account_id}/entries", response_model=list[Entry])
def list_entries(account_id: UUID, conn: Db, before: int | None = None,
                 limit: Annotated[int, Query(ge=1, le=100)] = 50):
    """Newest first. Pass the last id you received as `before` to get the next page."""
    service.get_account(conn, account_id)
    return conn.execute(
        "SELECT e.*, t.description FROM entries e JOIN transfers t ON t.id = e.transfer_id "
        "WHERE e.account_id = %s AND (%s::bigint IS NULL OR e.id < %s) ORDER BY e.id DESC LIMIT %s",
        (account_id, before, before, limit),
    ).fetchall()


def _reply(result: tuple[dict, bool], response: Response) -> dict:
    row, replayed = result
    if replayed:
        response.status_code = 200
        response.headers["Idempotent-Replayed"] = "true"
    return row


@app.post("/api/transfers", status_code=201, response_model=Transfer)
def create_transfer(body: TransferIn, key: Key, conn: Db, response: Response):
    return _reply(service.transfer(conn, key, body.from_account, body.to_account, body.amount,
                                   body.currency, body.description), response)


@app.get("/api/transfers", response_model=list[Transfer])
def list_transfers(conn: Db, limit: Annotated[int, Query(ge=1, le=100)] = 25):
    return conn.execute("SELECT * FROM transfers ORDER BY created_at DESC, id LIMIT %s", (limit,)).fetchall()


@app.get("/api/transfers/{transfer_id}", response_model=Transfer)
def get_transfer(transfer_id: UUID, conn: Db):
    return service.get_transfer(conn, transfer_id)


@app.post("/api/transfers/{transfer_id}/reverse", status_code=201, response_model=Transfer)
def reverse_transfer(transfer_id: UUID, key: Key, conn: Db, response: Response):
    return _reply(service.reverse(conn, key, transfer_id), response)


@app.get("/api/audit")
def audit(conn: Db):
    return service.audit(conn)


@app.get("/api/health")
def health(conn: Db):
    conn.execute("SELECT 1")
    return {"status": "ok"}


@app.get("/", include_in_schema=False)
def index():
    return FileResponse(HERE / "static" / "index.html")
