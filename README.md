# Payments Ledger

A double-entry ledger that moves money between accounts **without double charges, overdrafts or lost history**, even when many requests arrive at once. FastAPI and PostgreSQL, with a dashboard.

![Dashboard](docs/dashboard.png)

## What it guarantees

| Risk | How it is prevented |
|---|---|
| A retry charges twice | Every transfer needs an `Idempotency-Key`. A repeat returns the original transfer; the same key with different details is refused. |
| Two payments spend the same money | Both accounts are locked with `SELECT ... FOR UPDATE` before the balance is checked. |
| Opposite transfers deadlock | Locks are always taken in the same order. |
| Money appears or disappears | A deferred trigger refuses any commit where a transfer's two entries do not sum to zero. |
| History is edited | Triggers block updates and deletes. Mistakes are fixed with a reversal, allowed once per transfer. |
| Balances drift | `/api/audit` rebuilds every balance from raw entries and compares. |
| Rounding errors | Amounts are integers in minor units, never floats. |

The database enforces the important rules itself, so a bug in the application code cannot break the books.

## Tested under load

22 tests run against real PostgreSQL, including:

- 20 simultaneous retries of one payment charge once
- 30 simultaneous payments from an account with money for 10: exactly 10 succeed
- 200 opposite transfers across 20 threads finish with no deadlock

The books are audited after every test.

## Run it

```bash
docker compose up        # http://localhost:8010, API reference at /docs
```

Without Docker, using a private PostgreSQL and sample data:

```bash
pip install -r requirements-dev.txt
python scripts/dev.py
pytest
```

```bash
curl -X POST localhost:8010/api/transfers \
  -H "Idempotency-Key: order-1042" -H "Content-Type: application/json" \
  -d '{"from_account": "...", "to_account": "...", "amount": 1050, "currency": "AED"}'
```

## Not included

A portfolio project, not a bank. There is no login or per-user access, no currency exchange and no link to real payment networks. Currencies are assumed to have two decimal places in the dashboard.
