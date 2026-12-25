package io.rageval.controlplane.jobs;

import static org.assertj.core.api.Assertions.assertThat;

import io.rageval.controlplane.GatewayTestSupport;
import java.util.UUID;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.CsvSource;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.transaction.annotation.Transactional;

/** Exercise both axes of the ledger with real database rows and no upstream calls. */
@Transactional
class StudyMeteringCapacityIT extends GatewayTestSupport {
    private static final String PIN = "sha256:" + "a".repeat(64);
    private final UUID registration = UUID.randomUUID();
    @Autowired StudyReports reports;

    @ParameterizedTest
    @CsvSource({"20440,1", "1,120000"})
    void findOneMissingCallAndThenVerifyEveryCoordinate(int jobs, int questions) {
        // No statistics on the new rows until after the report transaction.
        jdbc.execute("SET LOCAL statement_timeout='120s'");
        jdbc.execute("ANALYZE job_admissions,eval_jobs,eval_runs,eval_case_checkpoints,llm_usage_ledger");
        assertThat(jdbc.update("""
                WITH admitted AS (
                    INSERT INTO job_admissions(owner_id,study_id,registration_id,suite_id,member_id,arm_id,
                        experiment_id,plan_ref,plan_digest,execution_policy,expected)
                    SELECT 'synthetic',gen_random_uuid(),?,gen_random_uuid(),gen_random_uuid(),gen_random_uuid(),
                           'experiment-'||n,'plan',?,
                           '{"model_profile":"answer-only/1","allowed_models":["mock/test-chat@r1"]}',
                           '{"split":"dev","repetitions":1,"warmup_queries":0,"query_mode":"closed_book",
                             "research":{"adapter_id":"closed-book","generation_model":"mock/test-chat@r1"}}'
                    FROM generate_series(1,?) n RETURNING *
                ), completed AS (
                    INSERT INTO eval_jobs(admission_id,study_id,registration_id,suite_id,member_id,arm_id,
                        experiment_id,plan_ref,plan_digest,execution_policy,status,total,completed)
                    SELECT admission_id,study_id,registration_id,suite_id,member_id,arm_id,
                           experiment_id,plan_ref,plan_digest,execution_policy,'COMPLETED',?,?
                    FROM admitted RETURNING job_id
                ), runs AS (
                    INSERT INTO eval_runs(job_id,run_id,record_ref,record_state,artifact_ref,artifact_digest,verified_at)
                    SELECT job_id,job_id::text,'record','completed','result',?,now() FROM completed RETURNING run_pk
                )
                INSERT INTO eval_case_checkpoints(run_pk,repetition,case_id,seed,attempt_id,lease_epoch,
                    binding_digest,status,receipt_ref,receipt_digest)
                SELECT run_pk,1,'case-'||n,17,gen_random_uuid(),1,?,'VERIFIED','receipt',?
                FROM runs CROSS JOIN generate_series(1,?) n
                """, registration, PIN, jobs, questions, questions, PIN, PIN, PIN, questions)).isEqualTo(jobs * questions);
        var omitted = jdbc.queryForObject("""
                SELECT c.attempt_id FROM eval_case_checkpoints c JOIN eval_runs r USING(run_pk)
                JOIN eval_jobs j USING(job_id) WHERE j.registration_id=? LIMIT 1
                """, UUID.class, registration);
        assertThat(recordCalls(omitted, false)).isEqualTo(jobs * questions - 1);
        assertThat(reports.meteringGaps(registration)).singleElement().satisfies(gap -> {
            assertThat(gap.reason()).isEqualTo("MISSING_CHAT");
            assertThat(gap.attempt()).isEqualTo(omitted);
        });
        assertThat(recordCalls(omitted, true)).isOne();
        assertThat(reports.meteringGaps(registration)).isEmpty();
    }

    private int recordCalls(UUID omitted, boolean fillGap) {
        return jdbc.update("""
                INSERT INTO llm_usage_ledger(registration_id,job_id,run_id,phase,checkpoint_id,attempt_id,case_id,
                    repetition,route,trace_id,call_id,attempt_no,provider,model,model_revision,
                    input_tokens,output_tokens,latency_ms,cache_hit,outcome,finished_at)
                SELECT j.registration_id,r.job_id,r.run_id,'query',c.checkpoint_id,c.attempt_id,c.case_id,
                       c.repetition,?,'trace',gen_random_uuid(),1,'mock','test-chat','r1',7,2,10,false,'SUCCESS',now()
                FROM eval_case_checkpoints c JOIN eval_runs r USING(run_pk) JOIN eval_jobs j USING(job_id)
                WHERE j.registration_id=? AND (c.attempt_id=?)=?
                """, CHAT, registration, omitted, fillGap);
    }
}
