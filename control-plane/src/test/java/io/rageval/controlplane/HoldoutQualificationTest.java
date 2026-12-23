package io.rageval.controlplane;

import static org.assertj.core.api.Assertions.assertThat;

import com.fasterxml.jackson.databind.node.ObjectNode;
import java.time.Instant;
import java.util.List;
import java.util.UUID;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;

/** Synthetic catalog, test-only routes and an isolated database. Never starts a job. */
class HoldoutQualificationTest extends MeteredStudySupport {
    private static final String GENERATOR = "another/shared@r1";
    private static final String EMBEDDER = "another/test-embed@r1";

    private UUID publish(String name, String dataset, int documents) throws Exception {
        return publish(name, dataset, documents, 0);
    }

    private UUID publish(String name, String dataset, int documents, int refusalOnly) throws Exception {
        var template = suiteBody(name, documents);
        suites.get(name).put("synthetic_source", false);
        suites.get(name).put("source_dataset", dataset);
        for (int i = 1; i <= documents; i++) {
            String prefix = name + "-" + i + "-";
            for (String code : List.of("A", "B", "C")) {
                plans.get(prefix + code).withObject("/primary_scope").put("answerable_cases", i <= refusalOnly ? 0 : 4);
                var research = plans.get(prefix + code).withObject("/research");
                research.put("synthetic", false).put("formal", true).put("identity_pinned", true)
                        .put("adapter_id", code.equals("C") ? "hybrid-rag" : "lightrag")
                        .put("comparison_spec_digest", EVIDENCE).put("analysis_contract_digest", EVIDENCE)
                        .put("worker_identity_digest", EVIDENCE).put("model_lock_digest", EVIDENCE)
                        .put("latency_protocol_digest", EVIDENCE).put("generation_model", GENERATOR)
                        .put("embedding_dimension", 1536);
                research.putArray("required_models").add(GENERATOR).add(EMBEDDER);
                research.putArray("experiment_ids").add(prefix + "A").add(prefix + "B");
            }
        }
        var catalog = postAs("curator", "custodian", "suites", template, 201);
        return UUID.fromString(catalog.required("suite_id").asText());
    }

    private ObjectNode study(UUID a, UUID b) throws Exception {
        var request = studyBody(List.of(a, b));
        request.withObject("/execution_policy").putArray("allowed_models").add(GENERATOR).add(EMBEDDER);
        var inference = request.withObject("/analysis/inference").put("data_kind", "PUBLIC_HOLDOUT")
                .put("version", "document-bootstrap/2").put("primary_test", "hoeffding_guarded_bootstrap_greater");
        inference.required("domains").forEach(rule -> ((ObjectNode) rule).put("minimum_documents", 3));
        return request;
    }

    private ObjectNode request(ObjectNode study) throws Exception {
        ObjectNode preview = postAs("owner", "researcher", "studies", study, 201);
        var pins = mapper.createObjectNode().put("study_id", preview.required("study_id").asText())
                .put("preview_digest", preview.required("preview_digest").asText());
        var registered = postAs("owner", "researcher", "registrations", pins, 201);
        registered.remove("study_id");
        return registered.put("reason", "check simulated eligibility").put("expires_at", Instant.now().plusSeconds(900).toString());
    }

    private void unused() {
        assertThat(count("SELECT count(*) FROM registration_decisions")).isZero();
        assertThat(count("SELECT count(*) FROM job_grants")).isZero();
        assertThat(count("SELECT count(*) FROM sealed_test_grants")).isZero();
        assertThat(count("SELECT count(*) FROM grant_arms")).isZero();
        assertThat(count("SELECT count(*) FROM eval_jobs")).isZero();
        assertThat(requests).isEmpty();
    }

