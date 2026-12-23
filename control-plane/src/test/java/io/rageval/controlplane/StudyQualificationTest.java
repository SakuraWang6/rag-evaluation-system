package io.rageval.controlplane;

import static java.util.UUID.randomUUID;
import static org.assertj.core.api.Assertions.assertThat;

import com.fasterxml.jackson.databind.node.ObjectNode;
import io.rageval.controlplane.jobs.Lease;
import java.time.Instant;
import java.util.List;
import java.util.Map;
import java.util.UUID;
import org.junit.jupiter.api.Test;

/** Exercise pinned metadata and route permissions against a local mock upstream. */
class StudyQualificationTest extends GovernanceSupport {
    private static final String CHAT = "mock/test-chat@r1";
    private static final String EMBEDDING = "mock/test-embed@r1";

    private ObjectNode proposal(String name, String embedding, String drift) throws Exception {
        var request = suiteBody(name, 1);
        for (var arm : List.of("A", "B", "C")) {
            var research = plans.get(name + "-1-" + arm).withObject("/research");
            research.put("synthetic", false).put("formal", true).put("identity_pinned", true)
                    .put("adapter_id", arm.equals("C") ? "hybrid-rag" : "lightrag")
                    .put("comparison_spec_digest", EVIDENCE).put("analysis_contract_digest", EVIDENCE)
                    .put("worker_identity_digest", EVIDENCE).put("model_lock_digest", EVIDENCE)
                    .put("latency_protocol_digest", EVIDENCE).put("generation_model", CHAT)
                    .put("embedding_dimension", 1536);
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

    private UUID claimSource() throws Exception {
        var preview = preview(proposal("metered", EMBEDDING, null)).body();
        var pins = mapper.createObjectNode().put("study_id", preview.required("study_id").asText())
                .put("preview_digest", preview.required("preview_digest").asText());
        var request = (ObjectNode) write("owner", "researcher", "/api/v1/registrations", pins, "register").body();
        String study = request.remove("study_id").asText();
        var approval = request.deepCopy().put("reason", "test gateway binding")
                .put("expires_at", Instant.now().plusSeconds(3600).toString());
        assertThat(write("reviewer", "approver", "/api/v1/grants", approval, "approve").status()).isEqualTo(200);
        assertThat(write("owner", "researcher", "/api/v1/studies/" + study + "/start", request, "start").status())
                .isEqualTo(202);
        return jobs.claim("worker", 1).orElseThrow().jobId();
    }

    @Test
    void managedPermitsBindModelRoleRoundAndWarmupAndExpireAtQueryStart() throws Exception {
        UUID job = claimSource();
        var build = mapper.createObjectNode().put("phase", "PREPARING").put("model_phase", "ingestion");
        assertThat(callback(job, "POST", "heartbeat", build).status()).isEqualTo(422);
        assertThat(callback(job, "POST", "heartbeat", build.put("repetition", 3)).status()).isEqualTo(422);
        var prep = callback(job, "POST", "heartbeat", build.put("repetition", 1)).header("X-Gateway-Token");
        var expiry = tokens.authenticate("Bearer " + prep).expiresAt();
        assertThat(expiry).isAfter(Instant.now().plusSeconds(900));
        assertThat(callback(job, "POST", "heartbeat", mapper.createObjectNode().put("phase", "PREPARING")).status())
                .isEqualTo(200);
        assertThat(tokens.authenticate("Bearer " + prep).expiresAt()).isEqualTo(expiry);
        var provider = Map.of("X-Provider", "mock");
        var vectors = """
                {"model":"test-embed","input":"embedding request"}
                """;
        // The provider itself only exposes these models on their dedicated routes.
        assertThat(post(prep, GatewayTestSupport.CHAT, vectors, provider).status()).isEqualTo(404);
        assertThat(post(prep, EMBEDDINGS, REQUEST, provider).status()).isEqualTo(404);
        assertThat(post(prep, RERANK, REQUEST, provider).status()).isEqualTo(403);
        assertThat(post(prep, EMBEDDINGS, vectors, Map.of("X-Provider", "another")).status()).isEqualTo(403);
        assertThat(rows()).isEmpty();
        assertThat(requests).isEmpty();
        respondWith(i -> i == 1 ? embeddingSuccess() : success());
        assertThat(post(prep, EMBEDDINGS, vectors, provider).status()).isEqualTo(200);
        var warm = mapper.createObjectNode().put("phase", "RUNNING").put("model_phase", "warmup").put("repetition", 1);
        assertThat(callback(job, "POST", "heartbeat", warm).status()).isEqualTo(422);
        assertThat(callback(job, "POST", "heartbeat", warm.put("warmup_index", 2)).status()).isEqualTo(422);
        var token = callback(job, "POST", "heartbeat", warm.put("warmup_index", 1)).header("X-Gateway-Token");
        assertThat(post(prep, EMBEDDINGS, vectors, provider).status()).isEqualTo(403);
        assertThat(callback(job, "POST", "heartbeat", mapper.createObjectNode().put("phase", "RUNNING")).status())
                .isEqualTo(200);
        assertThat(post(token, GatewayTestSupport.CHAT, REQUEST, provider).status()).isEqualTo(200);
        var identity = mapper.createObjectNode().put("case_id", "metered-1-Q1").put("repetition", 1)
                .put("seed", 17).put("binding_digest", EVIDENCE);
        var query = callback(job, "POST", "attempts", identity).header("X-Gateway-Token");
        assertThat(post(token, GatewayTestSupport.CHAT, REQUEST, provider).status()).isEqualTo(403);
        assertThat(callback(job, "POST", "heartbeat", warm).status()).isEqualTo(409);
        assertThat(post(query, GatewayTestSupport.CHAT, REQUEST, provider).status()).isEqualTo(200);
        var usage = rows();
        assertThat(usage).extracting("phase").containsExactly("ingestion", "warmup", "query");
        assertThat(usage).allSatisfy(row -> assertThat(row).containsEntry("job_id", job)
                .containsEntry("repetition", 1).containsEntry("provider", "mock"));
        assertThat(usage.get(0)).containsEntry("route", EMBEDDINGS).containsEntry("warmup_index", null);
        assertThat(usage.get(1)).containsEntry("route", GatewayTestSupport.CHAT).containsEntry("warmup_index", 1);
        assertThat(usage.get(2)).containsEntry("case_id", "metered-1-Q1").containsEntry("warmup_index", null);
    }

    private Exchange recovered(Lease lease, String path, ObjectNode body) throws Exception {
        String purpose = path.substring(path.lastIndexOf('/') + 1);
        String token = serviceTokens.issue(purpose, lease.jobId(), lease.planDigest(), lease.leaseEpoch());
        return exchange(purpose.equals("receipt") ? "PUT" : "POST", "/internal/v1/jobs/" + lease.jobId() + "/" + path,
                body.put("run_id", runId(lease.jobId())).put("lease_epoch", lease.leaseEpoch()),
                Map.of("Authorization", "Bearer " + token));
    }

    @Test
    void replacementCanPrepareBeforeReconcilingThePreviousMixAttemptWithoutResendingIt() throws Exception {
        UUID job = claimSource();
        var running = mapper.createObjectNode().put("phase", "RUNNING");
        assertThat(callback(job, "POST", "heartbeat", running).status()).isEqualTo(200);
        var first = mapper.createObjectNode().put("case_id", "metered-1-Q1").put("repetition", 1)
                .put("seed", 17).put("binding_digest", EVIDENCE);
        var issued = callback(job, "POST", "attempts", first);
        String attempt = issued.body().required("attempt_id").asText();
        var prepare = mapper.createObjectNode().put("phase", "PREPARING").put("model_phase", "ingestion")
                .put("repetition", 1);
        assertThat(callback(job, "POST", "heartbeat", prepare).status()).isEqualTo(409);
        expire(job);
        jobs.sweep();
        var replacement = jobs.claim("replacement", 1).orElseThrow();
        assertThat(replacement.jobId()).isEqualTo(job);
        assertThat(replacement.leaseEpoch()).isEqualTo(2);
        assertThat(replacement.payload().required("recovery").required(0).required("status").asText())
                .isEqualTo("IN_FLIGHT");
        assertThat(recovered(replacement, "heartbeat", prepare).status()).isEqualTo(200);
        assertThat(recovered(replacement, "heartbeat", running).status()).isEqualTo(200);
        assertThat(post(issued.header("X-Gateway-Token"), GatewayTestSupport.CHAT, REQUEST).status()).isEqualTo(409);
        var next = first.deepCopy().put("case_id", "metered-1-Q2");
        assertThat(recovered(replacement, "attempts", next).body().required("code").asText())
                .isEqualTo("RECONCILIATION_REQUIRED");
        var receipt = mapper.createObjectNode().put("status", "VERIFIED").put("binding_digest", EVIDENCE)
                .put("receipt_digest", EVIDENCE).put("receipt_ref", "managed/" + runId(job) + "/receipts/" + attempt + ".json");
        assertThat(recovered(replacement, "attempts/" + attempt + "/receipt", receipt).status()).isEqualTo(200);
        assertThat(recovered(replacement, "attempts", first).body().required("permitted").asBoolean()).isFalse();
        assertThat(recovered(replacement, "attempts", next).body().required("permitted").asBoolean()).isTrue();
        assertThat(requests).isEmpty();
    }

    @Test
    void comparisonWorkerAndModelRevisionsMustMatchBeforeAnyExecution() throws Exception {
        assertThat(preview(proposal("pair", EMBEDDING, "comparison_spec_digest")).status()).isEqualTo(409);
        assertThat(preview(proposal("version", EMBEDDING, "worker_identity_digest")).status()).isEqualTo(409);
        assertThat(preview(proposal("lock", EMBEDDING, "model_lock_digest")).status()).isEqualTo(409);
        assertThat(preview(proposal("route", "mock/test-embed@r2", null)).status()).isEqualTo(409);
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
        for (var key : List.of("seed", "resamples", "confidence_level", "missing_policy", "correction_scope")) {
            wrong = request.deepCopy();
            wrong.withObject("/analysis/inference").put(key, false);
            assertThat(preview(wrong).status()).isEqualTo(422);
        }
        wrong = request.deepCopy();
        wrong.withObject("/analysis/inference/domains/valid").put("minimum_documents", 1);
        assertThat(preview(wrong).status()).isEqualTo(422);
        wrong = request.deepCopy();
        var domains = wrong.withObject("/analysis/inference/domains");
        domains.set("other", domains.remove("valid"));
        assertThat(preview(wrong).status()).isEqualTo(422);
        wrong = request.deepCopy();
        wrong.withObject("/analysis/inference").put("data_kind", "PUBLIC_HOLDOUT");
        assertThat(preview(wrong).status()).isEqualTo(409);
        wrong = request.deepCopy();
        wrong.withObject("/analysis").remove("inference");
        wrong.withObject("/analysis/thresholds").put("minimum_gain", 0).put("evidence_coverage", 1);
        assertThat(preview(wrong).status()).isEqualTo(422);
        var result = preview(request);
        assertThat(result.body().at("/analysis/inference"))
                .isEqualTo(mapper.readTree(mapper.writeValueAsBytes(request.at("/analysis/inference"))));
        assertThat(result.status()).as(result.body().toString()).isEqualTo(201);
        assertThat(result.body().required("classification").asText()).isEqualTo("CONFIRMATORY");
        assertThat(count("SELECT count(*) FROM eval_jobs")).isZero();
        assertThat(count("SELECT count(*) FROM study_reports")).isZero();
    }
}
