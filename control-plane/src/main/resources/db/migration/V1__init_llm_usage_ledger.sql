-- #9 and #15 will add composite foreign keys when jobs, checkpoints and
-- registrations exist. Keep Python's opaque run and case identifiers as text.
CREATE TABLE llm_usage_ledger (
    usage_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    registration_id uuid NOT NULL,
    job_id uuid,
    run_id text,
    checkpoint_id uuid,
    case_id text,
    attempt_id uuid,
    review_digest text CHECK (review_digest ~ '^sha256:[0-9a-f]{64}$'),
    phase text NOT NULL CHECK (phase IN ('ingestion', 'warmup', 'query', 'review')),
    trace_id text NOT NULL,
    call_id uuid NOT NULL,
    attempt_no integer NOT NULL CHECK (attempt_no >= 1),
    provider text,
    model text,
    model_revision text,
    latency_ms bigint CHECK (latency_ms >= 0),
    input_tokens bigint CHECK (input_tokens >= 0),
    output_tokens bigint CHECK (output_tokens >= 0),
    cache_hit boolean,
    outcome text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz,
    UNIQUE (call_id, attempt_no),
    CHECK (
        (phase = 'review' AND review_digest IS NOT NULL)
        OR (phase <> 'review' AND review_digest IS NULL AND job_id IS NOT NULL AND run_id IS NOT NULL)
    ),
    CHECK (phase <> 'query' OR
        (checkpoint_id IS NOT NULL AND case_id IS NOT NULL AND attempt_id IS NOT NULL)),
    CHECK (
        (outcome = 'UNMETERED_EXTERNAL' AND provider IS NULL AND model IS NULL
            AND model_revision IS NULL AND latency_ms IS NULL AND input_tokens IS NULL
            AND output_tokens IS NULL AND cache_hit IS NULL)
        OR (outcome <> 'UNMETERED_EXTERNAL' AND provider IS NOT NULL AND model IS NOT NULL
            AND model_revision IS NOT NULL)
    )
);

CREATE INDEX llm_usage_by_registration_phase_time
    ON llm_usage_ledger (registration_id, phase, created_at);

CREATE TABLE gateway_call_keys (
    scope_hash text NOT NULL,
    key_hash text NOT NULL,
    request_hash text NOT NULL,
    call_id uuid NOT NULL UNIQUE,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (scope_hash, key_hash)
);

-- Keep denied credentials out of the usage ledger. For invalid signatures
-- even the claimed identifiers are untrusted and must remain NULL.
CREATE TABLE gateway_permit_audit (
    audit_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    registration_id uuid,
    job_id uuid,
    checkpoint_id uuid,
    trace_id text NOT NULL,
    decision text NOT NULL CHECK (decision IN ('ALLOW', 'DENY')),
    reason_code text NOT NULL,
    occurred_at timestamptz NOT NULL DEFAULT now()
);
