"""Integration tests for LedgerFlow double-entry invariants and idempotency."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

from fastapi.testclient import TestClient


def _make_client(tmp_path: Path) -> TestClient:
    db_file = tmp_path / "test_ledger.db"
    os.environ["DATABASE_URL"] = f"sqlite:///{db_file.as_posix()}"
    os.environ["JWT_SECRET"] = "test-jwt-secret-key-12345"
    from app.db import init_db
    from app.main import app

    init_db()
    return TestClient(app)


def test_double_entry_flow_and_idempotency(tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    assert client.get("/health").status_code == 200

    reg = client.post("/auth/register", json={"username": "alice", "password": "StrongPassword!1"})
    assert reg.status_code == 201
    token = reg.json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}

    cash = client.post("/accounts", json={"name": "Cash", "kind": "ASSET"}, headers=headers).json()
    food = client.post("/accounts", json={"name": "Food", "kind": "EXPENSE"}, headers=headers).json()

    # Unbalanced entry rejected
    bad = client.post(
        "/entries",
        json={"description": "Broken", "postings": [{"account_id": cash["id"], "amount_minor": -500}, {"account_id": food["id"], "amount_minor": 400}]},
        headers=headers,
    )
    assert bad.status_code == 422

    # Balanced entry with idempotency key
    payload = {
        "description": "Lunch",
        "postings": [
            {"account_id": food["id"], "amount_minor": 25000},
            {"account_id": cash["id"], "amount_minor": -25000},
        ],
    }
    first = client.post("/entries", json=payload, headers={**headers, "Idempotency-Key": "lunch-001"})
    replay = client.post("/entries", json=payload, headers={**headers, "Idempotency-Key": "lunch-001"})
    assert first.status_code == 201 and first.json()["replayed"] is False
    assert replay.status_code == 201 and replay.json()["replayed"] is True
    assert first.json()["id"] == replay.json()["id"]

    tb = client.get("/trial-balance", headers=headers).json()
    assert tb["balanced"] is True
    assert tb["net_minor"] == 0
    balances = {a["name"]: a["balance_minor"] for a in tb["accounts"]}
    assert balances == {"Cash": -25000, "Food": 25000}


def test_cross_user_isolation(tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    t1 = client.post("/auth/register", json={"username": "user_one", "password": "Password123!"}).json()["access_token"]
    t2 = client.post("/auth/register", json={"username": "user_two", "password": "Password123!"}).json()["access_token"]
    acc1 = client.post("/accounts", json={"name": "Bank", "kind": "ASSET"}, headers={"Authorization": f"Bearer {t1}"}).json()
    acc2 = client.post("/accounts", json={"name": "Rent", "kind": "EXPENSE"}, headers={"Authorization": f"Bearer {t2}"}).json()

    resp = client.post(
        "/entries",
        json={"description": "Attack", "postings": [{"account_id": acc1["id"], "amount_minor": -100}, {"account_id": acc2["id"], "amount_minor": 100}]},
        headers={"Authorization": f"Bearer {t2}"},
    )
    assert resp.status_code == 404
