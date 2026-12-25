-- Expand the immutable plan matrix once per registration, even for direct
-- database admissions. A plan must match both its approved coordinate and
-- the custodian's exact publication. No extra mutable plan index is needed.
CREATE FUNCTION approved_study_plans(target uuid)
RETURNS TABLE(owner_id text, study_id uuid, registration_id uuid, suite_id uuid,
              member_id uuid, arm_id uuid, grant_id uuid, experiment_id text,
              plan_ref text, plan_digest text, execution_policy jsonb, expected jsonb)
LANGUAGE sql STABLE AS $$
    WITH study AS MATERIALIZED (
        SELECT r.registered_by, r.study_id, r.registration_id, r.manifest->'analysis' AS analysis,
               r.manifest->'plans' AS matrix
        FROM experiment_registrations r WHERE r.registration_id = target
    ), plans AS MATERIALIZED (
        SELECT r.registered_by, r.study_id, r.registration_id, r.analysis, p.*
        FROM study r CROSS JOIN LATERAL jsonb_to_recordset(r.matrix)
            AS p(suite_id uuid, batch_id uuid, member_id uuid, arm_code text, policy jsonb, expected jsonb)
    )
    SELECT p.registered_by, p.study_id, p.registration_id, p.suite_id, p.member_id,
           a.arm_id, g.grant_id, p.expected->>'experiment_id', p.expected->>'plan_ref',
           p.expected->>'plan_digest', p.policy || jsonb_build_object('analysis',p.analysis), p.expected
    FROM plans p
    JOIN registration_suites s USING (registration_id, suite_id, batch_id)
    -- A batch prefix alone can identify tens of thousands of plans. Require
    -- the complete publication key before looking up its one immutable row.
    CROSS JOIN LATERAL (
        SELECT 1 FROM suite_plans b
        WHERE (b.batch_id,b.member_id,b.arm_code) = (p.batch_id,p.member_id,p.arm_code)
          AND b.suite_id=p.suite_id AND b.expected=p.expected
        LIMIT 1
    ) AS publication
    JOIN sealed_test_grants g USING (registration_id, suite_id, pool_id)
    JOIN grant_arms ga USING (grant_id, pool_id)
    JOIN study_arms a USING (study_id, arm_id, config_digest, arm_code)
    WHERE a.config_digest = p.expected->>'config_digest'
$$;

DROP TRIGGER governed_admission ON job_admissions;
CREATE OR REPLACE FUNCTION check_governed_admission() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (
        WITH governed AS MATERIALIZED (
            SELECT n.* FROM admissions n
            WHERE EXISTS (SELECT FROM eval_studies WHERE study_id=n.study_id)
               OR EXISTS (SELECT FROM experiment_registrations WHERE registration_id=n.registration_id)
               OR EXISTS (SELECT FROM study_arms WHERE arm_id=n.arm_id)
               OR n.expected->>'split'='sealed_test'
               OR EXISTS (SELECT FROM benchmark_suites WHERE suite_id=n.suite_id AND split='sealed_test')
               OR EXISTS (SELECT FROM suite_members m JOIN benchmark_suites s USING (suite_id)
                          WHERE m.member_id=n.member_id AND s.split='sealed_test')
        ), approved AS MATERIALIZED (
            SELECT p.* FROM (SELECT DISTINCT registration_id FROM governed) r
            CROSS JOIN LATERAL approved_study_plans(r.registration_id) p
            WHERE NOT EXISTS (SELECT FROM job_grants g WHERE g.registration_id=r.registration_id
                              AND (g.revoked_at IS NOT NULL OR g.expires_at <= clock_timestamp()))
        )
        SELECT FROM (SELECT registration_id, count(*) AS total FROM governed GROUP BY registration_id) n
        LEFT JOIN experiment_registrations r USING (registration_id)
        WHERE n.total IS DISTINCT FROM jsonb_array_length(r.manifest->'plans')
        UNION ALL
        -- Compare entire relations. A correlated lookup can cause a disk
        -- scan of the complete materialized matrix for each admitted job.
        SELECT FROM (
            SELECT owner_id,study_id,registration_id,suite_id,member_id,arm_id,grant_id,
                   experiment_id,plan_ref,plan_digest::text,execution_policy,expected
            FROM governed
            EXCEPT SELECT * FROM approved
        ) AS unmatched
    ) THEN
        RAISE EXCEPTION 'admission outside approved scope' USING ERRCODE = '23514';
    END IF;
    RETURN NULL;
