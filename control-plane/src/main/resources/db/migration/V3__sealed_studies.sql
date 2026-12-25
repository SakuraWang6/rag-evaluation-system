-- Verified metadata only. The controlled Python store retains documents, Gold and results.
CREATE TABLE holdout_pools (
    pool_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    pool_key text NOT NULL UNIQUE,
    policy_digest job_digest NOT NULL,
    batch_limit integer NOT NULL DEFAULT 1 CHECK (batch_limit > 0),
    arm_limit integer NOT NULL DEFAULT 1 CHECK (arm_limit > 0)
);
CREATE TABLE document_families (
    family_key text PRIMARY KEY,
    split text NOT NULL CHECK (split IN ('dev','sealed_test')),
    pool_id uuid REFERENCES holdout_pools,
    CHECK ((split = 'dev') = (pool_id IS NULL))
);
CREATE TABLE benchmark_suites (
    suite_id uuid PRIMARY KEY,
    suite_key text NOT NULL,
    revision integer NOT NULL CHECK (revision > 0),
    domain text NOT NULL,
    split text NOT NULL CHECK (split IN ('dev','sealed_test')),
    pool_id uuid REFERENCES holdout_pools,
    manifest_digest job_digest NOT NULL UNIQUE,
    frozen_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK ((split = 'dev') = (pool_id IS NULL)),
    UNIQUE (suite_key, revision),
    UNIQUE (suite_id, pool_id, manifest_digest)
);
CREATE TABLE suite_members (
    member_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    suite_id uuid NOT NULL REFERENCES benchmark_suites,
    family_key text NOT NULL REFERENCES document_families,
    release_id text NOT NULL,
    release_digest job_digest NOT NULL,
    source_digest job_digest NOT NULL,
    mapping_digest job_digest NOT NULL,
    grouping_digest job_digest NOT NULL,
    UNIQUE (suite_id, family_key),
    UNIQUE (suite_id, release_id)
);
CREATE INDEX suite_sources ON suite_members(source_digest);
CREATE INDEX suite_releases ON suite_members(release_id);
CREATE TABLE suite_plans (
    member_id uuid NOT NULL REFERENCES suite_members,
    arm_code text NOT NULL CHECK (arm_code IN ('A','B','C','D')),
    expected jsonb NOT NULL,
    PRIMARY KEY (member_id, arm_code)
);

-- The preview binds the full, ordered member x arm matrix and analysis contract.
CREATE TABLE eval_studies (
    study_id uuid PRIMARY KEY,
    owner_id text NOT NULL,
    preview_digest job_digest NOT NULL,
    manifest jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (study_id, owner_id, preview_digest)
);
CREATE TABLE study_arms (
    study_id uuid NOT NULL REFERENCES eval_studies,
    arm_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    arm_code text NOT NULL,
    config_digest job_digest NOT NULL,
    UNIQUE (study_id, arm_code),
    UNIQUE (study_id, config_digest),
    UNIQUE (arm_id, config_digest)
);
CREATE TABLE experiment_registrations (
    registration_id uuid PRIMARY KEY,
    study_id uuid NOT NULL UNIQUE,
    registered_by text NOT NULL,
    registration_digest job_digest NOT NULL,
    manifest jsonb NOT NULL,
    registered_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (study_id, registered_by, registration_digest)
        REFERENCES eval_studies (study_id, owner_id, preview_digest),
    UNIQUE (registration_id, registration_digest)
);
CREATE TABLE registration_suites (
    registration_id uuid NOT NULL REFERENCES experiment_registrations,
    suite_id uuid NOT NULL,
    pool_id uuid NOT NULL,
    manifest_digest job_digest NOT NULL,
    PRIMARY KEY (registration_id, suite_id),
    UNIQUE (registration_id, pool_id),
    UNIQUE (registration_id, suite_id, pool_id),
    FOREIGN KEY (suite_id, pool_id, manifest_digest)
        REFERENCES benchmark_suites (suite_id, pool_id, manifest_digest)
);
CREATE TABLE registration_decisions (
    registration_id uuid PRIMARY KEY,
    decision text NOT NULL CHECK (decision IN ('APPROVED','REJECTED')),
    decided_by text NOT NULL,
    decided_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    reason text NOT NULL CHECK (btrim(reason) <> ''),
    registration_digest job_digest NOT NULL,
    FOREIGN KEY (registration_id, registration_digest)
        REFERENCES experiment_registrations (registration_id, registration_digest),
    UNIQUE (registration_id, decision)
);
CREATE FUNCTION validate_study_freeze() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_TABLE_NAME = 'registration_decisions' THEN
        IF EXISTS (SELECT FROM experiment_registrations WHERE registration_id = NEW.registration_id
                   AND registered_by = NEW.decided_by) THEN
            RAISE EXCEPTION 'self approval' USING ERRCODE = '23514';
        END IF;
    ELSIF NOT EXISTS (SELECT FROM eval_studies WHERE study_id = NEW.study_id AND manifest = NEW.manifest) THEN
        RAISE EXCEPTION 'registration drift' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER freeze_manifest BEFORE INSERT ON experiment_registrations
    FOR EACH ROW EXECUTE FUNCTION validate_study_freeze();
