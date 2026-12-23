package io.rageval.controlplane.jobs;

import static java.util.UUID.randomUUID;
import static org.assertj.core.api.Assertions.assertThat;

import io.rageval.controlplane.GatewayTestSupport;
import java.util.List;
import java.util.UUID;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.transaction.annotation.Transactional;

/** Exercise the report gate with deliberately incomplete versions of an otherwise valid ledger. */
@Transactional
class StudyMeteringTest extends GatewayTestSupport {
    private static final String PIN = "sha256:" + "a".repeat(64);
    private final UUID registration = randomUUID();
    private final UUID source = randomUUID();
    @Autowired StudyReports reports;

    @BeforeEach
    void completeLedger() {
        addRun("A", source, "lightrag");
        addRun("B", randomUUID(), "lightrag");
        addRun("C", randomUUID(), "hybrid-rag");
        addRun("D", randomUUID(), "closed-book");
        for (int round = 1; round <= 2; round++) {
            call("A", "ingestion", round, CHAT);
            call("A", "ingestion", round, EMBEDDINGS);
            for (String arm : List.of("A", "B")) {
                call(arm, "warmup", round, CHAT);
                call(arm, "warmup", round, EMBEDDINGS);
                call(arm, "query", round, EMBEDDINGS);
                call(arm, "query", round, CHAT);
            }
            for (String arm : List.of("A", "B", "C", "D")) {
                call(arm, "query", round, CHAT);
            }
        }
    }

    private void addRun(String arm, UUID job, String adapter) {
        var policy = mapper.createObjectNode();
        var allowed = policy.putArray("allowed_models").add("mock/test-chat@r1");
        if (!arm.equals("D")) {
            allowed.add("mock/shared@r1");
        }
        if (adapter.equals("lightrag")) {
            policy.putObject("index_snapshot").put("source_job_id", source.toString());
        }
        var expected = mapper.createObjectNode().put("repetitions", 2).put("warmup_queries", 1)
                .put("query_mode", adapter.equals("lightrag") ? "mix" : "hybrid");
        expected.putObject("research").put("adapter_id", adapter).put("generation_model", allowed.get(0).asText())
                .set("required_models", allowed);
        jdbc.update("""
                WITH admission AS (
                    INSERT INTO job_admissions (owner_id,study_id,registration_id,suite_id,member_id,arm_id,
                        experiment_id,plan_ref,plan_digest,execution_policy,expected)
                    VALUES ('tester',gen_random_uuid(),?,gen_random_uuid(),gen_random_uuid(),gen_random_uuid(),
                            ?,'plan',?,?::jsonb,?::jsonb) RETURNING *
                )
                INSERT INTO eval_jobs (job_id,admission_id,study_id,registration_id,suite_id,member_id,arm_id,
                    experiment_id,plan_ref,plan_digest,execution_policy,status,total,completed)
                SELECT ?,admission_id,study_id,registration_id,suite_id,member_id,arm_id,experiment_id,
                       plan_ref,plan_digest,execution_policy,'COMPLETED',2,2 FROM admission
                """, registration, arm, PIN, policy.toString(), expected.toString(), job);
        UUID run = jdbc.queryForObject("""
                INSERT INTO eval_runs (job_id,run_id,record_ref,record_state,artifact_ref,artifact_digest,verified_at)
                VALUES (?,?,'record','completed','result',?,now()) RETURNING run_pk
                """, UUID.class, job, arm, PIN);
        jdbc.update("""
                INSERT INTO eval_case_checkpoints (run_pk,repetition,case_id,seed,attempt_id,lease_epoch,
                    binding_digest,status,receipt_ref,receipt_digest)
                SELECT ?,n,'Q',16+n,gen_random_uuid(),1,?,'VERIFIED','receipt',? FROM generate_series(1,2) n
                """, run, PIN, PIN);
    }

    private void call(String arm, String phase, int round, String route) {
        boolean chat = route.equals(CHAT);
        jdbc.update("""
                INSERT INTO llm_usage_ledger (registration_id,job_id,run_id,phase,checkpoint_id,attempt_id,case_id,
                    repetition,warmup_index,route,trace_id,call_id,attempt_no,provider,model,model_revision,
                    input_tokens,output_tokens,latency_ms,cache_hit,outcome,finished_at)
                SELECT ?,r.job_id,r.run_id,?,c.checkpoint_id,c.attempt_id,c.case_id,?,?,?,'trace',gen_random_uuid(),1,
                       'mock',?,'r1',7,?,10,false,'SUCCESS',now()
                FROM eval_runs r LEFT JOIN eval_case_checkpoints c
                    ON c.run_pk=r.run_pk AND c.repetition=? AND ?='query' WHERE r.run_id=?
                """, registration, phase, round, phase.equals("warmup") ? 1 : null, route,
                chat ? "test-chat" : "shared", chat ? 2 : null, round, phase, arm);
    }

