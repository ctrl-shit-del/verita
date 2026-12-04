-- Verita ledger schema. Apply as an admin role; the application connects as verita_app,
-- which is not the table owner and has no BYPASSRLS, so row-level security always applies.

CREATE TABLE IF NOT EXISTS evidence_head (
    tenant_id  text PRIMARY KEY,
    seq        bigint NOT NULL,
    head_hash  text   NOT NULL
);

CREATE TABLE IF NOT EXISTS evidence (
    tenant_id     text   NOT NULL,
    seq           bigint NOT NULL,
    kind          text   NOT NULL,
    request_id    text   NOT NULL,
    payload_hash  text   NOT NULL,
    prev_hash     text   NOT NULL,
    hash          text   NOT NULL,
    ts            text   NOT NULL,
    PRIMARY KEY (tenant_id, seq)
);

-- Payloads are kept apart from the chain so they can be erased without breaking it.
CREATE TABLE IF NOT EXISTS evidence_payload (
    tenant_id  text   NOT NULL,
    seq        bigint NOT NULL,
    payload    jsonb  NOT NULL,
    PRIMARY KEY (tenant_id, seq)
);

CREATE TABLE IF NOT EXISTS requests (
    tenant_id   text NOT NULL,
    request_id  text NOT NULL,
    state       text NOT NULL,
    record      jsonb NOT NULL,
    updated_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, request_id)
);

CREATE TABLE IF NOT EXISTS idempotency (
    tenant_id   text NOT NULL,
    key         text NOT NULL,
    request_id  text NOT NULL,
    result      jsonb NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, key)
);

CREATE TABLE IF NOT EXISTS token_nonces (
    jti  text PRIMARY KEY,
    exp  bigint NOT NULL
);

DO $$
DECLARE t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['evidence_head', 'evidence', 'evidence_payload', 'requests', 'idempotency'] LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
        EXECUTE format('DROP POLICY IF EXISTS tenant_isolation ON %I', t);
        EXECUTE format(
            'CREATE POLICY tenant_isolation ON %I USING (tenant_id = current_setting(''verita.tenant_id'', true)) '
            'WITH CHECK (tenant_id = current_setting(''verita.tenant_id'', true))', t);
    END LOOP;
END $$;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'verita_app') THEN
        CREATE ROLE verita_app LOGIN PASSWORD 'verita_app' NOSUPERUSER NOBYPASSRLS;
    END IF;
END $$;

GRANT SELECT, INSERT, UPDATE ON evidence_head, evidence, requests, idempotency, token_nonces TO verita_app;
GRANT SELECT, INSERT, DELETE ON evidence_payload TO verita_app;
GRANT DELETE ON token_nonces TO verita_app;
-- Evidence rows are append-only for the application: no UPDATE or DELETE on evidence.
REVOKE UPDATE, DELETE ON evidence FROM verita_app;