CREATE TRIGGER separate_approver BEFORE INSERT ON registration_decisions
    FOR EACH ROW EXECUTE FUNCTION validate_study_freeze();

-- Keep V2's grant identity, expiration and single irreversible revocation in one place.
CREATE TABLE sealed_test_grants (
    grant_id uuid PRIMARY KEY,
    registration_id uuid NOT NULL,
    suite_id uuid NOT NULL,
    pool_id uuid NOT NULL,
    batch_slot integer NOT NULL CHECK (batch_slot > 0),
    decision text GENERATED ALWAYS AS ('APPROVED'::text) STORED,
    FOREIGN KEY (registration_id, decision) REFERENCES registration_decisions (registration_id, decision),
    FOREIGN KEY (registration_id, suite_id, pool_id) REFERENCES registration_suites (registration_id, suite_id, pool_id),
    FOREIGN KEY (registration_id, suite_id, grant_id) REFERENCES job_grants (registration_id, suite_id, grant_id),
    UNIQUE (pool_id, batch_slot),
    UNIQUE (grant_id, pool_id)
);
CREATE TABLE grant_arms (
    grant_id uuid NOT NULL,
    arm_id uuid NOT NULL,
    pool_id uuid NOT NULL,
    config_digest job_digest NOT NULL,
    arm_slot integer NOT NULL CHECK (arm_slot > 0),
    PRIMARY KEY (grant_id, arm_id),
    FOREIGN KEY (grant_id, pool_id) REFERENCES sealed_test_grants (grant_id, pool_id),
    FOREIGN KEY (arm_id, config_digest) REFERENCES study_arms (arm_id, config_digest),
    UNIQUE (pool_id, config_digest, arm_slot)
);

