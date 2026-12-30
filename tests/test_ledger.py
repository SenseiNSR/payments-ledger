import uuid
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest


@pytest.fixture(autouse=True)
def books_balance_after_every_test(client):
    yield
    assert client.get("/api/audit").json()["ok"]


def test_transfer_moves_money_and_writes_two_entries(bank, client):
    a, b = bank.account(10_000), bank.account()
    r = bank.send(a, b, 2_550, description="Rent")
    assert r.status_code == 201
    assert (bank.balance(a), bank.balance(b)) == (7_450, 2_550)
    entry = client.get(f"/api/accounts/{b}/entries").json()[0]
    assert (entry["amount"], entry["balance_after"], entry["description"]) == (2_550, 2_550, "Rent")


def test_retry_with_same_key_does_not_charge_twice(bank):
    a, b, key = bank.account(1_000), bank.account(), str(uuid.uuid4())
    first, second = bank.send(a, b, 400, key), bank.send(a, b, 400, key)
    assert (first.status_code, second.status_code) == (201, 200)
    assert second.headers["Idempotent-Replayed"] == "true"
    assert first.json() == second.json()
    assert bank.balance(a) == 600


def test_same_key_with_different_request_is_rejected(bank):
    a, b, key = bank.account(1_000), bank.account(), str(uuid.uuid4())
    bank.send(a, b, 400, key)
    r = bank.send(a, b, 500, key)
    assert (r.status_code, r.json()["code"]) == (422, "key_reused")
    assert bank.balance(a) == 600


def test_failed_transfer_leaves_no_trace_and_key_can_be_retried(bank):
    a, b, c, key = bank.account(100), bank.account(), bank.account(1_000), str(uuid.uuid4())
    r = bank.send(a, b, 500, key)
    assert (r.status_code, r.json()["code"]) == (409, "insufficient_funds")
    assert (bank.balance(a), bank.balance(b)) == (100, 0)
    bank.send(c, a, 1_000)
    assert bank.send(a, b, 500, key).status_code == 201


def test_20_simultaneous_retries_charge_once(bank):
    a, b, key = bank.account(1_000), bank.account(), str(uuid.uuid4())
    with ThreadPoolExecutor(20) as pool:
        codes = list(pool.map(lambda _: bank.send(a, b, 100, key).status_code, range(20)))
    assert sorted(codes) == [200] * 19 + [201]
    assert bank.balance(a) == 900


def test_simultaneous_spending_cannot_overdraw(bank):
    a, b = bank.account(1_000), bank.account()
    with ThreadPoolExecutor(20) as pool:
        codes = list(pool.map(lambda _: bank.send(a, b, 100).status_code, range(30)))
    assert (codes.count(201), codes.count(409)) == (10, 20)
    assert (bank.balance(a), bank.balance(b)) == (0, 1_000)


def test_opposite_transfers_do_not_deadlock(bank):
    a, b = bank.account(100_000), bank.account(100_000)
    with ThreadPoolExecutor(20) as pool:
        codes = list(pool.map(lambda i: bank.send(*((a, b) if i % 2 else (b, a)), 10).status_code, range(200)))
    assert set(codes) == {201}
    assert (bank.balance(a), bank.balance(b)) == (100_000, 100_000)


def test_reversal_restores_balances_and_happens_once(bank):
    a, b = bank.account(1_000), bank.account()
    t = bank.send(a, b, 300).json()["id"]
    r = bank.reverse(t)
    assert (r.status_code, r.json()["reverses"]) == (201, t)
    assert (bank.balance(a), bank.balance(b)) == (1_000, 0)
    assert bank.reverse(t).json()["code"] == "already_reversed"
    assert bank.reverse(r.json()["id"]).json()["code"] == "is_reversal"


def test_reversal_fails_if_the_money_is_already_spent(bank):
    a, b, c = bank.account(1_000), bank.account(), bank.account()
    t = bank.send(a, b, 300).json()["id"]
    bank.send(b, c, 300)
    assert bank.reverse(t).json()["code"] == "insufficient_funds"


def test_currency_mismatch_is_rejected(bank):
    a, b = bank.account(1_000, "AED"), bank.account(0, "USD")
    assert bank.send(a, b, 10).json()["code"] == "currency_mismatch"


@pytest.mark.parametrize("amount", [0, -5, 1.5, "10", 10**12 + 1])
def test_bad_amounts_are_rejected(bank, amount):
    a, b = bank.account(1_000), bank.account()
    assert bank.send(a, b, amount).status_code == 422


def test_unknown_same_account_and_missing_key(bank, client):
    a = bank.account(1_000)
    assert bank.send(a, str(uuid.uuid4()), 10).status_code == 404
    assert bank.send(a, a, 10).json()["code"] == "same_account"
    assert client.post("/api/transfers", json={"from_account": a, "to_account": a, "amount": 1,
                                               "currency": "AED"}).status_code == 422


def test_entries_paginate_without_gaps(bank, client):
    a, b = bank.account(1_000), bank.account()
    for _ in range(5):
        bank.send(a, b, 10)
    first = client.get(f"/api/accounts/{b}/entries?limit=3").json()
    rest = client.get(f"/api/accounts/{b}/entries?limit=3&before={first[-1]['id']}").json()
    assert [e["balance_after"] for e in first + rest] == [50, 40, 30, 20, 10]


# The database itself refuses bad writes, even from code that skips the service layer.
def test_database_rejects_history_edits(bank, sql):
    bank.send(bank.account(100), bank.account(), 10)
    for statement in ("UPDATE entries SET amount = 1", "DELETE FROM entries", "DELETE FROM transfers"):
        with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
            sql.execute(statement)


def test_database_rejects_unbalanced_transfer(bank, sql):
    a, b = bank.account(100), bank.account()
    with pytest.raises(psycopg.errors.RaiseException, match="unbalanced"):
        sql.execute("INSERT INTO transfers (idempotency_key, request_hash, from_account, to_account, amount, "
                    "currency) VALUES (%s, 'x', %s, %s, 5, 'AED')", (str(uuid.uuid4()), a, b))


def test_database_rejects_overdraft(bank, sql):
    a = bank.account(100)
    with pytest.raises(psycopg.errors.CheckViolation):
        sql.execute("UPDATE accounts SET balance = -1 WHERE id = %s", (a,))


def test_audit_detects_a_tampered_balance(bank, sql, client):
    a = bank.account(100)
    sql.execute("UPDATE accounts SET balance = 999 WHERE id = %s", (a,))
    report = client.get("/api/audit").json()
    sql.execute("UPDATE accounts SET balance = 100 WHERE id = %s", (a,))
    assert (report["ok"], report["drifted_accounts"]) == (False, 1)


def test_dashboard_and_health(client):
    assert client.get("/api/health").json() == {"status": "ok"}
    assert "Payments Ledger" in client.get("/").text