    @Test
    void multipleCallsAndRetryAfterProvenRejectionStillCoverEachRound() {
        assertThat(reports.fullyMetered(registration)).isTrue();
        call("A", "ingestion", 2, EMBEDDINGS);
        call("B", "query", 1, CHAT);
        call("C", "query", 1, EMBEDDINGS);
        jdbc.update("""
                UPDATE llm_usage_ledger SET attempt_no=2
                WHERE run_id='B' AND phase='query' AND repetition=1 AND route=?
                """, EMBEDDINGS);
        jdbc.update("""
                INSERT INTO llm_usage_ledger (registration_id,job_id,run_id,phase,checkpoint_id,attempt_id,case_id,
                    repetition,route,trace_id,call_id,attempt_no,provider,model,model_revision,
                    latency_ms,cache_hit,outcome,finished_at)
                SELECT registration_id,job_id,run_id,phase,checkpoint_id,attempt_id,case_id,repetition,route,
                       trace_id,call_id,1,provider,model,model_revision,1,false,'UPSTREAM_429',now()
                FROM llm_usage_ledger WHERE attempt_no=2
                """);
        assertThat(reports.fullyMetered(registration)).isTrue();
    }

    @Test
    void twoAttemptsOfOneLogicalCallCannotProveBothExtractionAndGeneration() {
        var ids = jdbc.queryForList("""
                SELECT call_id FROM llm_usage_ledger WHERE run_id='B' AND phase='query' AND repetition=2 AND route=?
                """, UUID.class, CHAT);
        assertThat(ids).hasSize(2);
        jdbc.update("UPDATE llm_usage_ledger SET call_id=?,attempt_no=2 WHERE call_id=?", ids.get(0), ids.get(1));
        assertThat(reports.fullyMetered(registration)).isFalse();
    }

    @ParameterizedTest
    @ValueSource(strings = {"ingestion", "warmup", "query"})
    void excessCallsCannotSubstituteForAnotherRoundOrRoute(String phase) {
        String arm = phase.equals("ingestion") ? "A" : "B";
        call(arm, phase, 1, EMBEDDINGS);
        call(arm, phase, 2, CHAT);
        assertThat(jdbc.update("""
                DELETE FROM llm_usage_ledger WHERE run_id=? AND phase=? AND repetition=2 AND route=?
                """, arm, phase, EMBEDDINGS)).isOne();
        assertThat(reports.fullyMetered(registration)).isFalse();
        call(arm, phase, 2, EMBEDDINGS);
        assertThat(reports.fullyMetered(registration)).isTrue();
        jdbc.update("DELETE FROM llm_usage_ledger WHERE run_id=? AND phase=? AND repetition=2 AND route=?",
                arm, phase, CHAT);
        if (phase.equals("query")) {
            call(arm, phase, 2, CHAT); // extraction alone, no generation
        }
        assertThat(reports.fullyMetered(registration)).isFalse();
    }

    @ParameterizedTest
    @ValueSource(strings = {"cache_hit=true", "cache_hit=NULL", "finished_at=NULL", "outcome='INDETERMINATE'",
            "outcome='UNKNOWN'", "input_tokens=NULL", "output_tokens=NULL", "route=NULL", "route='/v1/embeddings'",
            "model='shared'", "provider='another'", "model_revision='r2'", "case_id='other'",
            "attempt_id=gen_random_uuid()", "checkpoint_id=gen_random_uuid()", "repetition=2"})
    void oneInvalidAdditionalCallDisqualifiesAnOtherwiseCompleteLedger(String change) {
        call("A", "query", 1, CHAT);
        assertThat(jdbc.update("UPDATE llm_usage_ledger SET " + change + """
                 WHERE usage_id=(SELECT usage_id FROM llm_usage_ledger
                    WHERE run_id='A' AND phase='query' AND repetition=1 AND route=? LIMIT 1)
                """, CHAT)).isOne();
        assertThat(reports.fullyMetered(registration)).isFalse();
    }

    @Test
    void mountedArmCannotClaimItsOwnBuildOrBorrowAWarmup() {
        call("B", "ingestion", 1, EMBEDDINGS);
        assertThat(reports.fullyMetered(registration)).isFalse();
        jdbc.update("DELETE FROM llm_usage_ledger WHERE run_id='B' AND phase='ingestion'");
        assertThat(reports.fullyMetered(registration)).isTrue();
        jdbc.update("UPDATE llm_usage_ledger SET warmup_index=2 WHERE phase='warmup' AND run_id='B'");
        assertThat(reports.fullyMetered(registration)).isFalse();
    }
}
