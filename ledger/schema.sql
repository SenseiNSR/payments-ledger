-- Money is stored as integers in minor units (fils, cents). Never floats.
CREATE TABLE IF NOT EXISTS accounts (
    id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name           text        NOT NULL CHECK (length(name) BETWEEN 1 AND 80),
    currency       char(3)     NOT NULL CHECK (currency ~ '^[A-Z]{3}$'),
    is_external    boolean     NOT NULL DEFAULT false,  -- the outside world: may go negative
    balance        bigint      NOT NULL DEFAULT 0,      -- cached; must equal SUM(entries.amount)
    created_at     timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT no_overdraft CHECK (is_external OR balance >= 0)
);
CREATE UNIQUE INDEX IF NOT EXISTS one_external_per_currency ON accounts (currency) WHERE is_external;

CREATE TABLE IF NOT EXISTS transfers (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    idempotency_key text        NOT NULL UNIQUE CHECK (length(idempotency_key) BETWEEN 1 AND 200),
    request_hash    text        NOT NULL,
    from_account    uuid        NOT NULL REFERENCES accounts (id),
    to_account      uuid        NOT NULL REFERENCES accounts (id),
    amount          bigint      NOT NULL CHECK (amount > 0),
    currency        char(3)     NOT NULL,
    description     text        NOT NULL DEFAULT '',
    reverses        uuid        UNIQUE REFERENCES transfers (id),  -- UNIQUE: reversible once only
    created_at      timestamptz NOT NULL DEFAULT now(),
    CHECK (from_account <> to_account)
);
CREATE INDEX IF NOT EXISTS transfers_recent ON transfers (created_at DESC);

CREATE TABLE IF NOT EXISTS entries (
    id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    transfer_id   uuid        NOT NULL REFERENCES transfers (id),
    account_id    uuid        NOT NULL REFERENCES accounts (id),
    amount        bigint      NOT NULL CHECK (amount <> 0),  -- negative = debit, positive = credit
    balance_after bigint      NOT NULL,
    created_at    timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS entries_by_account ON entries (account_id, id DESC);
CREATE INDEX IF NOT EXISTS entries_by_transfer ON entries (transfer_id);

-- History is append-only: corrections are made with a reversal, never an edit.
CREATE OR REPLACE FUNCTION forbid_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '% is append-only', TG_TABLE_NAME;
END $$;
CREATE OR REPLACE TRIGGER entries_append_only BEFORE UPDATE OR DELETE ON entries
    FOR EACH ROW EXECUTE FUNCTION forbid_change();
CREATE OR REPLACE TRIGGER transfers_append_only BEFORE UPDATE OR DELETE ON transfers
    FOR EACH ROW EXECUTE FUNCTION forbid_change();

-- Checked at COMMIT: every transfer has exactly two entries that sum to zero.
CREATE OR REPLACE FUNCTION check_balanced() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    tid uuid := CASE WHEN TG_TABLE_NAME = 'transfers' THEN (to_jsonb(NEW)->>'id')::uuid
                     ELSE (to_jsonb(NEW)->>'transfer_id')::uuid END;
    n int;
    total bigint;
BEGIN
    SELECT count(*), coalesce(sum(amount), 0) INTO n, total FROM entries WHERE transfer_id = tid;
    IF n <> 2 OR total <> 0 THEN
        RAISE EXCEPTION 'transfer % is unbalanced (% entries, sum %)', tid, n, total;
    END IF;
    RETURN NULL;
END $$;
DROP TRIGGER IF EXISTS entries_balanced ON entries;
CREATE CONSTRAINT TRIGGER entries_balanced AFTER INSERT ON entries
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION check_balanced();
DROP TRIGGER IF EXISTS transfers_balanced ON transfers;
CREATE CONSTRAINT TRIGGER transfers_balanced AFTER INSERT ON transfers
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION check_balanced();
