-- Artifacts and report contents stay in the controlled Python store. Java holds
-- the version pins, the recipient, and a durable record of every delivery.
CREATE VIEW verified_studies AS
SELECT r.registration_id,r.study_id,r.registered_by,r.registration_digest
FROM experiment_registrations r
JOIN registration_decisions d USING (registration_id)
WHERE d.decision = 'APPROVED'
  AND NOT EXISTS (SELECT FROM job_grants g WHERE g.registration_id = r.registration_id
      AND (g.revoked_at IS NOT NULL OR g.expires_at <= clock_timestamp()))
  AND (SELECT count(*) FROM sealed_test_grants g WHERE g.registration_id=r.registration_id)
      = jsonb_array_length(r.manifest->'suites')
  AND (SELECT count(*) FROM eval_jobs j JOIN eval_runs e USING (job_id)
       WHERE j.registration_id=r.registration_id AND j.study_id=r.study_id
         AND j.status='COMPLETED' AND e.record_state='completed' AND e.verified_at IS NOT NULL
         AND j.completed=j.total AND j.total=(SELECT count(*) FROM eval_case_checkpoints c
             WHERE c.run_pk=e.run_pk AND c.status='VERIFIED'))
       = jsonb_array_length(r.manifest->'plans')
  AND jsonb_array_length(r.manifest->'plans') > 0;

CREATE TABLE study_reports (
    report_id uuid PRIMARY KEY,
    registration_id uuid NOT NULL REFERENCES experiment_registrations,
    report_digest job_digest NOT NULL,
    classification text NOT NULL CHECK (classification IN ('EXPLORATORY','CONFIRMATORY')),
    frozen_by text NOT NULL,
    frozen_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (registration_id,report_digest)
);
CREATE TABLE disclosures (
    disclosure_id uuid PRIMARY KEY,
    registration_id uuid NOT NULL,
    subject_id text NOT NULL CHECK (btrim(subject_id) <> ''),
    report_digest job_digest NOT NULL,
    approved_by text NOT NULL CHECK (approved_by <> subject_id),
    reason text NOT NULL CHECK (btrim(reason) <> ''),
    approved_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    expires_at timestamptz NOT NULL CHECK (expires_at > approved_at),
    FOREIGN KEY (registration_id, report_digest) REFERENCES study_reports(registration_id, report_digest)
);
CREATE INDEX disclosures_by_subject ON disclosures(subject_id,registration_id);
CREATE TABLE disclosure_revocations (
    disclosure_id uuid PRIMARY KEY REFERENCES disclosures,
    revoked_by text NOT NULL,
    reason text NOT NULL CHECK (btrim(reason) <> ''),
    revoked_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE FUNCTION validate_disclosure_scope() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE owner_id text;
BEGIN
    SELECT registered_by INTO owner_id FROM verified_studies WHERE registration_id=NEW.registration_id;
    IF owner_id IS NULL THEN
        RAISE EXCEPTION 'batch incomplete or expired' USING ERRCODE='23514';
    END IF;
    IF TG_TABLE_NAME='disclosures' THEN
        IF NEW.approved_by=owner_id THEN
            RAISE EXCEPTION 'self approval' USING ERRCODE='23514';
        END IF;
    ELSIF NEW.classification='CONFIRMATORY' AND study_classification(NEW.registration_id)<>'CONFIRMATORY' THEN
        RAISE EXCEPTION 'exploratory only' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER verified_report BEFORE INSERT ON study_reports
    FOR EACH ROW EXECUTE FUNCTION validate_disclosure_scope();
CREATE TRIGGER authorized_disclosure BEFORE INSERT ON disclosures
    FOR EACH ROW EXECUTE FUNCTION validate_disclosure_scope();

CREATE VIEW active_disclosures AS
SELECT d.*, v.study_id, p.classification
FROM disclosures d JOIN verified_studies v USING (registration_id)
JOIN study_reports p USING (registration_id,report_digest)
WHERE d.expires_at > clock_timestamp()
  AND NOT EXISTS (SELECT FROM disclosure_revocations x WHERE x.disclosure_id=d.disclosure_id);

-- A short-lived request is bound to the exact JSON body, including case and
-- repetition. Even a signed request may be redeemed by the engine only once.
CREATE TABLE disclosure_requests (
    request_id uuid PRIMARY KEY,
    disclosure_id uuid NOT NULL REFERENCES disclosures,
    body_digest job_digest NOT NULL,
    expires_at timestamptz NOT NULL DEFAULT clock_timestamp() + interval '60 seconds'
);
CREATE TABLE disclosure_redemptions (
    request_id uuid PRIMARY KEY REFERENCES disclosure_requests,
    used_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
DO $$
DECLARE rel text;
BEGIN
    FOREACH rel IN ARRAY ARRAY['study_reports','disclosures','disclosure_revocations',
            'disclosure_requests','disclosure_redemptions'] LOOP
        EXECUTE format('CREATE TRIGGER immutable BEFORE UPDATE OR DELETE ON %I
            FOR EACH ROW EXECUTE FUNCTION forbid_job_rewrite()', rel);
        EXECUTE format('REVOKE UPDATE, DELETE, TRUNCATE ON %I FROM PUBLIC', rel);
    END LOOP;
END;
$$;
