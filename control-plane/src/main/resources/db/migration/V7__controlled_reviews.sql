-- Keep the original Run unmodified if an approver closes a failed publication review.
ALTER TABLE eval_runs DROP CONSTRAINT eval_runs_record_state_check;
ALTER TABLE eval_runs ADD CONSTRAINT eval_runs_record_state_check
    CHECK (record_state IN ('pending','running','completed','failed','cancelled','quarantined'));
CREATE TRIGGER immutable_quarantined_run BEFORE UPDATE OR DELETE ON eval_runs
    FOR EACH ROW WHEN (OLD.record_state = 'quarantined') EXECUTE FUNCTION forbid_job_rewrite();

-- A cancellation is a durable scheduling barrier, independent of grant expiry.
CREATE TABLE study_cancellations (
    study_id uuid PRIMARY KEY REFERENCES eval_studies(study_id),
    requested_by text NOT NULL,
    requested_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    reason text NOT NULL CHECK (length(btrim(reason)) BETWEEN 1 AND 1024)
);

-- Existing revocations predate reason capture. Unknown historic reasons remain unknown.
CREATE TABLE execution_revocations (
    grant_id uuid PRIMARY KEY REFERENCES sealed_test_grants(grant_id),
    revoked_by text NOT NULL,
    revoked_at timestamptz NOT NULL,
    reason text NOT NULL CHECK (length(btrim(reason)) BETWEEN 1 AND 1024)
);
CREATE TRIGGER immutable BEFORE UPDATE OR DELETE ON study_cancellations
    FOR EACH ROW EXECUTE FUNCTION forbid_job_rewrite();
CREATE TRIGGER immutable BEFORE UPDATE OR DELETE ON execution_revocations
    FOR EACH ROW EXECUTE FUNCTION forbid_job_rewrite();
REVOKE UPDATE, DELETE, TRUNCATE ON study_cancellations, execution_revocations FROM PUBLIC;