    @ParameterizedTest
    @ValueSource(ints = {1, 8, 9})
    void minimumCountsOnlyMembersWithAnApplicablePrimaryQuestion(int n) throws Exception {
        var body = study(publish("papers", "qasper", n, 1), publish("finance", "tatqa", 8));
        body.at("/analysis/inference/domains").forEach(rule -> ((ObjectNode) rule).put("minimum_documents", 8));
        if (n < 9) {
            var denial = postAs("owner", "researcher", "studies", body, 409);
            assertThat(denial.path("code").textValue()).isEqualTo("INSUFFICIENT_DOCUMENTS_PAPERS");
            assertThat(count("SELECT count(*) FROM eval_studies")).isZero();
        } else {
            var preview = postAs("owner", "researcher", "studies", body, 201);
            var memberCounts = preview.at("/comparison/suites").findParents("primary_family_count").stream()
                    .filter(row -> "papers".equals(row.path("domain").asText())).findFirst().orElseThrow();
            assertThat(memberCounts.required("family_count").asInt()).isEqualTo(9);
            assertThat(memberCounts.required("primary_family_count").asInt()).isEqualTo(8);
            assertThat(memberCounts.required("refusal_only_family_count").asInt()).isOne();
            assertThat(preview.toString()).doesNotContain("scope_digest", "answerable_cases");
        }
        unused();
    }

    @ParameterizedTest
    @ValueSource(ints = {2, 3, 4})
    void verifiedFamiliesMustReachTheRegisteredMinimumBeforeAllocation(int n) throws Exception {
        var body = study(publish("papers", "qasper", 3), publish("finance", "tatqa", n));
        if (n < 3) {
            var denial = postAs("owner", "researcher", "studies", body, 409);
            assertThat(denial.path("code").textValue()).isEqualTo("INSUFFICIENT_DOCUMENTS_FINANCE");
            assertThat(count("SELECT count(*) FROM eval_studies")).isZero();
            unused();
            return;
        }
        var grant = request(body);
        unused();
        var frozen = suites.get("finance");
        suites.put("finance", frozen.deepCopy().put("source_dataset", "qasper"));
        assertThat(postAs("reviewer", "approver", "grants", grant, 409).path("code").textValue())
                .isEqualTo("SUITE_DRIFT");
        unused();
        suites.put("finance", frozen);
        assertThat(postAs("reviewer", "approver", "grants", grant, 200).path("grant_ids")).hasSize(2);
        assertThat(count("SELECT count(*) FROM sealed_test_grants")).isEqualTo(2);
        assertThat(count("SELECT count(*) FROM eval_jobs")).isZero();
        assertThat(requests).isEmpty();
    }

    @Test
    void aliasesAndMissingOrConflictingProofNeverSubstituteForTwoSources() throws Exception {
        UUID paper = publish("qasper", "qasper", 3);
        for (UUID invalid : List.of(publish("science", "qasper", 3), publish("tatqa", "qasper", 3))) {
            var denial = postAs("owner", "researcher", "studies", study(paper, invalid), 409);
            assertThat(denial.path("code").textValue()).isIn("DEPENDENT_DOMAINS", "UNVERIFIED_DOMAIN");
        }
        unused();
    }

    @Test
    void provenanceIsRequiredBeforeWritingAnyCatalogRows() throws Exception {
        var body = suiteBody("papers", 1);
        var source = suites.get("papers");
        for (String field : List.of("source_dataset", "synthetic_source")) {
            var value = source.remove(field);
            postAs("curator", "custodian", "suites", body, field.equals("source_dataset") ? 422 : 409);
            source.set(field, value);
        }
        assertThat(count("SELECT count(*) FROM suite_plan_batches")).isZero();
        assertThat(count("SELECT count(*) FROM holdout_pools")).isZero();
    }

    @Test
    void retiredInferenceIsRejectedForEveryNewStudy() throws Exception {
        var body = study(publish("qasper", "qasper", 3), publish("tatqa", "tatqa", 3));
        var inference = body.withObject("/analysis/inference").put("version", "document-bootstrap/1");
        postAs("owner", "researcher", "studies", body, 422);
        inference.put("primary_test", "centered_bootstrap_greater");
        assertThat(postAs("owner", "researcher", "studies", body, 422).path("code").textValue())
                .isEqualTo("INVALID_INFERENCE_PLAN");
        inference.put("data_kind", "SYNTHETIC");
        postAs("owner", "researcher", "studies", body, 422);
        inference.put("version", "document-bootstrap/2").put("primary_test", "hoeffding_guarded_bootstrap_greater");
        assertThat(postAs("owner", "researcher", "studies", body, 409).path("code").textValue())
                .isEqualTo("MATERIAL_KIND_MISMATCH");
        unused();
    }
}
