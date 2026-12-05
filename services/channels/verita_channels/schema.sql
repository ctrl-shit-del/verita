-- Channel-layer tables. Apply as admin; the app connects as verita_app (see ledger schema).

CREATE TABLE IF NOT EXISTS conversations (
    tenant_id          text NOT NULL,
    channel            text NOT NULL,
    user_key           text NOT NULL,
    customer_id        text NOT NULL,
    session            jsonb NOT NULL,
    awaiting_code_for  text,
    updated_at         timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, channel, user_key)
);

CREATE TABLE IF NOT EXISTS watch_refs (
    tenant_id  text NOT NULL,
    reference  text NOT NULL,
    channel    text NOT NULL,
    user_key   text NOT NULL,
    PRIMARY KEY (tenant_id, reference)
);

-- One-time codes are stored only as salted PBKDF2 hashes.
CREATE TABLE IF NOT EXISTS otp_challenges (
    tenant_id   text NOT NULL,
    request_id  text NOT NULL,
    phone       text NOT NULL,
    salt        text NOT NULL,
    digest      text NOT NULL,
    expires     double precision NOT NULL,
    attempts    integer NOT NULL DEFAULT 0,
    PRIMARY KEY (tenant_id, request_id)
);

CREATE TABLE IF NOT EXISTS widget_outbox (
    id          bigserial PRIMARY KEY,
    tenant_id   text NOT NULL,
    user_key    text NOT NULL,
    message     jsonb NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS widget_outbox_user ON widget_outbox (tenant_id, user_key, id);

DO $$
DECLARE t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['conversations', 'watch_refs', 'otp_challenges', 'widget_outbox'] LOOP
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

GRANT SELECT, INSERT, UPDATE, DELETE ON conversations, watch_refs, otp_challenges, widget_outbox TO verita_app;
GRANT USAGE, SELECT ON SEQUENCE widget_outbox_id_seq TO verita_app;

-- Email threads and inbound message ids (Phase 1c)
CREATE TABLE IF NOT EXISTS email_threads (
    tenant_id        text NOT NULL,
    address          text NOT NULL,
    subject          text NOT NULL DEFAULT '',
    last_message_id  text NOT NULL DEFAULT '',
    refs             jsonb NOT NULL DEFAULT '[]',
    PRIMARY KEY (tenant_id, address)
);
CREATE TABLE IF NOT EXISTS email_seen (
    tenant_id   text NOT NULL,
    message_id  text NOT NULL,
    seen_at     timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, message_id)
);
DO $$
DECLARE t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['email_threads', 'email_seen'] LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
        EXECUTE format('DROP POLICY IF EXISTS tenant_isolation ON %I', t);
        EXECUTE format(
            'CREATE POLICY tenant_isolation ON %I USING (tenant_id = current_setting(''verita.tenant_id'', true)) '
            'WITH CHECK (tenant_id = current_setting(''verita.tenant_id'', true))', t);
    END LOOP;
END $$;
GRANT SELECT, INSERT, UPDATE ON email_threads, email_seen TO verita_app;