END;
$$;
CREATE TRIGGER governed_admission AFTER INSERT ON job_admissions
    REFERENCING NEW TABLE AS admissions
    FOR EACH STATEMENT EXECUTE FUNCTION check_governed_admission();

-- Admitting the entire matrix also requires queuing exactly that matrix.
-- Only the derived index source job ID is added at launch. Both jobs must
-- share the same member, grant and immutable sharing policy.
CREATE FUNCTION check_governed_jobs() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (
        -- Compare the two sets by unique admission ID. A full join detects
        -- extras on either side and never needs to hash full JSON policies
        -- or repeatedly scan the uncommitted batch.
        WITH governed AS MATERIALIZED (
            SELECT j.*, j.execution_policy #- '{index_snapshot,source_job_id}' AS submitted
            FROM queued j
            WHERE EXISTS (SELECT FROM experiment_registrations WHERE registration_id=j.registration_id)
               OR EXISTS (SELECT FROM eval_studies WHERE study_id=j.study_id)
               OR EXISTS (SELECT FROM study_arms WHERE arm_id=j.arm_id)
               OR EXISTS (SELECT FROM benchmark_suites WHERE suite_id=j.suite_id AND split='sealed_test')
               OR EXISTS (SELECT FROM suite_members m JOIN benchmark_suites s USING(suite_id)
                          WHERE m.member_id=j.member_id AND s.split='sealed_test')
        ), batches AS MATERIALIZED (
            SELECT registration_id, count(*) AS total FROM governed GROUP BY registration_id
        ), admitted AS (
            SELECT * FROM job_admissions
            WHERE registration_id IN (SELECT registration_id FROM batches)
        ), shared AS (
            SELECT execution_policy, submitted,
                   min(job_id::text) FILTER (WHERE experiment_id =
                       submitted#>>'{index_snapshot,experiment_ids,0}') OVER (
                           PARTITION BY registration_id, grant_id, member_id, submitted->'index_snapshot'
                       ) AS source_id
            FROM governed WHERE submitted ? 'index_snapshot'
        )
        SELECT FROM batches j LEFT JOIN experiment_registrations r USING(registration_id)
        WHERE j.total IS DISTINCT FROM jsonb_array_length(r.manifest->'plans')
           OR EXISTS (SELECT FROM job_grants g WHERE g.registration_id=j.registration_id
                      AND (g.revoked_at IS NOT NULL OR g.expires_at<=clock_timestamp()))
        UNION ALL
        SELECT FROM governed j FULL JOIN admitted a ON a.admission_id=j.admission_id
        WHERE j.admission_id IS NULL OR a.admission_id IS NULL
           OR (j.study_id,j.registration_id,j.suite_id,j.member_id,j.arm_id,j.grant_id,
               j.experiment_id,j.plan_ref,j.plan_digest,j.submitted)
              IS DISTINCT FROM
              (a.study_id,a.registration_id,a.suite_id,a.member_id,a.arm_id,a.grant_id,
               a.experiment_id,a.plan_ref,a.plan_digest,a.execution_policy)
           OR j.status<>'QUEUED' OR j.completed<>0
           OR j.total IS DISTINCT FROM jsonb_array_length(a.expected->'case_ids') * (a.expected->>'repetitions')::int
        UNION ALL
        SELECT FROM shared
        WHERE source_id IS NULL OR execution_policy IS DISTINCT FROM
            jsonb_set(submitted,'{index_snapshot,source_job_id}',to_jsonb(source_id))
    ) THEN
        RAISE EXCEPTION 'jobs outside approved scope' USING ERRCODE = '23514';
    END IF;
    RETURN NULL;
END;
$$;
CREATE TRIGGER governed_jobs AFTER INSERT ON eval_jobs
    REFERENCING NEW TABLE AS queued
    FOR EACH STATEMENT EXECUTE FUNCTION check_governed_jobs();

CREATE INDEX paused_registration ON eval_jobs(registration_id)
    WHERE status='NEEDS_REVIEW' OR reason_code='RESOLVED';
