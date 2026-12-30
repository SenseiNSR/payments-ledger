"""Core ledger operations. Each function runs inside the caller's transaction."""
import hashlib
import json
from uuid import UUID

from psycopg import Connection


class LedgerError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def create_account(conn: Connection, name: str, currency: str) -> dict:
    # Every currency has one external account, the source and destination of outside money.
    conn.execute(
        "INSERT INTO accounts (name, currency, is_external) VALUES (%s, %s, true) "
        "ON CONFLICT (currency) WHERE is_external DO NOTHING",
        (f"External {currency}", currency),
    )
    return conn.execute(
        "INSERT INTO accounts (name, currency) VALUES (%s, %s) RETURNING *", (name, currency)
    ).fetchone()


def get_account(conn: Connection, account_id: UUID) -> dict:
    row = conn.execute("SELECT * FROM accounts WHERE id = %s", (account_id,)).fetchone()
    if not row:
        raise LedgerError(404, "account_not_found", "Account not found")
    return row


def get_transfer(conn: Connection, transfer_id: UUID) -> dict:
    row = conn.execute("SELECT * FROM transfers WHERE id = %s", (transfer_id,)).fetchone()
    if not row:
        raise LedgerError(404, "transfer_not_found", "Transfer not found")
    return row


def _hash(**request) -> str:
    return hashlib.sha256(json.dumps(request, sort_keys=True, default=str).encode()).hexdigest()


def transfer(
    conn: Connection, key: str, source: UUID, target: UUID, amount: int, currency: str,
    description: str = "", reverses: UUID | None = None,
) -> tuple[dict, bool]:
    """Move money. Returns (transfer, replayed)."""
    if source == target:
        raise LedgerError(422, "same_account", "Source and destination must be different accounts")
    request_hash = _hash(source=source, target=target, amount=amount, currency=currency,
                         description=description, reverses=reverses)

    # Lock both rows in a fixed order, so opposite transfers (A->B and B->A) cannot deadlock.
    rows = conn.execute(
        "SELECT * FROM accounts WHERE id = ANY(%s) ORDER BY id FOR UPDATE", ([source, target],)
    ).fetchall()
    accounts = {r["id"]: r for r in rows}
    if len(accounts) != 2:
        raise LedgerError(404, "account_not_found", "Account not found")

    # Claim the key. A concurrent request with the same key waits here until the first finishes.
    row = conn.execute(
        "INSERT INTO transfers (idempotency_key, request_hash, from_account, to_account, amount, "
        "currency, description, reverses) VALUES (%s,%s,%s,%s,%s,%s,%s,%s) "
        "ON CONFLICT DO NOTHING RETURNING *",
        (key, request_hash, source, target, amount, currency, description, reverses),
    ).fetchone()
    if row is None:
        existing = conn.execute(
            "SELECT * FROM transfers WHERE idempotency_key = %s", (key,)
        ).fetchone()
        if existing is None:  # the conflict was on `reverses`, not on the key
            raise LedgerError(409, "already_reversed", "This transfer has already been reversed")
        if existing["request_hash"] != request_hash:
            raise LedgerError(422, "key_reused", "Idempotency key was already used for a different request")
        return existing, True

    if any(a["currency"] != currency for a in accounts.values()):
        raise LedgerError(422, "currency_mismatch", f"Both accounts must hold {currency}")
    src = accounts[source]
    if not src["is_external"] and src["balance"] < amount:
        raise LedgerError(409, "insufficient_funds", f"{src['name']} does not have enough money")

    for account_id, delta in ((source, -amount), (target, amount)):
        balance = conn.execute(
            "UPDATE accounts SET balance = balance + %s WHERE id = %s RETURNING balance",
            (delta, account_id),
        ).fetchone()["balance"]
        conn.execute(
            "INSERT INTO entries (transfer_id, account_id, amount, balance_after) VALUES (%s,%s,%s,%s)",
            (row["id"], account_id, delta, balance),
        )
    return row, False


def reverse(conn: Connection, key: str, transfer_id: UUID) -> tuple[dict, bool]:
    t = get_transfer(conn, transfer_id)
    if t["reverses"]:
        raise LedgerError(422, "is_reversal", "A reversal cannot itself be reversed")
    return transfer(conn, key, t["to_account"], t["from_account"], t["amount"], t["currency"],
                    f"Reversal: {t['description'] or 'transfer'}"[:200], reverses=t["id"])


def audit(conn: Connection) -> dict:
    """Recompute the books from raw entries and compare them with the cached balances."""
    row = conn.execute("""
        SELECT (SELECT count(*) FROM accounts)  AS accounts,
               (SELECT count(*) FROM transfers) AS transfers,
               (SELECT count(*) FROM entries)   AS entries,
               (SELECT coalesce(sum(amount), 0)::bigint FROM entries) AS entries_total,
               (SELECT count(*) FROM (
                    SELECT a.id FROM accounts a LEFT JOIN entries e ON e.account_id = a.id
                    GROUP BY a.id HAVING a.balance <> coalesce(sum(e.amount), 0)) d) AS drifted_accounts,
               (SELECT count(*) FROM (
                    SELECT t.id FROM transfers t LEFT JOIN entries e ON e.transfer_id = t.id
                    GROUP BY t.id HAVING count(e.id) <> 2 OR sum(e.amount) <> 0) u) AS unbalanced_transfers
    """).fetchone()
    row["ok"] = not (row["entries_total"] or row["drifted_accounts"] or row["unbalanced_transfers"])
    return row
