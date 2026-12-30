import os
import uuid

import psycopg
import pytest
from fastapi.testclient import TestClient


@pytest.fixture(scope="session")
def client(tmp_path_factory):
    # CI supplies a real PostgreSQL service; locally pgserver starts a private one.
    if "TEST_DATABASE_URL" in os.environ:
        os.environ["DATABASE_URL"] = os.environ["TEST_DATABASE_URL"]
        server = None
    else:
        import pgserver
        server = pgserver.get_server(tmp_path_factory.mktemp("pg"), cleanup_mode="stop")
        os.environ["DATABASE_URL"] = server.get_uri()
    from ledger.app import app
    with TestClient(app) as c:
        yield c
    if server:
        server.cleanup()


@pytest.fixture
def sql(client):
    with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as conn:
        yield conn


@pytest.fixture
def bank(client):
    return Bank(client)


class Bank:
    def __init__(self, client):
        self.client = client

    def account(self, funds=0, currency="AED", name="Test"):
        a = self.client.post("/api/accounts", json={"name": name, "currency": currency}).json()
        if funds:
            ext = next(x for x in self.client.get("/api/accounts").json()
                       if x["is_external"] and x["currency"] == currency)
            assert self.send(ext["id"], a["id"], funds, currency=currency).status_code == 201
        return a["id"]

    def send(self, source, target, amount, key=None, currency="AED", description=""):
        return self.client.post("/api/transfers", headers={"Idempotency-Key": key or str(uuid.uuid4())},
                                json={"from_account": source, "to_account": target, "amount": amount,
                                      "currency": currency, "description": description})

    def reverse(self, transfer_id, key=None):
        return self.client.post(f"/api/transfers/{transfer_id}/reverse",
                                headers={"Idempotency-Key": key or str(uuid.uuid4())})

    def balance(self, account):
        return self.client.get(f"/api/accounts/{account}").json()["balance"]
