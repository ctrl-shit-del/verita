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

-- One open request per target (ActionSpec.exclusive_on). The states match verita_gateway.models.HOLDING_STATES.
ALTER TABLE requests ADD COLUMN IF NOT EXISTS exclusive_key text;
CREATE UNIQUE INDEX IF NOT EXISTS requests_one_open_per_target ON requests (tenant_id, exclusive_key)
    WHERE exclusive_key IS NOT NULL
      AND state IN ('awaiting_step_up', 'awaiting_approval', 'authorized', 'executing', 'needs_reconciliation');

-- Adding up what was already paid back on one target reads every request for that action.
CREATE INDEX IF NOT EXISTS requests_by_action ON requests (tenant_id, (record->'request'->>'action'), state);

CREATE TABLE IF NOT EXISTS idempotency (
    tenant_id   text NOT NULL,
    key         text NOT NULL,
    request_id  text NOT NULL,
    result      jsonb NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, key)
);

-- Signed events from providers, so one that is sent again changes nothing. The body's hash is what the signature
-- covers; the event id comes in a header that isn't signed.
CREATE TABLE IF NOT EXISTS webhook_events (
    tenant_id    text NOT NULL,
    provider     text NOT NULL,
    body_sha256  text NOT NULL,
    event_id     text,
    done         boolean NOT NULL DEFAULT false,
    claimed_at   timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, provider, body_sha256),
    UNIQUE (tenant_id, provider, event_id)
);

CREATE TABLE IF NOT EXISTS token_nonces (
    jti  text PRIMARY KEY,
    exp  bigint NOT NULL
);

DO $$
DECLARE t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['evidence_head', 'evidence', 'evidence_payload', 'requests', 'idempotency',
                             'webhook_events'] LOOP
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
GRANT SELECT, INSERT, UPDATE, DELETE ON webhook_events TO verita_app;
GRANT DELETE ON token_nonces TO verita_app;
-- Evidence rows are append-only for the application: no UPDATE or DELETE on evidence.
REVOKE UPDATE, DELETE ON evidence FROM verita_app;

-- Governance: kill switch, published policy versions, policy proposals (Phase 1c).
CREATE TABLE IF NOT EXISTS kill_switch (
    tenant_id  text NOT NULL,
    action     text NOT NULL,
    set_by     text NOT NULL,
    set_at     timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, action)
);
CREATE TABLE IF NOT EXISTS governance_epoch (
    tenant_id  text PRIMARY KEY,
    epoch      bigint NOT NULL
);
CREATE TABLE IF NOT EXISTS published_policies (
    seq           bigserial PRIMARY KEY,
    tenant_id     text NOT NULL,
    action        text NOT NULL,
    version       text NOT NULL,
    content_hash  text NOT NULL,
    source        text NOT NULL,
    published_by  text NOT NULL,
    published_at  timestamptz NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, action, version)
);
-- Approval limits: one row per published version, and the changes waiting for a second person.
CREATE TABLE IF NOT EXISTS approver_settings (
    tenant_id     text NOT NULL,
    version       integer NOT NULL,
    doc           jsonb NOT NULL,
    published_by  text NOT NULL,
    published_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, version)
);
CREATE TABLE IF NOT EXISTS approver_proposals (
    tenant_id   text NOT NULL,
    id          text NOT NULL,
    status      text NOT NULL,
    doc         jsonb NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, id)
);
-- People who signed in and could review; break-glass is refused while another of them could confirm.
CREATE TABLE IF NOT EXISTS reviewers_seen (
    tenant_id  text NOT NULL,
    person     text NOT NULL,
    seen_at    timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, person)
);
CREATE TABLE IF NOT EXISTS policy_proposals (
    tenant_id   text NOT NULL,
    id          text NOT NULL,
    status      text NOT NULL,
    doc         jsonb NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, id)
);

DO $$
DECLARE t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['kill_switch', 'governance_epoch', 'published_policies', 'policy_proposals',
                             'approver_settings', 'approver_proposals', 'reviewers_seen'] LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
        EXECUTE format('DROP POLICY IF EXISTS tenant_isolation ON %I', t);
        EXECUTE format(
            'CREATE POLICY tenant_isolation ON %I USING (tenant_id = current_setting(''verita.tenant_id'', true)) '
            'WITH CHECK (tenant_id = current_setting(''verita.tenant_id'', true))', t);
    END LOOP;
END $$;

GRANT SELECT, INSERT, DELETE ON kill_switch TO verita_app;
GRANT SELECT, INSERT, UPDATE ON governance_epoch, policy_proposals, approver_proposals, reviewers_seen TO verita_app;
GRANT SELECT, INSERT ON published_policies, approver_settings TO verita_app;  -- history is append-only
GRANT USAGE ON SEQUENCE published_policies_seq_seq TO verita_app;
