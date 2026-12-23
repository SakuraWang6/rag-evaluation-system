package io.rageval.controlplane;

import static java.util.UUID.randomUUID;
import static org.assertj.core.api.Assertions.assertThat;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import io.rageval.controlplane.api.RequestDigest;
import java.math.BigDecimal;
import java.time.Instant;
import java.util.List;
import java.util.UUID;
import org.junit.jupiter.api.Test;

/** Compare actual frozen inputs through the researcher and independent reviewer HTTP surfaces. */
class StudyComparisonTest extends MeteredStudySupport {
    private static final String GENERATOR = "mock/test-chat@r1";
    private static final String EMBEDDER = "mock/test-embed-1024@r1";

    private static String pin(String name) {
        return RequestDigest.sha256(name, new byte[0]);
    }

    @Test
    void rejectAnUndeliverableBatchBeforeAnyStudyOrQuotaIsCreated() throws Exception {
        var invalid = suiteBody("bad", 1);
        for (String code : List.of("A", "B", "C")) {
            plans.get("bad-1-" + code).withArray("case_ids").add("q".repeat(129));
        }
        var invalidId = postAs("owner", "researcher", "studies", publish(invalid), 422);
        assertThat(invalidId.path("code").asText()).isEqualTo("INVALID_REPORT_IDENTIFIER");
        var tooLarge = suiteBody("papers", 1);
        var bounded = suiteBody("finance", 1);
        for (String code : List.of("A", "B", "C")) {
            plans.get("papers-1-" + code).put("repetitions", 8001);
            plans.get("finance-1-" + code).put("repetitions", 8000);
        }
        var rejected = postAs("owner", "researcher", "studies", publish(tooLarge), 422);
        assertThat(rejected.path("code").asText()).isEqualTo("REPORT_CAPACITY_EXCEEDED");
        assertThat(count("SELECT count(*) FROM eval_studies")).isZero();
        var atLimit = propose(publish(bounded));
        assertThat(atLimit.required("queries").intValue()).isEqualTo(120000);
        assertThat(count("SELECT count(*) FROM sealed_test_grants")).isZero();
        assertThat(count("SELECT count(*) FROM grant_arms")).isZero();
        assertThat(count("SELECT count(*) FROM eval_jobs")).isZero();
    }

    @Test
    void scopeMustBePresentAndIdenticalOnEverySelectedArm() throws Exception {
        var catalog = suiteBody("papers", 1);
        plans.get("papers-1-A").remove("primary_scope");
        var missing = postAs("owner", "researcher", "studies", publish(catalog), 409);
        assertThat(missing.path("code").asText()).isEqualTo("INVALID_PRIMARY_SCOPE");
        var mismatch = suiteBody("finance", 1);
        plans.get("finance-1-C").withObject("/primary_scope").put("scope_digest", pin("another-scope"));
        var drift = postAs("owner", "researcher", "studies", publish(mismatch), 409);
        assertThat(drift.path("code").asText()).isEqualTo("UNPAIRED_PLAN");
        assertThat(count("SELECT count(*) FROM eval_studies")).isZero();
    }

    private ObjectNode publish(ObjectNode catalog) throws Exception {
        var receipt = postAs("curator", "custodian", "suites", catalog, 201);
        String id = receipt.required("suite_id").textValue();
        var study = studyBody(List.of(UUID.fromString(id)));
        study.putObject("plan_batches").set(id, receipt.required("batch_id"));
        return study;
    }

    private ObjectNode propose(ObjectNode request) throws Exception {
        return postAs("owner", "researcher", "studies", request, 201);
    }

    private ObjectNode pins(JsonNode preview) {
        return mapper.createObjectNode().put("study_id", preview.required("study_id").textValue())
                .put("preview_digest", preview.required("preview_digest").textValue());
    }

    private JsonNode read(String actor, String role, String path, int status) throws Exception {
        var response = exchange("GET", API + path, null, headers(actor, role));
        assertThat(response.status()).as("%s %s", path, response.body()).isEqualTo(status);
        return response.body();
    }

