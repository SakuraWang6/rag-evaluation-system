-- #15 populates this admission boundary from approved, immutable registrations.
-- No HTTP request may create an admission, acquire grant slots or extend expiry.
CREATE DOMAIN job_digest AS text CHECK (VALUE ~ '^sha256:[0-9a-f]{64}$');

CREATE TABLE job_grants (
    grant_id uuid PRIMARY KEY,
    registration_id uuid NOT NULL,
    suite_id uuid NOT NULL,
    expires_at timestamptz NOT NULL,
    revoked_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (registration_id, suite_id),
    UNIQUE (registration_id, suite_id, grant_id)
);

CREATE TABLE job_admissions (
    admission_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    owner_id text NOT NULL,
    study_id uuid NOT NULL,
    registration_id uuid NOT NULL,
    suite_id uuid NOT NULL,
    member_id uuid NOT NULL,
    arm_id uuid NOT NULL,
    grant_id uuid,
    experiment_id text NOT NULL,
    plan_ref text NOT NULL,
    plan_digest job_digest NOT NULL,
    execution_policy jsonb NOT NULL,
    -- Python's (metadata-only) /plans/resolve result. Never store restricted case bodies here.
    expected jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (registration_id, member_id, arm_id),
    FOREIGN KEY (registration_id, suite_id, grant_id)
        REFERENCES job_grants (registration_id, suite_id, grant_id)
);

CREATE TABLE idempotency_records (
    request_pk uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    principal_id text NOT NULL,
    operation text NOT NULL,
    key_digest job_digest NOT NULL,
    request_digest job_digest NOT NULL,
    result_ref text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (principal_id, operation, key_digest)
);

CREATE TABLE eval_jobs (
    job_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    admission_id uuid NOT NULL UNIQUE REFERENCES job_admissions,
    study_id uuid NOT NULL,
    registration_id uuid NOT NULL,
    suite_id uuid NOT NULL,
    member_id uuid NOT NULL,
    arm_id uuid NOT NULL,
    grant_id uuid,
    experiment_id text NOT NULL,
    plan_ref text NOT NULL,
    plan_digest job_digest NOT NULL,
    execution_policy jsonb NOT NULL,
    status text NOT NULL CHECK (status IN ('QUEUED','PREPARING','RUNNING','INTERRUPTED',
        'RECOVERING','NEEDS_REVIEW','PUBLISHING','COMPLETED','FAILED','CANCELLED')),
    lease_owner text,
    lease_epoch bigint NOT NULL DEFAULT 0 CHECK (lease_epoch >= 0),
    lease_until timestamptz,
    reason_code text,
    version bigint NOT NULL DEFAULT 1,
    total integer NOT NULL CHECK (total > 0),
    completed integer NOT NULL DEFAULT 0 CHECK (completed BETWEEN 0 AND total),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (registration_id, member_id, arm_id),
    FOREIGN KEY (registration_id, suite_id, grant_id)
        REFERENCES job_grants (registration_id, suite_id, grant_id),
    CHECK ((lease_owner IS NULL) = (lease_until IS NULL)),
    CHECK ((status IN ('PREPARING','RUNNING','RECOVERING','PUBLISHING')) = (lease_owner IS NOT NULL)),
    CHECK (status NOT IN ('PUBLISHING','COMPLETED') OR completed = total)
);
CREATE INDEX eval_jobs_queue ON eval_jobs (created_at, job_id)
    WHERE status IN ('QUEUED','INTERRUPTED');
CREATE INDEX eval_jobs_expiry ON eval_jobs (lease_until, job_id) WHERE lease_until IS NOT NULL;
CREATE INDEX eval_jobs_by_study ON eval_jobs (study_id);

CREATE TABLE eval_runs (
    run_pk uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    job_id uuid NOT NULL UNIQUE REFERENCES eval_jobs,
    run_id text NOT NULL UNIQUE,
    record_ref text NOT NULL,
    record_state text NOT NULL CHECK (record_state IN ('pending','running','completed','failed','cancelled')),
    artifact_ref text,
    artifact_digest job_digest,
    verified_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    version bigint NOT NULL DEFAULT 1,
    CHECK ((record_state = 'completed') = (artifact_ref IS NOT NULL)),
    CHECK ((artifact_ref IS NULL) = (artifact_digest IS NULL)),
    CHECK ((artifact_ref IS NULL) = (verified_at IS NULL)),
    UNIQUE (run_pk, artifact_digest)
);

