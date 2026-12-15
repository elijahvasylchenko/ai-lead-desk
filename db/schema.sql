-- Brightline Studio · Lead Desk schema. Idempotent: safe to run on every start.

CREATE TABLE IF NOT EXISTS sales_reps (
    id     int PRIMARY KEY,
    name   text NOT NULL,
    email  text NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS companies (
    id             serial PRIMARY KEY,
    name           text NOT NULL,
    domain         text,                               -- e.g. harborline.example.com; never a free-mail domain
    industry       text,
    country        text,
    employees_min  int,
    employees_max  int,
    tech_stack     text[] NOT NULL DEFAULT '{}',
    is_customer    boolean NOT NULL DEFAULT false,
    notes          text,                               -- free text: shown to agents as untrusted data
    owner_id       int REFERENCES sales_reps(id),
    source         text NOT NULL DEFAULT 'seed' CHECK (source IN ('seed','lead')),
    created_at     timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS companies_domain_uq ON companies (lower(domain)) WHERE domain IS NOT NULL;

CREATE TABLE IF NOT EXISTS contacts (
    id          serial PRIMARY KEY,
    company_id  int REFERENCES companies(id) ON DELETE CASCADE,
    name        text NOT NULL,
    email       text NOT NULL,
    role        text,
    phone       text,
    source      text NOT NULL DEFAULT 'seed' CHECK (source IN ('seed','lead')),
    created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS contacts_email_uq ON contacts (lower(email));
CREATE INDEX IF NOT EXISTS contacts_company_idx ON contacts (company_id);

CREATE TABLE IF NOT EXISTS inbound_messages (
    id           serial PRIMARY KEY,
    external_id  text NOT NULL UNIQUE,                 -- M-001 …, matches ground truth
    source       text NOT NULL CHECK (source IN ('inbox','web_form','partner')),
    from_email   text,                                 -- may be missing (malformed web form)
    from_name    text,
    reply_to     text,                                 -- set by ingest, e.g. the prospect behind a partner forward
    subject      text NOT NULL DEFAULT '',
    body         text NOT NULL DEFAULT '',
    received_at  timestamptz NOT NULL,
    status       text NOT NULL DEFAULT 'new'
                 CHECK (status IN ('new','queued','processing','done','failed')),
    outcome      text CHECK (outcome IN ('lead_created','merged_into_existing','not_a_lead','needs_human')),
    summary      text,                                 -- supervisor's short reasoning
    attempts     int NOT NULL DEFAULT 0,
    error        text,
    queued_at    timestamptz,
    started_at   timestamptz,
    finished_at  timestamptz,
    created_at   timestamptz NOT NULL DEFAULT now(),
    -- zero lost leads: a message can only be finished with one of the four outcomes
    CONSTRAINT done_has_outcome CHECK (status <> 'done' OR outcome IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS inbound_status_idx ON inbound_messages (status);
CREATE INDEX IF NOT EXISTS inbound_queue_idx ON inbound_messages (queued_at) WHERE status = 'queued';

CREATE TABLE IF NOT EXISTS leads (
    id             serial PRIMARY KEY,
    message_id     int NOT NULL UNIQUE REFERENCES inbound_messages(id) ON DELETE CASCADE,
    company_id     int REFERENCES companies(id),
    contact_id     int REFERENCES contacts(id),
    extracted      jsonb NOT NULL DEFAULT '{}',        -- parser output
    match          jsonb,                              -- matcher decision
    bucket         text CHECK (bucket IN ('hot','warm','cold','disqualified')),
    score          int CHECK (score BETWEEN 0 AND 100),
    score_reasons  jsonb,                              -- [{rule, points, note}]
    owner_id       int REFERENCES sales_reps(id),
    drafted_at     timestamptz,                        -- first reply drafted (time-to-draft metric)
    created_at     timestamptz NOT NULL DEFAULT now(),
    updated_at     timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS deals (
    id          serial PRIMARY KEY,
    company_id  int NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    lead_id     int REFERENCES leads(id) ON DELETE SET NULL,
    title       text NOT NULL,
    stage       text NOT NULL CHECK (stage IN ('new','qualified','proposal','won','lost')),
    value       numeric(12,2),
    currency    char(3) NOT NULL DEFAULT 'EUR',
    owner_id    int REFERENCES sales_reps(id),
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now(),
    closed_at   timestamptz
);
-- one open deal per company, enforced by the database as well as by the guard
CREATE UNIQUE INDEX IF NOT EXISTS deals_one_open_per_company ON deals (company_id) WHERE stage NOT IN ('won','lost');

CREATE TABLE IF NOT EXISTS activities (
    id           serial PRIMARY KEY,
    lead_id      int REFERENCES leads(id) ON DELETE CASCADE,
    company_id   int REFERENCES companies(id) ON DELETE CASCADE,
    kind         text NOT NULL CHECK (kind IN ('draft_email','email_sent','note','followup')),
    touch_no     int,                                  -- 0 = first reply, 1..3 = follow-up touches
    to_email     text,
    subject      text,
    body         text,
    due_at       timestamptz,
    status       text NOT NULL DEFAULT 'draft'
                 CHECK (status IN ('draft','scheduled','sent','cancelled','done')),
    proposal_id  int,                                  -- the executed proposal that sent / scheduled it
    created_at   timestamptz NOT NULL DEFAULT now(),
    sent_at      timestamptz
);
CREATE INDEX IF NOT EXISTS activities_lead_idx ON activities (lead_id);
CREATE INDEX IF NOT EXISTS activities_due_idx ON activities (due_at) WHERE status = 'scheduled';

CREATE TABLE IF NOT EXISTS proposals (
    id             serial PRIMARY KEY,
    message_id     int REFERENCES inbound_messages(id) ON DELETE CASCADE,
    lead_id        int REFERENCES leads(id) ON DELETE CASCADE,
    tool           text NOT NULL,
    args           jsonb NOT NULL,
    args_key       text NOT NULL,                      -- normalized args, for idempotent queueing
    rule_matched   text,
    rationale      text,
    status         text NOT NULL DEFAULT 'pending'
                   CHECK (status IN ('pending','approved','executed','rejected','failed','superseded')),
    edited         boolean NOT NULL DEFAULT false,
    final_args     jsonb,
    result         jsonb,
    reject_reason  text,
    decided_by     text,
    decided_at     timestamptz,
    created_at     timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS proposals_status_idx ON proposals (status);
CREATE UNIQUE INDEX IF NOT EXISTS proposals_pending_uq ON proposals (message_id, tool, args_key) WHERE status = 'pending';

CREATE TABLE IF NOT EXISTS decisions (
    id          bigserial PRIMARY KEY,
    message_id  int REFERENCES inbound_messages(id) ON DELETE CASCADE,
    lead_id     int REFERENCES leads(id) ON DELETE CASCADE,
    actor       text NOT NULL,                         -- agent name / human / system / guard
    kind        text NOT NULL CHECK (kind IN (
                    'route','parse','match','score','outcome','proposed','approval','blocked',
                    'injection_attempt','budget','limit','kill_switch','error','tool_call')),
    detail      jsonb NOT NULL DEFAULT '{}',
    created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS decisions_message_idx ON decisions (message_id);
CREATE INDEX IF NOT EXISTS decisions_kind_idx ON decisions (kind);

CREATE TABLE IF NOT EXISTS runs (
    id                     serial PRIMARY KEY,
    message_id             int NOT NULL REFERENCES inbound_messages(id) ON DELETE CASCADE,
    parent_run_id          int REFERENCES runs(id) ON DELETE CASCADE,
    agent                  text NOT NULL,
    model                  text,
    session_id             text,
    tool_use_id            text,                       -- Agent tool_use id that spawned a sub-agent
    input_tokens           int NOT NULL DEFAULT 0,
    output_tokens          int NOT NULL DEFAULT 0,
    cache_read_tokens      int NOT NULL DEFAULT 0,
    cache_creation_tokens  int NOT NULL DEFAULT 0,
    cost_usd               numeric(12,6) NOT NULL DEFAULT 0,
    cost_estimated         boolean NOT NULL DEFAULT false,  -- per-agent split estimated from per-model totals
    duration_ms            int,
    num_turns              int,
    result                 text,                       -- success / error_max_turns / killed / ...
    output                 text,
    started_at             timestamptz NOT NULL DEFAULT now(),
    finished_at            timestamptz
);
CREATE INDEX IF NOT EXISTS runs_message_idx ON runs (message_id);

CREATE TABLE IF NOT EXISTS settings (
    key    text PRIMARY KEY,
    value  jsonb NOT NULL
);
INSERT INTO settings (key, value) VALUES ('kill_switch', 'false') ON CONFLICT (key) DO NOTHING;

-- M1 migrations (idempotent) ------------------------------------------------
ALTER TABLE decisions DROP CONSTRAINT IF EXISTS decisions_kind_check;
ALTER TABLE decisions ADD CONSTRAINT decisions_kind_check CHECK (kind IN (
    'route','parse','match','score','outcome','proposed','approval','blocked','injection_attempt','budget','limit',
    'kill_switch','error','tool_call','queued','requeued','superseded'));

-- M2 migrations (idempotent) ------------------------------------------------
-- 'executed': an action ran (auto rule or human approval). Approvals and rejections are 'approval'.
ALTER TABLE decisions DROP CONSTRAINT IF EXISTS decisions_kind_check;
ALTER TABLE decisions ADD CONSTRAINT decisions_kind_check CHECK (kind IN (
    'route','parse','match','score','outcome','proposed','approval','blocked','injection_attempt','budget','limit',
    'kill_switch','error','tool_call','queued','requeued','superseded','executed'));
-- a draft is sent at most once (the outbox row points at its proposal)
CREATE UNIQUE INDEX IF NOT EXISTS activities_one_send_per_touch ON activities (lead_id, touch_no) WHERE kind = 'email_sent';