    private JsonNode review(JsonNode preview) throws Exception {
        String study = preview.required("study_id").textValue();
        var owner = read("owner", "researcher", "studies/" + study + "/preview", 200);
        assertThat(owner).isEqualTo(preview);
        var registered = postAs("owner", "researcher", "registrations", pins(preview), 201);
        var path = "registrations/" + registered.required("registration_id").textValue();
        var detail = read("reviewer", "approver", path, 200);
        assertThat(detail.required("registration_digest")).isEqualTo(owner.required("preview_digest"));
        assertThat(detail.required("decision").textValue()).isEqualTo("PENDING");
        for (String key : List.of("study_id", "comparison", "arms", "execution_policy", "analysis", "protocol",
                "run_count", "queries", "prepare_upper_bound", "budgets", "domains")) {
            assertThat(detail.required(key)).as(key).isEqualTo(owner.required(key));
        }
        return detail;
    }

    private static JsonNode arm(JsonNode response, String code) {
        for (var row : response.at("/comparison/arms")) {
            if (code.equals(row.required("code").textValue())) {
                return row;
            }
        }
        throw new AssertionError("Missing arm " + code);
    }

    private void unused() {
        for (String table : List.of("registration_decisions", "sealed_test_grants", "grant_arms",
                "job_grants", "job_admissions", "eval_jobs", "llm_usage_ledger")) {
            assertThat(count("SELECT count(*) FROM " + table)).as(table).isZero();
        }
        assertThat(requests).isEmpty();
    }

    @Test
    void comparesEveryArmAndTheVerifiedSampleSizeEvenForAnUnderpoweredRehearsal() throws Exception {
        var catalog = suiteBody("science", 2);
        suites.get("science").put("source_dataset", "qasper").put("synthetic_source", true);
        for (var entry : catalog.required("plans")) {
            String code = entry.required("arm_code").textValue();
            var plan = plans.get(entry.required("experiment_id").textValue());
            plan.put("retrieval_candidate_k", 60).put("final_context_k", 12).put("max_context_tokens", 4096)
                    .put("temperature", new BigDecimal("0.25")).put("answer_scorer_version", "1.6")
                    .put("scorer_digest", pin("scorer"))
                    .put("seed", 401).put("repetitions", 3).put("warmup_queries", 2);
            String system = code.equals("C") ? "hybrid-rag" : "lightrag";
            plan.put("target_source_digest", pin("target-" + system));
            plan.putObject("suite_binding").put("suite_key", "science").put("revision", 1)
                    .put("manifest_digest", catalog.required("manifest_digest").textValue()).put("arm_code", code)
                    .put("deployment_digest", pin("deployment")).put("batch_digest", pin("study")).put("plan_count", 6);
            var research = plan.withObject("/research");
            research.put("system_id", system + "-stable").put("adapter_id", system)
                    .put("system_version", "2.1.0+src." + system).put("adapter_version", "4.0.0")
                    .put("worker_identity_digest", pin("worker-" + system)).put("model_lock_digest", pin("models"))
                    .put("generation_model", GENERATOR).put("embedding_dimension", 1024);
            research.putArray("required_models").add(GENERATOR).add(EMBEDDER);
        }
        var request = publish(catalog);
        request.withObject("/analysis/inference").put("seed", 888);
        request.withObject("/execution_policy").putArray("allowed_models").add(EMBEDDER).add(GENERATOR);
        var view = review(propose(request));
        assertThat(view.required("run_count").intValue()).isEqualTo(6);
        assertThat(view.required("queries").intValue()).isEqualTo(90);
        assertThat(view.required("prepare_upper_bound").intValue()).isEqualTo(18);
        assertThat(view.at("/budgets/0/batches_remaining").intValue()).isOne();
        var comparison = view.required("comparison");
        assertThat(comparison.required("version").textValue()).isEqualTo("execution-comparison/1");
        assertThat(comparison.required("protocol_version").textValue()).isEqualTo("native-context/1");
        assertThat(comparison.required("treatment").textValue()).isEqualTo("adapter.context_policy");
        assertThat(comparison.required("controls")).isEqualTo(view.at("/protocol/controls"));
        assertThat(comparison.required("bootstrap_seed").intValue()).isEqualTo(888);
        var scope = comparison.at("/suites/0");
        assertThat(scope.required("suite_id")).isEqualTo(view.at("/budgets/0/suite_id"));
        assertThat(scope.required("batch_id")).isEqualTo(request.required("plan_batches")
                .required(scope.required("suite_id").textValue()));
        assertThat(scope.required("domain").textValue()).isEqualTo("science");
        assertThat(scope.required("source_dataset").textValue()).isEqualTo("qasper");
        assertThat(scope.required("synthetic_source").booleanValue()).isTrue();
        assertThat(scope.required("revision").intValue()).isOne();
        assertThat(scope.required("family_count").intValue()).isEqualTo(2);
        assertThat(scope.required("primary_family_count").intValue()).isEqualTo(2);
        assertThat(scope.required("refusal_only_family_count").intValue()).isZero();
        assertThat(scope.required("minimum_documents").intValue()).isEqualTo(20);
        assertThat(comparison.required("arms")).hasSize(3);
        for (String code : List.of("A", "B", "C")) {
            var row = arm(view, code);
            var original = plans.get("science-1-" + code);
            for (String key : List.of("seed", "repetitions", "max_context_tokens", "retrieval_candidate_k", "final_context_k",
                    "temperature", "formal_latency", "warmup_queries", "query_mode", "system_digest",
                    "comparison_digest", "config_digest", "scorer_digest", "answer_scorer_version", "target_source_digest")) {
                assertThat(row.required(key)).as("%s %s", code, key).isEqualTo(original.required(key));
            }
            for (String key : List.of("system_id", "adapter_id", "system_version", "adapter_version", "generation_model",
                    "worker_identity_digest", "model_lock_digest", "embedding_dimension")) {
                assertThat(row.required(key)).as("%s %s", code, key).isEqualTo(original.required("research").required(key));
            }
            assertThat(row.required("embedding_model").textValue()).isEqualTo(EMBEDDER);
            assertThat(row.required("deployment_digest").textValue()).isEqualTo(pin("deployment"));
            assertThat(row.required("role")).isEqualTo(view.at("/protocol/roles/" + code + "/role"));
        }
        assertThat(arm(view, "A").required("context_policy").textValue()).isEqualTo("native");
        assertThat(arm(view, "B").required("context_policy").textValue()).isEqualTo("protected_text_kg");
        assertThat(arm(view, "C").required("query_mode").textValue()).isEqualTo("hybrid");
        assertThat(arm(view, "C").required("context_policy").isNull()).isTrue();
        unused();
    }

