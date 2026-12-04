-- NightWatch schema. Postgres is the only stateful dependency: state, queue
-- (FOR UPDATE SKIP LOCKED), per-org locks (advisory), tool cache, effect ledger.

CREATE TABLE IF NOT EXISTS incidents (
    id                  bigserial PRIMARY KEY,
    org                 text        NOT NULL DEFAULT 'default',
    status              text        NOT NULL DEFAULT 'new',
        -- new | queued | dispatched | running | investigated | unfinished | merged | abandoned
    severity            text,
    service             text,
    title               text,
    opened_at           timestamptz NOT NULL DEFAULT clock_timestamp(),
    last_alert_at       timestamptz NOT NULL DEFAULT clock_timestamp(),
    alert_count         int         NOT NULL DEFAULT 1,
    queue_reason        text,       -- window_budget|at_capacity|hour_budget|queue_ahead|start_failed
    queued_at           timestamptz,
    dispatched_at       timestamptz,
    start_attempts      int         NOT NULL DEFAULT 0,
    unfinished_reason   text,       -- time_limit|stalled|error|interrupted
    continuation_count  int         NOT NULL DEFAULT 0,
    merged_into         bigint REFERENCES incidents(id),
    recurrence_of       bigint REFERENCES incidents(id),
    queued_request      jsonb,
    summary             text,
    report_uri          text,
    report              jsonb
);
CREATE INDEX IF NOT EXISTS incidents_status_idx ON incidents (org, status);

CREATE TABLE IF NOT EXISTS alerts (
    id               bigserial PRIMARY KEY,
    org              text        NOT NULL DEFAULT 'default',
    source           text        NOT NULL,
    source_alert_id  text        NOT NULL,
    received_at      timestamptz NOT NULL DEFAULT clock_timestamp(),
    title            text        NOT NULL,
    service          text,
    severity         text,
    payload          jsonb       NOT NULL DEFAULT '{}'::jsonb,
    fingerprint      text        NOT NULL UNIQUE,
    incident_id      bigint REFERENCES incidents(id),
    correlation      jsonb       -- {decision, strategy, score, scores{...}, shadow}
);
CREATE INDEX IF NOT EXISTS alerts_incident_idx ON alerts (incident_id);

