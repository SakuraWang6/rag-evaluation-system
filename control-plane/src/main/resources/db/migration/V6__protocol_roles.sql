-- Valid roles are determined by the frozen, versioned study protocol.
-- Keep the database boundary path-safe and retain all historical role keys.
ALTER TABLE suite_plans DROP CONSTRAINT suite_plans_arm_code_check,
    ADD CONSTRAINT suite_plan_role_key CHECK (arm_code ~ '^[A-Za-z0-9_-]{1,64}$');


CREATE OR REPLACE FUNCTION check_sealed_batch() RETURNS trigger LANGUAGE plpgsql AS $$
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
        IF NOT coalesce(CASE coalesce(r.manifest #>> '{analysis,protocol,version}', 'native-context/1')
                WHEN 'native-context/1' THEN r.manifest->'arms' ?& ARRAY['A','B']
                    AND (r.manifest->'arms') - ARRAY['A','B','C','D'] = '{}'::jsonb
                WHEN 'hybrid-version/1' THEN r.manifest->'arms' ?& ARRAY['baseline','candidate']
                    AND (r.manifest->'arms') - ARRAY['baseline','candidate'] = '{}'::jsonb
                    AND r.manifest #> '{analysis,protocol,pair}' = '["baseline","candidate"]'::jsonb
                ELSE false END, false)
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
