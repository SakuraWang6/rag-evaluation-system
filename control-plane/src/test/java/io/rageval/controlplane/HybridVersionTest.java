package io.rageval.controlplane;

import static org.assertj.core.api.Assertions.assertThat;

import com.fasterxml.jackson.databind.node.ObjectNode;
import io.rageval.controlplane.jobs.ReportBarrier;
import java.nio.file.Files;
import java.util.List;
import java.util.UUID;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;
import org.junit.jupiter.api.Test;

/** Real isolated Hybrid Workers and a simulated provider. No LightRAG runtime or model needed. */
class HybridVersionTest extends MeteredStudySupport {
    @Test
    void pairedVersionsRecoverAndFreezeThroughTheSameStudyApi() throws Exception {
        ENGINE.stop();
        Files.writeString(home.resolve("prepare-versions"), "");
        ENGINE.start(home, port);
        expectedTemperature = 0;
        respondToRequest(this::upstream);
        var catalog = postAs("curator", "custodian", "suites",
                (ObjectNode) mapper.readTree(home.resolve("version-suite.json").toFile()), 201);
        var study = studyBody(List.of(UUID.fromString(catalog.required("suite_id").asText())));
        study.put("protocol_version", "hybrid-version/1").putArray("arm_codes").add("baseline").add("candidate");
        study.withObject("/analysis").put("paired_comparison", "baseline:candidate");
        study.withObject("/execution_policy").put("share_index", false).putArray("allowed_models")
                .add("mock/test-chat@r1").add("mock/test-embed@r1");
        postAs("owner", "researcher", "studies", study.deepCopy().put("protocol_version", "unknown/1"), 422);
        var invalid = study.deepCopy();
        invalid.withObject("/execution_policy").put("share_index", true);
        postAs("owner", "researcher", "studies", invalid, 409);
        assertThat(count("SELECT count(*) FROM sealed_test_grants")).isZero();
        assertThat(requests).isEmpty();

        var registration = approveAndStart(study);
        assertThat(count("""
                SELECT count(DISTINCT expected #>> '{research,version_digest}') FROM job_admissions
                WHERE execution_policy #>> '{analysis,protocol,version}'='hybrid-version/1'
                AND NOT jsonb_exists(execution_policy,'index_snapshot')
                """)).isEqualTo(2);
        var batch = jdbc.queryForList("SELECT job_id FROM eval_jobs ORDER BY created_at,job_id", UUID.class);
        UUID first = batch.getFirst();
        interrupt(first, "artifact", 1);
        assertThat(answers.get()).isEqualTo(2);
        expire(first);
        ENGINE.start(home, port);
        for (UUID job : batch) {
            dispatch(job);
            expect(job, "COMPLETED");
            ENGINE.verify(home, runId(job));
        }
        assertThat(answers.get()).isEqualTo(4);
        assertThat(requests).hasSize(16);
        assertThat(count("SELECT count(*) FROM llm_usage_ledger WHERE outcome='SUCCESS'")).isEqualTo(16);
        assertThat(count("SELECT count(*) FROM eval_case_checkpoints WHERE status='VERIFIED'")).isEqualTo(4);
        // A late adjustment to one query changes the submitted binding even
        // though the run digests and metering eligibility remain unchanged.
        try (var pool = Executors.newVirtualThreadPerTaskExecutor(); var barrier = new ReportBarrier(stubPython, true)) {
            var pending = pool.submit(() -> write("curator", "custodian", API + "reports", registration, "metered"));
            barrier.awaitResponse();
            assertThat(jdbc.update("""
                    UPDATE llm_usage_ledger SET input_tokens=input_tokens+1 WHERE usage_id=(
                        SELECT usage_id FROM llm_usage_ledger WHERE phase='query' AND outcome='SUCCESS' LIMIT 1)
                    """)).isOne();
            barrier.resume();
            var stale = pending.get(4, TimeUnit.SECONDS);
            assertThat(stale.status()).isEqualTo(409);
            assertThat(stale.body().required("code").asText()).isEqualTo("REPORT_INPUT_DRIFT");
            assertThat(count("SELECT count(*) FROM study_reports")).isZero();
            assertThat(count("SELECT count(*) FROM idempotency_records WHERE operation='report.freeze'")).isZero();
            barrier.check();
        }
        // Only successful query calls in this registration count, including embeddings with no output.
        assertThat(jdbc.update("""
                WITH query AS (SELECT * FROM llm_usage_ledger
                    WHERE phase='query' AND outcome='SUCCESS' AND route='/v1/embeddings' LIMIT 1)
                INSERT INTO llm_usage_ledger (registration_id,job_id,run_id,phase,checkpoint_id,attempt_id,case_id,
                    repetition,route,trace_id,call_id,attempt_no,provider,model,model_revision,
                    input_tokens,output_tokens,latency_ms,cache_hit,outcome,finished_at)
                SELECT x.registration_id,q.job_id,q.run_id,q.phase,q.checkpoint_id,q.attempt_id,q.case_id,
                       q.repetition,q.route,q.trace_id,gen_random_uuid(),1,q.provider,q.model,q.model_revision,
                       x.tokens,NULL,10,false,x.outcome,now()
                FROM query q CROSS JOIN LATERAL (VALUES
                    (q.registration_id,11,'SUCCESS'),(q.registration_id,222,'UPSTREAM_429'),
                    (gen_random_uuid(),3333,'SUCCESS')
                ) x(registration_id,tokens,outcome)
                """)).isEqualTo(3);
        var fresh = write("curator", "custodian", API + "reports", registration, "metered");
        assertThat(fresh.status()).as(fresh.body().toString()).isEqualTo(201);
        var report = (ObjectNode) fresh.body();
        assertThat(answers.get()).isEqualTo(4);
        assertThat(report.required("classification").asText()).isEqualTo("CONFIRMATORY");
        assertThat(report.required("report_digest").asText()).startsWith("sha256:");
        verifySyntheticResults(report);
    }
}
