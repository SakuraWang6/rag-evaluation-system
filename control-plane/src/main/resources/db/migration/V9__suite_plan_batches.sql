-- Offline cutover. Preserve all jobs and leases on failure, including in a concurrent write.
LOCK TABLE eval_jobs, job_admissions, job_grants, experiment_registrations,
           registration_suites, registration_decisions, suite_plans IN ACCESS EXCLUSIVE MODE NOWAIT;
DO $$
BEGIN
    IF EXISTS (
        SELECT FROM eval_jobs j
        WHERE j.status NOT IN ('COMPLETED','FAILED','CANCELLED')
        AND NOT (
            j.status='NEEDS_REVIEW' AND j.lease_owner IS NULL AND j.grant_id IS NOT NULL
            AND EXISTS (SELECT FROM job_grants g WHERE g.registration_id=j.registration_id
                        AND (g.revoked_at IS NOT NULL OR g.expires_at<=clock_timestamp()))
        )
    ) THEN
        RAISE EXCEPTION 'unfinished jobs block catalog upgrade' USING ERRCODE = '55000';
    END IF;
END;
$$;

-- A stopped review without valid grants cannot be drained by the old control plane.
-- It remains readable and can never become runnable again.
CREATE FUNCTION check_review_resume() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (SELECT FROM job_grants g WHERE g.registration_id=OLD.registration_id
               AND (g.revoked_at IS NOT NULL OR g.expires_at<=clock_timestamp())) THEN
        RAISE EXCEPTION 'inactive registration cannot resume' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER review_resume BEFORE UPDATE OF status ON eval_jobs
    FOR EACH ROW WHEN (OLD.status='NEEDS_REVIEW' AND OLD.grant_id IS NOT NULL
        AND NEW.status NOT IN ('NEEDS_REVIEW','COMPLETED','FAILED','CANCELLED'))
    EXECUTE FUNCTION check_review_resume();
CREATE TRIGGER preserve_reviews BEFORE DELETE ON eval_jobs
    FOR EACH ROW WHEN (OLD.status='NEEDS_REVIEW') EXECUTE FUNCTION forbid_job_rewrite();

-- V8 plans cannot prove their publication, material kind or selection.
-- Keep the original rows and all allocation history, without inventing batch IDs.
ALTER TABLE suite_plans RENAME TO suite_plans_archive_v8;
CREATE TRIGGER retired BEFORE INSERT ON suite_plans_archive_v8
    FOR EACH STATEMENT EXECUTE FUNCTION forbid_job_rewrite();
REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON suite_plans_archive_v8 FROM PUBLIC;

CREATE TABLE suite_plan_batches (
    batch_id uuid PRIMARY KEY,
    suite_id uuid NOT NULL REFERENCES benchmark_suites,
    batch_digest job_digest NOT NULL,
    plan_count integer NOT NULL CHECK (plan_count >= 2),
    source_dataset text NOT NULL CHECK (source_dataset IN ('qasper', 'tatqa')),
    synthetic_source boolean NOT NULL,
    published_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK (batch_id <> suite_id),
    UNIQUE (suite_id, batch_id),
    UNIQUE (suite_id, batch_digest)
);
-- Never assign a batch retrospectively. The deferred sealed_batch trigger also compares
-- every column of each new registration_suites row with the frozen study manifest.
ALTER TABLE registration_suites ADD COLUMN batch_id uuid,
    ADD CONSTRAINT registered_publication FOREIGN KEY (suite_id,batch_id)
        REFERENCES suite_plan_batches(suite_id,batch_id),
    ADD CONSTRAINT publication_required CHECK (batch_id IS NOT NULL) NOT VALID;
