"""FastAPI application implementing a double-entry ledger with idempotency keys."""

from __future__ import annotations

import sqlite3
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

from .db import db_conn, init_db
from .security import create_access_token, decode_access_token, hash_password, verify_password

bearer_scheme = HTTPBearer(auto_error=False)


class AuthRequest(BaseModel):
    username: str = Field(min_length=3, max_length=40, pattern=r"^[a-zA-Z0-9_.-]+$")
    password: str = Field(min_length=8, max_length=128)


class AccountCreate(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    kind: Literal["ASSET", "LIABILITY", "INCOME", "EXPENSE"]
    currency: str = Field(default="INR", min_length=3, max_length=3)


class PostingIn(BaseModel):
    account_id: int = Field(gt=0)
    amount_minor: int = Field(description="Signed integer minor units (e.g., paise). Debit +, Credit -.")


class EntryCreate(BaseModel):
    description: str = Field(min_length=1, max_length=200)
    postings: list[PostingIn] = Field(min_length=2)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="LedgerFlow API",
    version="1.0.0",
    description="Double-entry expense & split ledger REST API with balanced-posting invariants and idempotency keys.",
    lifespan=lifespan,
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_current_user(creds: HTTPAuthorizationCredentials | None = Depends(bearer_scheme)) -> dict:
    if creds is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing bearer token")
    try:
        payload = decode_access_token(creds.credentials)
        return {"id": int(payload["sub"]), "username": payload["username"]}
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)) from exc


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "service": "ledgerflow-api"}


@app.post("/auth/register", status_code=status.HTTP_201_CREATED)
def register(body: AuthRequest) -> dict:
    salt, pw_hash = hash_password(body.password)
    with db_conn() as conn:
        try:
            cur = conn.execute(
                "INSERT INTO users (username, password_hash, salt, created_at) VALUES (?, ?, ?, ?)",
                (body.username.lower(), pw_hash, salt, _now_iso()),
            )
            uid = int(cur.lastrowid)
        except sqlite3.IntegrityError as exc:
            raise HTTPException(status_code=409, detail="Username already exists") from exc
    return {"id": uid, "username": body.username.lower(), "access_token": create_access_token(uid, body.username.lower())}


@app.post("/auth/login")
def login(body: AuthRequest) -> dict:
    with db_conn() as conn:
        row = conn.execute(
            "SELECT id, username, password_hash, salt FROM users WHERE username = ?",
            (body.username.lower(),),
        ).fetchone()
    if not row or not verify_password(body.password, row["salt"], row["password_hash"]):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid credentials")
    return {"id": row["id"], "username": row["username"], "access_token": create_access_token(row["id"], row["username"])}


@app.post("/accounts", status_code=status.HTTP_201_CREATED)
def create_account(body: AccountCreate, user: dict = Depends(get_current_user)) -> dict:
    with db_conn() as conn:
        try:
            cur = conn.execute(
                "INSERT INTO accounts (user_id, name, kind, currency, created_at) VALUES (?, ?, ?, ?, ?)",
                (user["id"], body.name.strip(), body.kind, body.currency.upper(), _now_iso()),
            )
            aid = int(cur.lastrowid)
        except sqlite3.IntegrityError as exc:
            raise HTTPException(status_code=409, detail="Account name already exists") from exc
    return {"id": aid, "name": body.name.strip(), "kind": body.kind, "currency": body.currency.upper(), "balance_minor": 0}


@app.get("/accounts")
def list_accounts(user: dict = Depends(get_current_user)) -> list[dict]:
    with db_conn() as conn:
        rows = conn.execute(
            """
            SELECT a.id, a.name, a.kind, a.currency, COALESCE(SUM(p.amount_minor), 0) AS balance_minor
            FROM accounts a
            LEFT JOIN postings p ON p.account_id = a.id
            WHERE a.user_id = ?
            GROUP BY a.id
            ORDER BY a.id
            """,
            (user["id"],),
        ).fetchall()
    return [dict(r) for r in rows]


@app.post("/entries", status_code=status.HTTP_201_CREATED)
def create_entry(
    body: EntryCreate,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user: dict = Depends(get_current_user),
) -> dict:
    if any(p.amount_minor == 0 for p in body.postings):
        raise HTTPException(status_code=422, detail="Posting amount_minor must be non-zero")
    if sum(p.amount_minor for p in body.postings) != 0:
        raise HTTPException(status_code=422, detail="Unbalanced journal entry: postings must sum to 0")

    with db_conn() as conn:
        # Serialize the idempotency lookup with insertion across writers.
        conn.execute("BEGIN IMMEDIATE")
        try:
            if idempotency_key:
                existing = conn.execute(
                    "SELECT id, description, posted_at FROM journal_entries WHERE user_id = ? AND idempotency_key = ?",
                    (user["id"], idempotency_key),
                ).fetchone()
                if existing:
                    posts = conn.execute(
                        "SELECT account_id, amount_minor FROM postings WHERE entry_id = ? ORDER BY id",
                        (existing["id"],),
                    ).fetchall()
                    result = {**dict(existing), "idempotency_key": idempotency_key, "replayed": True, "postings": [dict(p) for p in posts]}
                    conn.execute("COMMIT")
                    return result

            account_ids = {p.account_id for p in body.postings}
            placeholders = ",".join("?" for _ in account_ids)
            owned = conn.execute(
                f"SELECT id FROM accounts WHERE user_id = ? AND id IN ({placeholders})",
                [user["id"], *account_ids],
            ).fetchall()
            if len(owned) != len(account_ids):
                raise HTTPException(status_code=404, detail="One or more accounts not found for user")

            posted_at = _now_iso()
            cur = conn.execute(
                "INSERT INTO journal_entries (user_id, description, idempotency_key, posted_at) VALUES (?, ?, ?, ?)",
                (user["id"], body.description.strip(), idempotency_key, posted_at),
            )
            entry_id = int(cur.lastrowid)
            conn.executemany(
                "INSERT INTO postings (entry_id, account_id, amount_minor) VALUES (?, ?, ?)",
                [(entry_id, p.account_id, p.amount_minor) for p in body.postings],
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    return {
        "id": entry_id,
        "description": body.description.strip(),
        "idempotency_key": idempotency_key,
        "posted_at": posted_at,
        "replayed": False,
        "postings": [p.model_dump() for p in body.postings],
    }


@app.get("/entries")
def list_entries(
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    user: dict = Depends(get_current_user),
) -> dict:
    with db_conn() as conn:
        total = conn.execute("SELECT COUNT(*) AS c FROM journal_entries WHERE user_id = ?", (user["id"],)).fetchone()["c"]
        rows = conn.execute(
            "SELECT id, description, idempotency_key, posted_at FROM journal_entries WHERE user_id = ? ORDER BY id DESC LIMIT ? OFFSET ?",
            (user["id"], limit, offset),
        ).fetchall()
        items = []
        for r in rows:
            posts = conn.execute(
                "SELECT account_id, amount_minor FROM postings WHERE entry_id = ? ORDER BY id",
                (r["id"],),
            ).fetchall()
            items.append({**dict(r), "postings": [dict(p) for p in posts]})
    return {"total": total, "limit": limit, "offset": offset, "items": items}


@app.get("/trial-balance")
def trial_balance(user: dict = Depends(get_current_user)) -> dict:
    accounts = list_accounts(user)
    net = sum(a["balance_minor"] for a in accounts)
    return {"balanced": net == 0, "net_minor": net, "accounts": accounts}