CREATE TABLE audit_logs (
    audit_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    registration_id uuid,
    actor_id text NOT NULL,
    action text NOT NULL,
    resource_id uuid,
    decision text NOT NULL CHECK (decision IN ('ALLOW','DENY')),
    reason_code text NOT NULL,
    request_id text NOT NULL,
    facts_digest job_digest,
    occurred_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX study_audit ON audit_logs (registration_id, audit_id);
CREATE FUNCTION mirror_job_audit() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    -- Human-entered free text stays out of the audit summary.
    INSERT INTO audit_logs (registration_id,actor_id,action,resource_id,decision,reason_code,request_id,facts_digest)
    SELECT j.registration_id, NEW.actor_id, NEW.action, NEW.job_id, NEW.decision,
           CASE WHEN NEW.decision = 'DENY' THEN NEW.reason_code ELSE 'JOB_EVENT' END,
           NEW.request_id, COALESCE(NEW.evidence_digest,r.artifact_digest,j.plan_digest)
    FROM (VALUES (NEW.job_id)) AS target(job_id)
    LEFT JOIN eval_jobs j USING (job_id) LEFT JOIN eval_runs r USING (job_id);
    RETURN NEW;
END;
$$;
CREATE TRIGGER link_job_audit AFTER INSERT ON job_audit FOR EACH ROW EXECUTE FUNCTION mirror_job_audit();

DO $$
DECLARE rel text;
BEGIN
    FOREACH rel IN ARRAY ARRAY['holdout_pools','document_families','benchmark_suites','suite_members',
        'suite_plans','eval_studies','study_arms','experiment_registrations','registration_suites',
        'registration_decisions','sealed_test_grants','grant_arms','audit_logs'] LOOP
        EXECUTE format('CREATE TRIGGER immutable BEFORE UPDATE OR DELETE ON %I
            FOR EACH ROW EXECUTE FUNCTION forbid_job_rewrite()', rel);
        EXECUTE format('REVOKE UPDATE, DELETE, TRUNCATE ON %I FROM PUBLIC', rel);
    END LOOP;
END;
$$;

-- Immutable rows alone would still allow an extra suite or configuration to
-- be appended after review. Every arm must be part of the original preview.
CREATE FUNCTION check_preview_arm() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS (SELECT FROM eval_studies WHERE study_id = NEW.study_id
                   AND manifest->'arms'->>NEW.arm_code = NEW.config_digest) THEN
        RAISE EXCEPTION 'arm outside preview' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER preview_arm BEFORE INSERT ON study_arms FOR EACH ROW EXECUTE FUNCTION check_preview_arm();

-- The header, suites, decision and slots arrive in separate statements. At
-- commit they must describe exactly the same registration and approval.
CREATE FUNCTION check_sealed_batch() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE r experiment_registrations%ROWTYPE;
BEGIN
    -- Serialize the first use of an ID across the legacy and governed paths.
    PERFORM pg_advisory_xact_lock(hashtextextended(NEW.registration_id::text, 15));
    SELECT * INTO r FROM experiment_registrations WHERE registration_id = NEW.registration_id;
    IF NOT FOUND THEN
        IF TG_TABLE_NAME = 'job_grants' AND EXISTS (
            SELECT FROM benchmark_suites WHERE suite_id = NEW.suite_id
        ) THEN
            RAISE EXCEPTION 'catalog grant without registration' USING ERRCODE = '23514';
        END IF;
        RETURN NULL; -- Standalone V2 fixture or pre-migration grant.
    END IF;

    IF TG_TABLE_NAME IN ('experiment_registrations','registration_suites') THEN
        IF NOT coalesce(r.manifest->'arms' ?& ARRAY['A','B'], false)
           OR r.manifest->'arms' IS DISTINCT FROM
              (SELECT jsonb_object_agg(arm_code,config_digest) FROM study_arms WHERE study_id = r.study_id)
           OR coalesce(jsonb_array_length(r.manifest->'suites'),0) = 0
           OR jsonb_array_length(r.manifest->'suites') <>
              (SELECT count(*) FROM registration_suites WHERE registration_id = r.registration_id)
           OR EXISTS (SELECT FROM registration_suites s WHERE s.registration_id = r.registration_id
                      AND NOT (r.manifest->'suites' @> jsonb_build_array(to_jsonb(s) - 'registration_id'))) THEN
            RAISE EXCEPTION 'registration scope differs from preview' USING ERRCODE = '23514';
        END IF;
    END IF;

    -- sealed_test_grants has an APPROVED-only FK. No ordinary V2 grant
    -- may extend, preempt or resurrect a pending, rejected or approved batch.
    IF EXISTS (SELECT FROM job_grants j LEFT JOIN sealed_test_grants g USING (grant_id)
               WHERE j.registration_id = r.registration_id AND g.grant_id IS NULL) THEN
        RAISE EXCEPTION 'unallocated governed grant' USING ERRCODE = '23514';
    END IF;
    IF EXISTS (SELECT FROM registration_decisions
               WHERE registration_id = r.registration_id AND decision = 'APPROVED')
       AND EXISTS (
           SELECT FROM registration_suites s CROSS JOIN study_arms a
           LEFT JOIN sealed_test_grants g ON g.registration_id = s.registration_id AND g.suite_id = s.suite_id
           LEFT JOIN grant_arms ga ON ga.grant_id = g.grant_id AND ga.arm_id = a.arm_id
           WHERE s.registration_id = r.registration_id AND a.study_id = r.study_id AND ga.arm_id IS NULL
       ) THEN
        RAISE EXCEPTION 'incomplete approved batch' USING ERRCODE = '23514';
    END IF;
    RETURN NULL;
END;
$$;
DO $$
DECLARE rel text;
BEGIN
    FOREACH rel IN ARRAY ARRAY['experiment_registrations','registration_suites','registration_decisions','job_grants'] LOOP
        EXECUTE format('CREATE CONSTRAINT TRIGGER sealed_batch AFTER INSERT ON %I
            DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION check_sealed_batch()', rel);
    END LOOP;
END;
$$;

-- A V2 admission cannot bypass a governed study by dropping its grant or
-- substituting policy, plan bytes or a different document/arm coordinate.
CREATE FUNCTION check_governed_admission() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS (SELECT FROM eval_studies WHERE study_id = NEW.study_id)
       AND NOT EXISTS (SELECT FROM experiment_registrations WHERE registration_id = NEW.registration_id)
       AND NOT EXISTS (SELECT FROM benchmark_suites WHERE suite_id = NEW.suite_id AND split = 'sealed_test')
       AND NOT EXISTS (SELECT FROM suite_members m JOIN benchmark_suites s USING (suite_id)
                       WHERE m.member_id = NEW.member_id AND s.split = 'sealed_test') THEN
        RETURN NEW;
    END IF;
    IF NOT EXISTS (
        SELECT FROM experiment_registrations r JOIN sealed_test_grants g USING (registration_id)
        JOIN grant_arms ga USING (grant_id,pool_id) JOIN study_arms a USING (arm_id,config_digest)
        CROSS JOIN LATERAL jsonb_array_elements(r.manifest->'plans') AS p(item)
        WHERE r.registration_id = NEW.registration_id AND r.study_id = NEW.study_id AND r.registered_by = NEW.owner_id
          AND g.suite_id = NEW.suite_id AND g.grant_id = NEW.grant_id AND a.arm_id = NEW.arm_id
          AND item->>'suite_id' = NEW.suite_id::text AND item->>'member_id' = NEW.member_id::text
          AND item->>'arm_code' = a.arm_code AND item->'policy' = NEW.execution_policy
          AND item->'expected' = NEW.expected AND NEW.expected->>'plan_digest' = NEW.plan_digest
          AND NEW.expected->>'plan_ref' = NEW.plan_ref AND NEW.expected->>'experiment_id' = NEW.experiment_id
    ) OR EXISTS (SELECT FROM job_grants WHERE registration_id = NEW.registration_id
                 AND (revoked_at IS NOT NULL OR expires_at <= clock_timestamp())) THEN
        RAISE EXCEPTION 'admission outside approved scope' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER governed_admission BEFORE INSERT ON job_admissions
    FOR EACH ROW EXECUTE FUNCTION check_governed_admission();

-- An exception binds two frozen registrations. Many proposals can be reviewed,
-- but a closed batch can support only one additional approved batch.
CREATE TABLE exception_requests (
    registration_id uuid PRIMARY KEY REFERENCES experiment_registrations,
    reference_registration_id uuid NOT NULL REFERENCES registration_decisions,
    requested_by text NOT NULL,
    requested_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    exception_reason text NOT NULL CHECK (btrim(exception_reason) <> ''),
    exception_digest job_digest NOT NULL,
    CHECK (registration_id <> reference_registration_id),
    UNIQUE (registration_id, reference_registration_id, exception_digest)
);
CREATE TABLE exception_approvals (
    registration_id uuid PRIMARY KEY,
    reference_registration_id uuid NOT NULL UNIQUE,
    exception_digest job_digest NOT NULL,
    decision text GENERATED ALWAYS AS ('APPROVED'::text) STORED,
    FOREIGN KEY (registration_id, decision) REFERENCES registration_decisions (registration_id, decision),
    FOREIGN KEY (registration_id, reference_registration_id, exception_digest)
        REFERENCES exception_requests (registration_id, reference_registration_id, exception_digest)
);
CREATE TRIGGER immutable BEFORE UPDATE OR DELETE ON exception_requests
    FOR EACH ROW EXECUTE FUNCTION forbid_job_rewrite();
CREATE TRIGGER immutable BEFORE UPDATE OR DELETE ON exception_approvals
    FOR EACH ROW EXECUTE FUNCTION forbid_job_rewrite();
REVOKE UPDATE, DELETE, TRUNCATE ON exception_requests, exception_approvals FROM PUBLIC;

-- A still usable grant, including an approved but unstarted batch, is not
-- grounds for a second batch. Never chain exceptions or transfer them between
-- owners, document versions or domains.
CREATE FUNCTION eligible_exception_reference(target uuid, original uuid) RETURNS boolean
LANGUAGE sql STABLE AS $$
    SELECT EXISTS (
        SELECT FROM experiment_registrations r JOIN registration_decisions d USING (registration_id)
        JOIN experiment_registrations t ON t.registration_id = target AND t.registered_by = r.registered_by
        WHERE r.registration_id = original AND original <> target AND d.decision = 'APPROVED'
          AND NOT EXISTS (SELECT FROM exception_approvals WHERE registration_id = original)
          AND ARRAY(SELECT suite_id FROM registration_suites WHERE registration_id = original ORDER BY suite_id)
            = ARRAY(SELECT suite_id FROM registration_suites WHERE registration_id = target ORDER BY suite_id)
          AND (
              EXISTS (SELECT FROM job_grants WHERE registration_id = original
                      AND (revoked_at IS NOT NULL OR expires_at <= clock_timestamp()))
              OR (SELECT count(*) = jsonb_array_length(r.manifest->'plans')
                         AND bool_and(status IN ('COMPLETED','CANCELLED','FAILED'))
                  FROM eval_jobs WHERE registration_id = original)
          )
    )
$$;

CREATE FUNCTION check_exception_request() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM 1 FROM experiment_registrations WHERE registration_id = NEW.registration_id
        AND registered_by = NEW.requested_by FOR UPDATE;
    IF NOT FOUND OR EXISTS (SELECT FROM registration_decisions WHERE registration_id = NEW.registration_id)
       OR NOT eligible_exception_reference(NEW.registration_id, NEW.reference_registration_id) THEN
        RAISE EXCEPTION 'invalid exception reference' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER exception_scope BEFORE INSERT ON exception_requests
    FOR EACH ROW EXECUTE FUNCTION check_exception_request();

-- The per-pool and per-configuration positions are always append-only.
-- An approved exception authorizes only its own next positions, and never
-- changes either limit on the pool shared by other studies.
CREATE FUNCTION check_holdout_slot() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    limits holdout_pools%ROWTYPE;
    registration uuid;
    position_used bigint;
    over_limit boolean;
BEGIN
    SELECT * INTO STRICT limits FROM holdout_pools WHERE pool_id = NEW.pool_id FOR UPDATE;
    IF TG_TABLE_NAME = 'grant_arms' THEN
        SELECT g.registration_id INTO registration
        FROM sealed_test_grants g JOIN experiment_registrations r USING (registration_id)
        JOIN study_arms a USING (study_id)
        WHERE g.grant_id = NEW.grant_id AND g.pool_id = NEW.pool_id AND a.arm_id = NEW.arm_id;
        SELECT coalesce(max(arm_slot),0) INTO position_used FROM grant_arms
            WHERE pool_id = NEW.pool_id AND config_digest = NEW.config_digest;
        IF registration IS NULL OR NEW.arm_slot <> position_used + 1 THEN
            RAISE EXCEPTION 'invalid arm allocation' USING ERRCODE = '23514';
        END IF;
        over_limit := NEW.arm_slot > limits.arm_limit;
    ELSE
        registration := NEW.registration_id;
        SELECT coalesce(max(batch_slot),0) INTO position_used FROM sealed_test_grants WHERE pool_id = NEW.pool_id;
        IF NEW.batch_slot <> position_used + 1 THEN
            RAISE EXCEPTION 'invalid batch allocation' USING ERRCODE = '23514';
        END IF;
        over_limit := NEW.batch_slot > limits.batch_limit;
    END IF;
    IF (over_limit OR EXISTS (SELECT FROM exception_requests WHERE registration_id = registration))
       AND NOT EXISTS (SELECT FROM exception_approvals WHERE registration_id = registration) THEN
        RAISE EXCEPTION 'exception approval required' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER check_batch BEFORE INSERT ON sealed_test_grants FOR EACH ROW EXECUTE FUNCTION check_holdout_slot();
CREATE TRIGGER check_arm BEFORE INSERT ON grant_arms FOR EACH ROW EXECUTE FUNCTION check_holdout_slot();

-- Derive the classification from immutable facts. Additional batches remain
-- exploratory even in pools whose predeclared limit is greater than one.
CREATE VIEW exploratory_registrations AS
    SELECT registration_id FROM exception_approvals
    UNION
    SELECT registration_id FROM sealed_test_grants WHERE batch_slot > 1;

CREATE FUNCTION study_classification(id uuid) RETURNS text LANGUAGE sql STABLE AS $$
    SELECT CASE WHEN r.manifest->>'classification' = 'CONFIRMATORY'
                     AND NOT EXISTS (SELECT FROM exploratory_registrations WHERE registration_id = id)
                THEN 'CONFIRMATORY' ELSE 'EXPLORATORY' END
    FROM experiment_registrations r WHERE r.registration_id = id
$$;
