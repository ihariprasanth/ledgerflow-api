# ledgerflow-api

**Live API:** https://ledgerflow-api-haw8.onrender.com (Free tier — cold starts after idle) · OpenAPI Docs: `/docs` · Health: `/health`

A **Python + FastAPI + SQLite** double-entry personal expense and split ledger REST API enforcing balanced journal postings, **idempotency keys**, **PBKDF2 password hashing**, **HMAC-SHA256 JWT authentication**, and user isolation.

## Problem

Naive expense trackers store mutable balance columns that drift silently on retried requests or partial failures. `ledgerflow-api` stores immutable signed postings where every journal entry must sum to zero inside an explicit SQLite `BEGIN IMMEDIATE` transaction.

## Architecture

```mermaid
flowchart LR
    Client["Client / Swagger UI"] --> API["FastAPI REST API<br/>Bearer JWT + Idempotency-Key"]
    API --> Guard["Invariant Check<br/>sum(postings) == 0 & ownership"]
    Guard --> DB[("SQLite<br/>users · accounts · journal_entries · postings")]
    API --> TB["/trial-balance<br/>Real-time net == 0 check"]
```

## Setup & Tests

```bash
pip install -r requirements.txt
cp .env.example .env
uvicorn app.main:app --reload
# Interactive OpenAPI docs at http://127.0.0.1:8000/docs
```

Run automated tests:

```bash
pytest -v
```

## Deployment Note (Free Tier)

Configured via `render.yaml` for **Render free Web Service**.
- Free Render services spin down after inactivity (cold-start delay ~30–60s).
- Local SQLite file storage on Render's free tier is ephemeral and resets on redeploy/restart; switch `DATABASE_URL` to a persistent database for production data.

## License

MIT License — see [LICENSE](LICENSE).