CREATE TABLE IF NOT EXISTS runs (
    id              bigserial PRIMARY KEY,
    incident_id     bigint NOT NULL REFERENCES incidents(id),
    org             text   NOT NULL DEFAULT 'default',
    status          text   NOT NULL DEFAULT 'running',   -- running | completed | failed
    started_at      timestamptz NOT NULL DEFAULT clock_timestamp(),
    ended_at        timestamptz,
    heartbeat_at    timestamptz,
    deadline_at     timestamptz,
    wave            int    NOT NULL DEFAULT 0,
    worker_id       text,
    stop_reason     text,    -- time_limit|stalled|error|interrupted (stored, never inferred)
    kind            text   NOT NULL DEFAULT 'investigation',  -- investigation | continuation
    config_snapshot jsonb  NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX IF NOT EXISTS runs_status_idx ON runs (status);

-- Append-only: replay, audit, recovery and the benchmark share this one log.
CREATE TABLE IF NOT EXISTS run_events (
    id      bigserial PRIMARY KEY,
    run_id  bigint NOT NULL,
    ts      timestamptz NOT NULL DEFAULT clock_timestamp(),
    kind    text   NOT NULL,
    payload jsonb  NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX IF NOT EXISTS run_events_run_idx ON run_events (run_id, id);

CREATE OR REPLACE FUNCTION run_events_immutable() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'run_events is append-only';
END; $$ LANGUAGE plpgsql;
DROP TRIGGER IF EXISTS run_events_no_update ON run_events;
CREATE TRIGGER run_events_no_update BEFORE UPDATE OR DELETE ON run_events
    FOR EACH ROW EXECUTE FUNCTION run_events_immutable();

CREATE TABLE IF NOT EXISTS blobs (
    uri        text PRIMARY KEY,
    body       text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE IF NOT EXISTS findings (
    id            bigserial PRIMARY KEY,
    run_id        bigint NOT NULL REFERENCES runs(id),
    wave          int    NOT NULL DEFAULT 0,
    agent_id      text   NOT NULL,
    role          text   NOT NULL,
    purpose       text,
    status        text   NOT NULL DEFAULT 'running',
        -- running | succeeded | failed | timeout | cancelled | inconclusive
    strength      text,  -- strong | moderate | weak | inconclusive
    storage_uri   text,
    error_message text,
    citations     jsonb  NOT NULL DEFAULT '[]'::jsonb,
    tool_history  jsonb  NOT NULL DEFAULT '[]'::jsonb,
    created_at    timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at    timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (run_id, wave, agent_id)
);

CREATE TABLE IF NOT EXISTS tool_calls (
    id             bigserial PRIMARY KEY,
    run_id         bigint NOT NULL,
    incident_id    bigint,
    agent_id       text,
    tool           text   NOT NULL,
    args_hash      text   NOT NULL,
    args           jsonb  NOT NULL DEFAULT '{}'::jsonb,
    started_at     timestamptz NOT NULL DEFAULT clock_timestamp(),
    ended_at       timestamptz,
    is_error       boolean NOT NULL DEFAULT false,
    cached         boolean NOT NULL DEFAULT false,
    output_excerpt text,
    mutates        boolean NOT NULL DEFAULT false
);
CREATE INDEX IF NOT EXISTS tool_calls_run_idx ON tool_calls (run_id);
CREATE INDEX IF NOT EXISTS tool_calls_incident_idx ON tool_calls (incident_id, args_hash);

CREATE TABLE IF NOT EXISTS tool_cache (
    key        text PRIMARY KEY,
    run_id     bigint,
    value      jsonb NOT NULL,
    expires_at timestamptz NOT NULL
);

CREATE TABLE IF NOT EXISTS effects (
    id            bigserial PRIMARY KEY,
    run_id        bigint NOT NULL,
    incident_id   bigint,
    kind          text   NOT NULL,                  -- slack | ticket_comment | pull_request
    delivery_id   text   NOT NULL UNIQUE,
    target        jsonb  NOT NULL DEFAULT '{}'::jsonb,
    payload_hash  text,
    permission    text   NOT NULL DEFAULT 'pending',     -- pending|authorized|expired|revoked
    dispatch      text   NOT NULL DEFAULT 'not_started', -- not_started|started|completed
    outcome       text   NOT NULL DEFAULT 'unobserved',  -- unobserved|accepted|succeeded|rejected|unknown
    step          text,                                  -- multi-step effects: last confirmed step
    attempts      int    NOT NULL DEFAULT 0,
    lookups       int    NOT NULL DEFAULT 0,
    errors        jsonb  NOT NULL DEFAULT '[]'::jsonb,
    due_at        timestamptz,
    evidence      jsonb  NOT NULL DEFAULT '{}'::jsonb,
    created_at    timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at    timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE IF NOT EXISTS policy_rules (
    id          bigserial PRIMARY KEY,
    org         text NOT NULL DEFAULT 'default',
    kind        text NOT NULL,              -- allow | deny
    pattern     text NOT NULL,
    description text,
    enabled     boolean NOT NULL DEFAULT true
);

-- Outbox intent: which effect kinds the completed report owes (written in the same transaction as the report) and
-- the run that produced it. NULL / empty = no effects (MCP-only runs, rows written before this column existed).
ALTER TABLE incidents ADD COLUMN IF NOT EXISTS effect_kinds text[];
ALTER TABLE incidents ADD COLUMN IF NOT EXISTS report_run_id bigint;

CREATE TABLE IF NOT EXISTS incident_feedback (id bigserial primary key, incident_id bigint not null, kind text not null, user_id text, value text, created_at timestamptz not null default clock_timestamp(), unique(incident_id, kind, user_id));
CREATE TABLE IF NOT EXISTS slack_interactions (id text primary key, received_at timestamptz not null default clock_timestamp());

-- Intake controls are org-scoped and independently managed.
CREATE TABLE IF NOT EXISTS silences (
    id bigserial PRIMARY KEY, org text NOT NULL DEFAULT 'default', matcher jsonb NOT NULL,
    starts_at timestamptz NOT NULL, ends_at timestamptz NOT NULL, created_by text, reason text
);
CREATE TABLE IF NOT EXISTS maintenance_windows (
    id bigserial PRIMARY KEY, org text NOT NULL DEFAULT 'default', matcher jsonb NOT NULL,
    starts_at timestamptz NOT NULL, ends_at timestamptz NOT NULL, created_by text, reason text
);

-- Incident memory: one distilled root cause per investigated incident, searchable by full text (no extension needed).
-- Rows are model-written text that is later shown to models and humans, so they are redacted and neutralised before
-- they are stored, and anything that matches the input rail is stored as 'quarantined' and never returned.
-- status: candidate (new) | trusted (a human acknowledged it) | demoted (a human said it was wrong) | quarantined.
-- Trust decays with age at read time (trust * 0.99^days since updated_at); no background job is needed.
CREATE TABLE IF NOT EXISTS incident_memory (
    id           bigserial PRIMARY KEY,
    org          text NOT NULL DEFAULT 'default',
    incident_id  bigint NOT NULL UNIQUE REFERENCES incidents(id),
    service      text,
    signature    text NOT NULL,
    root_cause   text NOT NULL,
    confidence   text NOT NULL,
    evidence_ids text[] NOT NULL DEFAULT '{}',
    signal_kinds text[] NOT NULL DEFAULT '{}',
    resolution   text,
    status       text NOT NULL DEFAULT 'candidate',
    trust        real NOT NULL DEFAULT 0.5,
    uses         int  NOT NULL DEFAULT 0,
    helped       int  NOT NULL DEFAULT 0,
    misled       int  NOT NULL DEFAULT 0,
    tsv          tsvector GENERATED ALWAYS AS (to_tsvector('english',
                     coalesce(signature, '') || ' ' || coalesce(root_cause, '') || ' ' || coalesce(resolution, ''))) STORED,
    created_at   timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at   timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX IF NOT EXISTS incident_memory_tsv_idx ON incident_memory USING gin (tsv);
CREATE INDEX IF NOT EXISTS incident_memory_org_idx ON incident_memory (org, status);

-- Investigator role names: rewrite rows stored under the earlier names (idempotent; no-op once migrated).
UPDATE findings SET role = CASE role
        WHEN 'error_signal'   THEN 'signal_analyst'
        WHEN 'recent_change'  THEN 'change_analyst'
        WHEN 'runtime_state'  THEN 'state_inspector'
        WHEN 'runbook_lookup' THEN 'runbook_reader'
        WHEN 'ticket_history' THEN 'history_reader'
        WHEN 'general'        THEN 'generalist'
    END
 WHERE role IN ('error_signal', 'recent_change', 'runtime_state', 'runbook_lookup', 'ticket_history', 'general');

-- Queue reason codes: rewrite rows stored under the earlier codes (idempotent; no-op once migrated).
UPDATE incidents SET queue_reason = CASE queue_reason
        WHEN 'rate_limited'    THEN 'window_budget'
        WHEN 'concurrency'     THEN 'at_capacity'
        WHEN 'hourly_limit'    THEN 'hour_budget'
        WHEN 'waiting_turn'    THEN 'queue_ahead'
        WHEN 'dispatch_failed' THEN 'start_failed'
    END
 WHERE queue_reason IN ('rate_limited', 'concurrency', 'hourly_limit', 'waiting_turn', 'dispatch_failed');
