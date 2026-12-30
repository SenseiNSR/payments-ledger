"""Run the app with a private local PostgreSQL and sample data. No install or Docker needed.

    pip install -r requirements-dev.txt
    python scripts/dev.py            ->  http://localhost:8010
"""
import os
import sys
from pathlib import Path

import pgserver
import uvicorn
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

SAMPLE = [("Layla Haddad", 1_250_000), ("Omar Trading LLC", 8_400_000), ("Noor Cafe", 312_575)]
PAYMENTS = [(1, 0, 1_850_000, "December salary"), (0, 2, 4_250, "Lunch"), (0, 1, 120_000, "Office chair"),
            (2, 1, 98_400, "Coffee beans, invoice 1042")]


def seed(app):
    with TestClient(app) as c:
        if c.get("/api/accounts").json():
            return

        def send(source, target, amount, text, key):
            c.post("/api/transfers", headers={"Idempotency-Key": f"seed-{key}"}, json={
                "from_account": source, "to_account": target, "amount": amount, "currency": "AED",
                "description": text}).raise_for_status()

        ids = [c.post("/api/accounts", json={"name": n, "currency": "AED"}).json()["id"] for n, _ in SAMPLE]
        ext = next(a["id"] for a in c.get("/api/accounts").json() if a["is_external"])
        for i, (_, funds) in enumerate(SAMPLE):
            send(ext, ids[i], funds, "Opening deposit", f"open-{i}")
        for i, (a, b, amount, text) in enumerate(PAYMENTS):
            send(ids[a], ids[b], amount, text, f"pay-{i}")


if __name__ == "__main__":
    data = Path(os.environ.get("LEDGER_DATA", Path.home() / ".payments-ledger-dev"))
    server = pgserver.get_server(data, cleanup_mode="stop")
    os.environ["DATABASE_URL"] = server.get_uri()
    from ledger.app import app
    seed(app)
    uvicorn.run(app, port=int(os.environ.get("PORT", 8010)))
