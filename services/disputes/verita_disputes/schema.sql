-- Dispute cases and shadow-mode decisions (Phase 2a). Requires the verita_app role (ledger schema).
CREATE TABLE IF NOT EXISTS dispute_cases (
    tenant_id  text NOT NULL,
    case_id    text NOT NULL,
    utr        text NOT NULL,
    status     text NOT NULL,
    due        date,
    doc        jsonb NOT NULL,
    PRIMARY KEY (tenant_id, case_id),
    UNIQUE (tenant_id, utr)
);
CREATE TABLE IF NOT EXISTS dispute_shadow (
    seq        bigserial PRIMARY KEY,
    tenant_id  text NOT NULL,
    case_id    text NOT NULL,
    doc        jsonb NOT NULL
);
-- Post-autonomy checks (Phase 2c): sampled automatic decisions and the verdicts on them.
CREATE TABLE IF NOT EXISTS dispute_audit (
    seq        bigserial PRIMARY KEY,
    tenant_id  text NOT NULL,
    kind       text NOT NULL CHECK (kind IN ('sample', 'review')),
    request_id text NOT NULL,
    doc        jsonb NOT NULL,
    UNIQUE (tenant_id, kind, request_id)
);
-- Messages to customers about how a case ended (Phase 2d). The key is what stops a second one.
CREATE TABLE IF NOT EXISTS dispute_notices (
    seq        bigserial,
    tenant_id  text NOT NULL,
    case_id    text NOT NULL,
    notice_id  text NOT NULL,  -- outcome:request:channel
    state      text NOT NULL,
    next_at    timestamptz NOT NULL,
    claimed_at timestamptz,
    doc        jsonb NOT NULL,
    PRIMARY KEY (tenant_id, case_id, notice_id)
);
CREATE INDEX IF NOT EXISTS dispute_notices_due ON dispute_notices (tenant_id, next_at)
    WHERE state IN ('queued', 'sending');
DO $$
DECLARE t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['dispute_cases', 'dispute_shadow', 'dispute_audit', 'dispute_notices'] LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
        EXECUTE format('DROP POLICY IF EXISTS tenant_isolation ON %I', t);
        EXECUTE format(
            'CREATE POLICY tenant_isolation ON %I USING (tenant_id = current_setting(''verita.tenant_id'', true)) '
            'WITH CHECK (tenant_id = current_setting(''verita.tenant_id'', true))', t);
    END LOOP;
END $$;
GRANT SELECT, INSERT, UPDATE ON dispute_cases TO verita_app;
GRANT SELECT, INSERT, UPDATE ON dispute_notices TO verita_app;
GRANT USAGE ON SEQUENCE dispute_notices_seq_seq TO verita_app;
GRANT SELECT, INSERT ON dispute_shadow TO verita_app;  -- shadow decisions are append-only
GRANT USAGE ON SEQUENCE dispute_shadow_seq_seq TO verita_app;
GRANT SELECT, INSERT ON dispute_audit TO verita_app;  -- append-only, like shadow decisions
GRANT USAGE ON SEQUENCE dispute_audit_seq_seq TO verita_app;