    private JsonNode versionReview(String baseline, String candidate) throws Exception {
        var catalog = suiteBody("papers", 1);
        suites.get("papers").put("source_dataset", "qasper").put("synthetic_source", true);
        var references = catalog.putArray("plans");
        String batch = (baseline + "-" + candidate).replace('.', '_');
        for (String code : List.of("baseline", "candidate")) {
            String build = code.equals("baseline") ? baseline : candidate;
            String id = batch + "-" + code;
            var plan = plans.get("papers-1-C").deepCopy().put("experiment_id", id)
                    .put("plan_ref", "resolved-run-plans/" + id + ".json").put("plan_digest", pin(id))
                    .put("system_digest", pin("system-" + build)).put("config_digest", pin("config-" + build));
            plan.remove("context_policy");
            plan.putObject("suite_binding").put("suite_key", "papers").put("revision", 1)
                    .put("manifest_digest", catalog.required("manifest_digest").textValue()).put("arm_code", code)
                    .put("deployment_digest", pin("deployment-" + batch)).put("batch_digest", pin(batch)).put("plan_count", 2);
            var research = plan.withObject("/research").put("synthetic", false).put("identity_pinned", true)
                    .put("formal", true).put("adapter_id", "hybrid-rag").put("system_id", "hybrid")
                    .put("system_version", build).put("version_digest", pin(build))
                    .put("worker_identity_digest", pin("worker-" + build)).put("generation_model", GENERATOR)
                    .put("embedding_dimension", 1024).put("treatment", "system.system_config_digest")
                    .put("comparison_spec_digest", EVIDENCE).put("analysis_contract_digest", EVIDENCE)
                    .put("model_lock_digest", EVIDENCE).put("latency_protocol_digest", EVIDENCE);
            research.putArray("required_models").add(GENERATOR).add(EMBEDDER);
            research.putArray("experiment_ids").add(batch + "-baseline").add(batch + "-candidate");
            plans.put(id, plan);
            references.addObject().put("experiment_id", id).put("arm_code", code);
        }
        var request = publish(catalog).put("protocol_version", "hybrid-version/1");
        request.putArray("arm_codes").add("baseline").add("candidate");
        request.withObject("/analysis").put("paired_comparison", "baseline:candidate");
        request.withObject("/execution_policy").put("share_index", false)
                .putArray("allowed_models").add(GENERATOR).add(EMBEDDER);
        return review(propose(request));
    }