CREATE TABLE eval_case_checkpoints (
    checkpoint_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    run_pk uuid NOT NULL REFERENCES eval_runs,
    repetition integer NOT NULL CHECK (repetition >= 1),
    case_id text NOT NULL,
    seed bigint NOT NULL,
    attempt_id uuid NOT NULL UNIQUE,
    lease_epoch bigint NOT NULL CHECK (lease_epoch >= 1),
    binding_digest job_digest NOT NULL,
    status text NOT NULL CHECK (status IN ('IN_FLIGHT','VERIFIED','UNKNOWN','FAILED')),
    receipt_ref text,
    receipt_digest job_digest,
    evidence_digest job_digest,
    reason_code text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    version bigint NOT NULL DEFAULT 1,
    UNIQUE (run_pk, repetition, case_id),
    CHECK ((status = 'VERIFIED') = (receipt_ref IS NOT NULL)),
    CHECK ((receipt_ref IS NULL) = (receipt_digest IS NULL))
);
CREATE INDEX eval_checkpoints_recovery ON eval_case_checkpoints (run_pk, status, repetition);
CREATE INDEX llm_usage_by_attempt ON llm_usage_ledger (attempt_id) WHERE attempt_id IS NOT NULL;

CREATE TABLE eval_run_metrics_index (
    metric_pk uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    run_pk uuid NOT NULL,
    artifact_digest job_digest NOT NULL,
    metric_id text NOT NULL,
    descriptor_digest job_digest NOT NULL,
    status text NOT NULL,
    value double precision,
    observed_count integer NOT NULL,
    total_count integer NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (run_pk, artifact_digest) REFERENCES eval_runs (run_pk, artifact_digest),
    CHECK (observed_count BETWEEN 0 AND total_count),
    CHECK (upper(status) <> 'UNAVAILABLE' OR value IS NULL),
    UNIQUE (run_pk, metric_id, descriptor_digest)
);

-- #10 can move the high water mark onto eval_studies. Allocate and append in
-- the same transaction so a reconnect never observes a hole after rollback.
CREATE TABLE study_event_cursors (
    study_id uuid PRIMARY KEY,
    event_seq bigint NOT NULL
);
CREATE TABLE run_events (
    event_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    study_id uuid NOT NULL,
    job_id uuid REFERENCES eval_jobs,
    seq bigint NOT NULL,
    event_type text NOT NULL,
    completed integer,
    total integer,
    visibility text NOT NULL,
    occurred_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK (completed BETWEEN 0 AND total),
    UNIQUE (study_id, seq)
);

CREATE TABLE job_audit (
    audit_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    actor_id text NOT NULL,
    job_id uuid,
    action text NOT NULL,
    decision text NOT NULL CHECK (decision IN ('ALLOW','DENY')),
    reason_code text,
    attempt_id uuid,
    evidence_digest job_digest,
    request_id text NOT NULL,
    occurred_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX job_audit_timeline ON job_audit (job_id, occurred_at);

CREATE FUNCTION forbid_job_rewrite() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'immutable job record' USING ERRCODE = '23514';
END;
$$;
CREATE TRIGGER immutable_verified BEFORE UPDATE OR DELETE ON eval_case_checkpoints
    FOR EACH ROW WHEN (OLD.status = 'VERIFIED') EXECUTE FUNCTION forbid_job_rewrite();
CREATE TRIGGER immutable_admission BEFORE UPDATE OR DELETE ON job_admissions
    FOR EACH ROW EXECUTE FUNCTION forbid_job_rewrite();
CREATE TRIGGER immutable_job_audit BEFORE UPDATE OR DELETE ON job_audit
    FOR EACH ROW EXECUTE FUNCTION forbid_job_rewrite();
CREATE TRIGGER immutable_completed_run BEFORE UPDATE OR DELETE ON eval_runs
    FOR EACH ROW WHEN (OLD.record_state = 'completed') EXECUTE FUNCTION forbid_job_rewrite();

-- Recovery cannot repoint a job to a new plan, a new policy or a fresh grant.
CREATE TRIGGER immutable_job_scope BEFORE UPDATE OF job_id, admission_id, study_id, registration_id,
    suite_id, member_id, arm_id, grant_id, experiment_id, plan_ref, plan_digest, execution_policy, total
    ON eval_jobs FOR EACH ROW EXECUTE FUNCTION forbid_job_rewrite();
CREATE TRIGGER immutable_terminal_job BEFORE UPDATE OR DELETE ON eval_jobs
    FOR EACH ROW WHEN (OLD.status IN ('COMPLETED', 'CANCELLED', 'FAILED')) EXECUTE FUNCTION forbid_job_rewrite();
CREATE TRIGGER immutable_grant_scope BEFORE DELETE OR UPDATE OF grant_id, registration_id, suite_id
    ON job_grants FOR EACH ROW EXECUTE FUNCTION forbid_job_rewrite();
CREATE TRIGGER no_grant_renewal BEFORE UPDATE ON job_grants
    FOR EACH ROW WHEN (OLD.revoked_at IS NOT NULL OR NEW.expires_at > OLD.expires_at)
    EXECUTE FUNCTION forbid_job_rewrite();
