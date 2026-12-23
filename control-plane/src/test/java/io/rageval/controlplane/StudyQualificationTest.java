package io.rageval.controlplane;

import static java.util.UUID.randomUUID;
import static org.assertj.core.api.Assertions.assertThat;

import com.fasterxml.jackson.databind.node.ObjectNode;
import java.util.List;
import java.util.UUID;
import org.junit.jupiter.api.Test;

/** Exercise pinned metadata with no provider traffic. The Python tests cover how those pins are earned. */
class StudyQualificationTest extends GovernanceSupport {
    private static final String CHAT = "mock/test-chat@r1";
    private static final String EMBEDDING = "mock/shared@r1";

    private ObjectNode proposal(String name, String embedding, String drift) throws Exception {
        var request = suiteBody(name, 1);
        for (var arm : List.of("A", "B", "C")) {
            var research = plans.get(name + "-1-" + arm).withObject("/research");
            research.put("synthetic", false).put("formal", true).put("identity_pinned", true)
                    .put("adapter_id", arm.equals("C") ? "hybrid-rag" : "lightrag")
                    .put("comparison_spec_digest", EVIDENCE).put("analysis_contract_digest", EVIDENCE)
                    .put("worker_identity_digest", EVIDENCE).put("model_lock_digest", EVIDENCE)
                    .put("latency_protocol_digest", EVIDENCE).put("generation_model", CHAT);
            research.putArray("required_models").add(CHAT).add(embedding);
            research.putArray("experiment_ids").add(name + "-1-A").add(name + "-1-B");
            if (arm.equals("B") && drift != null) {
                research.put(drift, "sha256:" + "f".repeat(64));
            }
        }
        var created = write("curator", "custodian", "/api/v1/suites", request, name);
        assertThat(created.status()).as(created.body().toString()).isEqualTo(201);
        var study = studyBody(List.of(UUID.fromString(created.body().required("suite_id").asText())));
        study.withObject("/execution_policy").putArray("allowed_models").add(CHAT).add(embedding);
        return study;
    }

    private Exchange preview(ObjectNode body) throws Exception {
        return write("owner", "researcher", "/api/v1/studies", body, randomUUID().toString());
    }

    @Test
    void comparisonWorkerAndModelRevisionsMustMatchBeforeAnyExecution() throws Exception {
        assertThat(preview(proposal("pair", EMBEDDING, "comparison_spec_digest")).status()).isEqualTo(409);
        assertThat(preview(proposal("version", EMBEDDING, "worker_identity_digest")).status()).isEqualTo(409);
        assertThat(preview(proposal("lock", EMBEDDING, "model_lock_digest")).status()).isEqualTo(409);
        assertThat(preview(proposal("route", "mock/shared@r2", null)).status()).isEqualTo(409);
        assertThat(count("SELECT count(*) FROM eval_studies")).isZero();
        assertThat(count("SELECT count(*) FROM eval_runs")).isZero();
    }

    @Test
    void confirmatoryPreviewRequiresExactScopesAndSupportedAnalysis() throws Exception {
        var request = proposal("valid", EMBEDDING, null);
        var wrong = request.deepCopy();
        wrong.withObject("/execution_policy").withArray("allowed_models").add("mock/other@r1");
        assertThat(preview(wrong).status()).isEqualTo(409);
        wrong = request.deepCopy();
        wrong.withObject("/analysis").put("correction", "none");
        assertThat(preview(wrong).status()).isEqualTo(422);
        wrong = request.deepCopy();
        wrong.withObject("/analysis").withArray("exclusions").add("omit mistakes");
        assertThat(preview(wrong).status()).isEqualTo(422);
        wrong = request.deepCopy();
        wrong.withObject("/analysis").put("gold_revealed_at", "2026-01-01");
        assertThat(preview(wrong).status()).isEqualTo(422);
        var result = preview(request);
        assertThat(result.status()).as(result.body().toString()).isEqualTo(201);
        assertThat(result.body().required("classification").asText()).isEqualTo("CONFIRMATORY");
        assertThat(count("SELECT count(*) FROM eval_jobs")).isZero();
        assertThat(count("SELECT count(*) FROM study_reports")).isZero();
    }
}