    @Test
    void swappingBuildsIsVisibleWithoutChangingThePreviouslyRegisteredComparison() throws Exception {
        var initial = versionReview("1.0", "2.0");
        var swapped = versionReview("2.0", "1.0");
        assertThat(swapped.at("/comparison/treatment").textValue()).isEqualTo("system.system_config_digest");
        assertThat(swapped.at("/comparison/suites/0/suite_id")).isEqualTo(initial.at("/comparison/suites/0/suite_id"));
        assertThat(swapped.at("/comparison/suites/0/batch_id")).isNotEqualTo(initial.at("/comparison/suites/0/batch_id"));
        assertThat(arm(initial, "baseline").required("system_version").textValue()).isEqualTo("1.0");
        assertThat(arm(initial, "candidate").required("system_version").textValue()).isEqualTo("2.0");
        for (String field : List.of("system_version", "system_digest", "config_digest", "worker_identity_digest")) {
            assertThat(arm(swapped, "candidate").required(field)).isEqualTo(arm(initial, "baseline").required(field));
            assertThat(arm(swapped, "baseline").required(field)).isEqualTo(arm(initial, "candidate").required(field));
        }
        var original = read("reviewer", "approver", "registrations/" + initial.path("registration_id").asText(), 200);
        assertThat(original).isEqualTo(initial);
        unused();
    }

    @Test
    void absenceIsExplicitAndAnotherResearcherCannotSeeOrRegisterTheStudy() throws Exception {
        var preview = propose(studyBody(List.of(createSuite("papers", 1))));
        var path = "studies/" + preview.path("study_id").asText() + "/preview";
        assertThat(read("other", "researcher", path, 404).has("comparison")).isFalse();
        postAs("other", "researcher", "registrations", pins(preview), 404);
        var detail = review(preview);
        var forbidden = read("other", "researcher", "registrations/" + detail.path("registration_id").asText(), 403);
        assertThat(forbidden.toString()).doesNotContain("comparison", "budgets", "registration_digest");
        for (String key : List.of("system_version", "adapter_version", "system_id", "adapter_id", "generation_model",
                "embedding_model", "embedding_dimension", "temperature", "scorer_digest", "deployment_digest")) {
            assertThat(arm(detail, "A").required(key).isNull()).as(key).isTrue();
        }
        var scope = detail.at("/comparison/suites/0");
        assertThat(scope.required("source_dataset").asText()).isEqualTo("qasper");
        assertThat(scope.required("synthetic_source").booleanValue()).isTrue();
        assertThat(count("SELECT count(*) FROM experiment_registrations")).isOne();
        unused();
    }

    @Test
    void metricCutoffsCannotReplaceWorkerQueryLimitsOrDisagreeAcrossThePair() throws Exception {
        var catalog = suiteBody("papers", 1);
        plans.get("papers-1-C").put("ranked_cutoff", 1).remove("final_context_k");
        var missing = postAs("owner", "researcher", "studies", publish(catalog), 409);
        assertThat(missing.required("code").asText()).isEqualTo("UNSUPPORTED_REGISTRATION");
        var mismatch = suiteBody("finance", 1);
        plans.get("finance-1-B").put("final_context_k", 4);
        var drift = postAs("owner", "researcher", "studies", publish(mismatch), 409);
        assertThat(drift.required("code").asText()).isEqualTo("UNPAIRED_PLAN");
        assertThat(count("SELECT count(*) FROM eval_studies")).isZero();
        unused();
    }

    @Test
    void everyMemberMustAgreeBeforePublishingOneVersionPerArm() throws Exception {
        var catalog = suiteBody("finance", 2);
        plans.get("finance-1-C").withObject("/research").put("system_version", "1.0");
        plans.get("finance-2-C").withObject("/research").put("system_version", "2.0");
        var rejected = postAs("owner", "researcher", "studies", publish(catalog), 409);
        assertThat(rejected.path("code").asText()).isEqualTo("ARM_BINDING_DRIFT");
        assertThat(count("SELECT count(*) FROM eval_studies")).isZero();
        assertThat(count("SELECT count(*) FROM study_arms")).isZero();
        unused();
    }

