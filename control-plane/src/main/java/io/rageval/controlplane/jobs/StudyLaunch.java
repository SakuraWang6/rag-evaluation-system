package io.rageval.controlplane.jobs;

import static io.rageval.controlplane.jobs.Job.field;
import static io.rageval.controlplane.jobs.Job.require;

import com.fasterxml.jackson.databind.JsonNode;
import io.rageval.controlplane.api.CorrelationFilter;
import java.util.UUID;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.stereotype.Component;
import org.springframework.transaction.annotation.Propagation;
import org.springframework.transaction.annotation.Transactional;

/** Launch the approved matrix under the registration and grant locks held by StudyService. */
@Component
@Transactional(propagation = Propagation.MANDATORY)
class StudyLaunch {
    private final JdbcTemplate jdbc;
    private final JobAdmission admission;

    StudyLaunch(JobStore store, JobAdmission admission) {
        this.jdbc = store.jdbc;
        this.admission = admission;
    }

    void enqueue(UUID study, UUID registration, String owner, JsonNode plans) {
        int queries = 0;
        for (var item : plans) {
            JsonNode plan = item.required("expected");
            JsonNode policy = item.required("policy");
            if (!plan.at("/research/synthetic").asBoolean(false)) {
                ModelStages.resolve(plan, policy);
            }
            queries += admission.validate(plan, policy);
            if (policy.has("index_snapshot")) {
                var snapshot = policy.required("index_snapshot");
                var ids = JobAdmission.sharingExperiments(snapshot);
                String experiment = field(plan, "experiment_id");
                require(!snapshot.has("source_job_id") && (experiment.equals(ids.get(0).textValue())
                        || ids.size() == 2 && experiment.equals(ids.get(1).textValue())), 403, "SHARING_NOT_AUTHORIZED");
            }
        }
        int admitted = jdbc.update("""
                INSERT INTO job_admissions (owner_id, study_id, registration_id, suite_id, member_id, arm_id, grant_id,
                    experiment_id, plan_ref, plan_digest, execution_policy, expected)
                SELECT * FROM approved_study_plans(?) WHERE study_id=? AND owner_id=?
                """, registration, study, owner);
        require(admitted == plans.size(), 409, "INVALID_ALLOCATION");

        // Generate job IDs once. Resolve the shared index only within the same
        // member, grant and exact sharing group. A window avoids a quadratic
        // self-join when the new admissions are invisible to planner statistics.
        int queued = jdbc.update("""
                WITH batch AS MATERIALIZED (
                    SELECT j.admission_id, j.study_id, j.registration_id, j.suite_id, j.member_id, j.arm_id,
                           j.grant_id, j.experiment_id, j.plan_ref, j.plan_digest, j.execution_policy,
                           j.execution_policy->'index_snapshot' AS snapshot, gen_random_uuid() AS job_id,
                           jsonb_array_length(j.expected->'case_ids') * (j.expected->>'repetitions')::int AS total,
                           a.arm_code
                    FROM job_admissions j JOIN study_arms a ON a.arm_id=j.arm_id WHERE j.registration_id=?
                ), shared AS (
                    SELECT b.*, min(job_id::text) FILTER (WHERE experiment_id=snapshot#>>'{experiment_ids,0}')
                           OVER (PARTITION BY member_id, grant_id, snapshot) AS source_id
                    FROM batch b
                )
                INSERT INTO eval_jobs (job_id, admission_id, study_id, registration_id, suite_id, member_id, arm_id,
                    grant_id, experiment_id, plan_ref, plan_digest, execution_policy, status, total, trace_id)
                SELECT b.job_id, b.admission_id, b.study_id, b.registration_id, b.suite_id, b.member_id, b.arm_id,
                    b.grant_id, b.experiment_id, b.plan_ref, b.plan_digest,
                    CASE WHEN b.snapshot IS NULL THEN b.execution_policy ELSE jsonb_set(
                        b.execution_policy, '{index_snapshot,source_job_id}', to_jsonb(b.source_id)) END,
                    'QUEUED', b.total, ?
                FROM shared b
                WHERE b.snapshot IS NULL OR b.source_id IS NOT NULL
                ORDER BY b.suite_id,b.member_id,b.arm_code
                """, registration, CorrelationFilter.currentTrace());
        require(queued == admitted, 403, "SHARING_NOT_AUTHORIZED");

        // All queued rows commit together. Reserve one contiguous range for
        // audit events and advance the public cursor only once for this state.
        int events = jdbc.update("""
                WITH cursor AS (
                    INSERT INTO study_event_cursors AS c (study_id,event_seq,progress_seq,last_completed,last_status)
                    VALUES (?, ?, 1, 0, 'QUEUED')
                    ON CONFLICT (study_id) DO UPDATE SET event_seq=c.event_seq + EXCLUDED.event_seq,
                        progress_seq=c.progress_seq+1, last_completed=0, last_status='QUEUED'
                    RETURNING study_id,event_seq
                )
                INSERT INTO run_events(study_id,job_id,seq,event_type,completed,total,visibility,
                                       job_status,job_completed,job_total)
                SELECT j.study_id,j.job_id,c.event_seq - ? + row_number() OVER (ORDER BY j.created_at,j.job_id),
                       'QUEUED',0,?,'SEALED_PROGRESS_ONLY',j.status,j.completed,j.total
                FROM eval_jobs j JOIN cursor c USING(study_id) WHERE j.registration_id=?
                """, study, queued, queued, queries, registration);
        require(events == queued, 409, "PARTIAL_BATCH");
    }
}
