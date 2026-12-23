package io.rageval.controlplane;

import static org.assertj.core.api.Assertions.assertThat;

import com.fasterxml.jackson.databind.node.ObjectNode;
import java.nio.file.Files;
import java.util.List;
import java.util.UUID;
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
        var report = postAs("curator", "custodian", "reports", registration, 201);
        assertThat(report.required("classification").asText()).isEqualTo("CONFIRMATORY");
        assertThat(report.required("report_digest").asText()).startsWith("sha256:");
        verifySyntheticResults(report);
    }
}