    @Test
    void driftOutsideTheConfigurationDigestBlocksBothDecisionsWithoutSpendingAnySlot() throws Exception {
        var catalog = suiteBody("finance", 1);
        var target = plans.get("finance-1-B").withObject("/research").put("system_version", "v1");
        var preview = propose(publish(catalog));
        target.put("system_version", "v2");
        var denied = postAs("owner", "researcher", "registrations", pins(preview), 409);
        assertThat(denied.path("code").textValue()).isEqualTo("PLAN_DRIFT");
        assertThat(count("SELECT count(*) FROM experiment_registrations")).isZero();
        target.put("system_version", "v1");
        var detail = review(preview);
        var approval = mapper.createObjectNode().put("reason", "synthetic configuration check")
                .put("registration_id", detail.required("registration_id").textValue())
                .put("registration_digest", detail.required("registration_digest").textValue())
                .put("expires_at", Instant.now().plusSeconds(600).toString());
        plans.get("finance-1-C").put("max_context_tokens", 8192);
        denied = postAs("reviewer", "approver", "grants", approval, 409);
        assertThat(denied.path("code").textValue()).isEqualTo("PLAN_DRIFT");
        assertThat(read("reviewer", "approver", "registrations/" + approval.path("registration_id").asText(), 200))
                .isEqualTo(detail);
        unused();
    }

    @Test
    void unexpectedJsonPathsAndCredentialShapedLabelsAreNeverVisibleToEitherRole() throws Exception {
        var catalog = suiteBody("papers", 1);
        var plan = plans.get("papers-1-A");
        String accessId = "AKIA" + "X".repeat(16);
        String chat = "mock/tenant/sk-private-fixture@r1";
        String embedding = "mock/ghp_privatefixture@r1";
        var research = plan.withObject("/research").put("system_id", accessId)
                .put("system_version", "xoxb-synthetic-fixture").put("adapter_id", "api_key_fixture")
                .put("adapter_version", "/Users/private/adapter").put("generation_model", chat);
        research.putArray("required_models").add(chat).add(embedding);
        plan.put("answer_scorer_version", "C:\\private\\scorer").put("target_source_digest", "/private/run.json");
        plan.putObject("private").put("document", "original-content").put("question", "which-employee")
                .put("gold", "hidden-answer").put("authorization", "Bearer private-value");
        var request = publish(catalog);
        request.withObject("/execution_policy").putArray("allowed_models").add(chat).add(embedding).add(GENERATOR)
                .add("mock/eyJhbGc.eyJu.xyz@r1").add("mock/authorization@r1");
        var preview = propose(request);
        var detail = review(preview);
        for (var view : List.of(preview, detail)) {
            assertThat(view.toString()).doesNotContain(accessId, "xoxb-", "api_key_fixture", "/Users/", "sk-private",
                    "eyJhbGc", "ghp_private", "private", "original-content", "which-employee", "hidden-answer", "authorization",
                    "plan_ref", "case_ids", "release_id", "member_id", "family_key", "experiment_id", "source_sha256",
                    "family-papers-1", "release-papers-1", "papers-1-Q", "resolved-run-plans", "papers-1-A",
                    plan.required("source_sha256").asText(), plan.required("release_digest").asText());
            for (String key : List.of("system_id", "system_version", "adapter_id", "adapter_version", "generation_model",
                    "embedding_model", "answer_scorer_version", "target_source_digest")) {
                assertThat(arm(view, "A").required(key).isNull()).as(key).isTrue();
            }
            assertThat(view.at("/execution_policy/allowed_models").toString()).contains(GENERATOR);
        }
        unused();
    }

    @Test
    void legacyAnalysisCannotRelayUnrestrictedTextThroughTheSharedComparison() throws Exception {
        var base = studyBody(List.of(createSuite("papers", 1)));
        var legacy = base.withObject("/analysis");
        legacy.remove("inference");
        legacy.putObject("thresholds").put("minimum_gain", 0).put("evidence_coverage", 1);
        for (String field : List.of("exclusions", "scoring_rubric")) {
            var request = base.deepCopy();
            var analysis = request.withObject("/analysis");
            String sensitive = "Bearer private-legacy-key /Users/private/report.json";
            if (field.equals("exclusions")) {
                analysis.withArray(field).add(sensitive);
            } else {
                analysis.put(field, sensitive);
            }
            var response = write("owner", "researcher", API + "studies", request, randomUUID().toString());
            assertThat(response.status()).as(field).isEqualTo(422);
            assertThat(response.body().toString()).doesNotContain("private-legacy-key", "/Users/");
        }
        unused();
    }
}