ALTER TABLE experiment_registrations ADD CONSTRAINT current_protocol_required CHECK (
    (manifest #>> '{analysis,protocol,version}' IN ('native-context/1','hybrid-version/1')
        AND manifest #>> '{analysis,inference,version}'='document-bootstrap/2') IS TRUE
) NOT VALID;

-- Approving an old preview, admitting an already approved job and queuing a pre-upgrade
-- admission are separate transactions. Rejection, revocation and audit remain available.
CREATE FUNCTION check_registered_publication() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_TABLE_NAME='eval_jobs' THEN
        IF NOT EXISTS (SELECT FROM job_admissions a WHERE a.admission_id=NEW.admission_id
                       AND a.registration_id=NEW.registration_id) THEN
            RAISE EXCEPTION 'job outside its registration' USING ERRCODE = '23514';
        END IF;
    END IF;
    IF EXISTS (SELECT FROM registration_suites s WHERE s.registration_id=NEW.registration_id
               AND s.batch_id IS NULL) THEN
        RAISE EXCEPTION 'unpublished registration' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER published_decision BEFORE INSERT ON registration_decisions
    FOR EACH ROW WHEN (NEW.decision='APPROVED') EXECUTE FUNCTION check_registered_publication();
CREATE TRIGGER published_admission BEFORE INSERT ON job_admissions
    FOR EACH ROW EXECUTE FUNCTION check_registered_publication();
CREATE TRIGGER published_job BEFORE INSERT ON eval_jobs
    FOR EACH ROW EXECUTE FUNCTION check_registered_publication();

ALTER TABLE suite_members ADD UNIQUE (suite_id, member_id);
CREATE TABLE suite_plans (
    suite_id uuid NOT NULL,
    batch_id uuid NOT NULL,
    member_id uuid NOT NULL,
    arm_code text NOT NULL CHECK (arm_code ~ '^[A-Za-z0-9_-]{1,64}$'),
    expected jsonb NOT NULL,
    position integer NOT NULL CHECK (position > 0),
    UNIQUE (batch_id, position),
    CONSTRAINT suite_plan_assignment PRIMARY KEY (batch_id, member_id, arm_code),
    FOREIGN KEY (suite_id, member_id) REFERENCES suite_members(suite_id, member_id),
    FOREIGN KEY (suite_id, batch_id) REFERENCES suite_plan_batches(suite_id, batch_id)
);
CREATE TRIGGER immutable BEFORE UPDATE OR DELETE ON suite_plan_batches
    FOR EACH ROW EXECUTE FUNCTION forbid_job_rewrite();
CREATE TRIGGER immutable BEFORE UPDATE OR DELETE ON suite_plans
    FOR EACH ROW EXECUTE FUNCTION forbid_job_rewrite();
REVOKE UPDATE, DELETE, TRUNCATE ON suite_plan_batches, suite_plans FROM PUBLIC;

CREATE FUNCTION check_catalog_batch() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE binding jsonb := NEW.expected->'suite_binding';
BEGIN
    IF NOT EXISTS (
        SELECT FROM suite_plan_batches b JOIN benchmark_suites s USING (suite_id)
        WHERE b.batch_id=NEW.batch_id AND b.suite_id=NEW.suite_id AND NEW.position <= b.plan_count
            AND b.batch_digest=binding->>'batch_digest' AND to_jsonb(b.plan_count)=binding->'plan_count'
            AND s.suite_key=binding->>'suite_key' AND to_jsonb(s.revision)=binding->'revision'
            AND s.manifest_digest='sha256:' || (binding->>'manifest_digest')
            AND NEW.arm_code=binding->>'arm_code'
    ) THEN
        RAISE EXCEPTION 'plan outside catalog batch' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER catalog_batch BEFORE INSERT ON suite_plans
    FOR EACH ROW EXECUTE FUNCTION check_catalog_batch();

CREATE FUNCTION check_complete_publication() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF (SELECT count(*) FROM suite_plans p WHERE p.batch_id=NEW.batch_id) <> NEW.plan_count THEN
        RAISE EXCEPTION 'incomplete plan batch' USING ERRCODE = '23514';
    END IF;
    RETURN NULL;
END;
$$;
CREATE CONSTRAINT TRIGGER complete_publication AFTER INSERT ON suite_plan_batches
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION check_complete_publication();

-- Immutable exception requests already commit the applicant to an exploratory batch.
CREATE OR REPLACE VIEW exploratory_registrations AS
    SELECT registration_id FROM exception_requests
    UNION
    SELECT registration_id FROM sealed_test_grants WHERE batch_slot > 1;
