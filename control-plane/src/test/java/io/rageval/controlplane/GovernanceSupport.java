package io.rageval.controlplane;

import static java.util.UUID.randomUUID;
import static org.assertj.core.api.Assertions.assertThat;
import static org.mockito.ArgumentMatchers.anyInt;
import static org.mockito.ArgumentMatchers.anyList;
import static org.mockito.ArgumentMatchers.anyString;
import static org.mockito.Mockito.doAnswer;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import io.rageval.controlplane.api.RequestDigest;
import io.rageval.controlplane.jobs.PythonClient;
import java.io.IOException;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.UUID;
import java.util.concurrent.ConcurrentHashMap;
import org.junit.jupiter.api.BeforeEach;
import org.springframework.test.context.TestPropertySource;
import org.springframework.test.context.bean.override.mockito.MockitoSpyBean;

/** Substitute only synthetic catalog entries. All writes go through the managed HTTP API. */
@TestPropertySource(properties = "jobs.governance-enabled=true")
abstract class GovernanceSupport extends ManagedTestSupport {
    @MockitoSpyBean PythonClient stubPython;
    final Map<String, ObjectNode> plans = new ConcurrentHashMap<>();
    final Map<String, ObjectNode> suites = new ConcurrentHashMap<>();

    @BeforeEach
    void setupGovernance() throws IOException {
        jdbc.execute("TRUNCATE eval_studies, holdout_pools, document_families, benchmark_suites, audit_logs CASCADE");
        doAnswer(call -> {
            var suite = suites.get(call.getArgument(0, String.class));
            return suite == null ? call.callRealMethod() : suite.deepCopy();
        }).when(stubPython).resolveSuite(anyString(), anyInt(), anyString());
        doAnswer(call -> {
            var plan = plans.get(call.getArgument(0, String.class));
            return plan == null ? call.callRealMethod() : plan.deepCopy();
        }).when(stubPython).resolve(anyString());
        doAnswer(call -> {
            List<String> ids = call.getArgument(0);
            if (!ids.stream().allMatch(plans::containsKey)) {
                return call.callRealMethod();
            }
            return ids.stream().map(id -> plans.get(id).deepCopy()).toList();
        }).when(stubPython).resolveBatch(anyList(), anyList());
    }

    Map<String, String> headers(String principal, String role) {
        var headers = new HashMap<String, String>();
        headers.put("X-Proxy-Secret", PROXY);
        headers.put("X-Principal-Id", principal);
        headers.put("X-Role", role);
        return headers;
    }

    Exchange write(String principal, String role, String path, JsonNode body, String key) throws Exception {
        var headers = headers(principal, role);
        headers.put("Idempotency-Key", key);
        if (path.endsWith("/revoke")) {
            headers.put("If-Match", "\"grant-v1\"");
        }
        return exchange("POST", path, body, headers);
    }

    private static String pin(String value) {
        return RequestDigest.sha256(value, new byte[0]);
    }

    private static String raw(String value) {
        return pin(value).substring("sha256:".length());
    }

    ObjectNode suiteBody(String key, int documents) {
        String manifest = raw("manifest-" + key);
        var suite = mapper.createObjectNode().put("suite_key", key).put("revision", 1)
                .put("domain", key).put("split", "sealed_test").put("pool_key", key)
                .put("source_dataset", key.equals("finance") || key.equals("tatqa") ? "tatqa" : "qasper")
                .put("synthetic_source", true)
                .put("policy_digest", EVIDENCE).put("manifest_digest", manifest);
        suites.put(key, suite);
        var members = suite.putArray("members");
        var body = mapper.createObjectNode().put("suite_key", key).put("revision", 1).put("manifest_digest", manifest);
        var references = body.putArray("plans");
        for (int i = 1; i <= documents; i++) {
            String document = key + "-" + i;
            String release = "release-" + document;
            String source = raw("source-" + document);
            members.addObject().put("family_key", "family-" + document).put("release_id", release)
                    .put("release_digest", raw(release)).put("source_digest", source)
                    .put("mapping_digest", raw("mapping-" + document)).put("grouping_digest", raw("group-" + document));
            for (String arm : List.of("A", "B", "C")) {
                String experiment = document + "-" + arm;
                String system = arm.equals("C") ? "hybrid" : "lightrag";
                var plan = mapper.createObjectNode().put("experiment_id", experiment).put("split","sealed_test")
                        .put("plan_ref", "resolved-run-plans/" + experiment + ".json").put("plan_digest", pin(experiment))
                        .put("release_id", release).put("release_digest", raw(release)).put("source_sha256", source)
                        .put("system_digest", pin(system)).put("config_digest", pin("config-" + arm))
                        .put("comparison_digest", pin("controls-" + system))
                        .put("context_policy", arm.equals("B") ? "protected_text_kg" : "native")
                        .put("query_mode", arm.equals("C") ? "hybrid" : "mix")
                        .put("retrieval_candidate_k", 20).put("final_context_k", 5).put("max_context_tokens", 12000)
                        .put("seed", 17).put("repetitions", 2).put("formal_latency", true).put("warmup_queries", 1);
                plan.putObject("suite_binding").put("suite_key", key).put("revision", 1)
                        .put("arm_code", arm).put("plan_count", documents * 3)
                        .put("manifest_digest", manifest).put("batch_digest", pin("batch-" + key));
                plan.putObject("research").put("synthetic", true).put("formal", false).put("identity_pinned", false);
                plan.putObject("primary_scope").put("answerable_cases", 5).put("scope_digest", pin(document));
                var cases = plan.putArray("case_ids");
                for (int question = 1; question <= 5; question++) {
                    cases.add(document + "-Q" + question);
                }
                plans.put(experiment, plan);
                references.addObject().put("experiment_id", experiment).put("arm_code", arm);
            }
        }
        return body;
    }

    UUID createSuite(String key, int documents) throws Exception {
        var response = write("custodian-1", "custodian", "/api/v1/suites", suiteBody(key, documents),
                randomUUID().toString());
        assertThat(response.status()).as(response.body().toString()).isBetween(200, 201);
        return UUID.fromString(response.body().required("suite_id").asText());
    }

    ObjectNode studyBody(List<UUID> suiteIds) throws Exception {
        var body = mapper.createObjectNode().put("protocol_version", "native-context/1");
        var selected = body.putArray("suite_ids");
        suiteIds.forEach(id -> selected.add(id.toString()));
        body.putArray("arm_codes").add("A").add("B").add("C");
        var analysis = body.putObject("analysis").put("primary_metric", "answer_pass_rate")
                .put("paired_comparison", "A:B").put("scoring_rubric", "v1")
                .put("uncertainty", "document_bootstrap").put("correction", "holm");
        var inference = analysis.putObject("inference").put("version", "document-bootstrap/2")
                .put("data_kind", "SYNTHETIC").put("primary_test", "hoeffding_guarded_bootstrap_greater")
                .put("correction_scope", "registered_domains").put("missing_policy", "complete_pairs")
                .put("confidence_level", 0.95).put("resamples", 2000).put("seed", 17);
        var domains = inference.putObject("domains");
        for (var suite : suiteIds) {
            var catalog = exchange("GET", "/api/v1/suites/" + suite, null, headers("owner", "researcher"));
            var domain = catalog.body().required("domain").asText();
            domains.putObject(domain).put("minimum_documents", 20).put("minimum_gain", 0.03)
                    .put("minimum_evidence_observation_rate", 0.8);
        }
        analysis.putArray("exclusions");
        body.putObject("execution_policy").put("concurrency", 1).put("failure_policy", "fail")
                .put("share_index", true).putArray("allowed_models");
        return body;
    }

    ObjectNode previewStudy(String owner, List<UUID> suiteIds) throws Exception {
        var study = write(owner, "researcher", "/api/v1/studies", studyBody(suiteIds), randomUUID().toString());
        assertThat(study.status()).as(study.body().toString()).isBetween(200, 201);
        String id = study.body().required("study_id").asText();
        return mapper.createObjectNode().put("study_id", id)
                .put("preview_digest", study.body().required("preview_digest").asText());
    }

    ObjectNode registerStudy(String owner, List<UUID> suiteIds) throws Exception {
        var body = previewStudy(owner, suiteIds);
        String id = body.required("study_id").asText();
        var registration = write(owner, "researcher", "/api/v1/registrations", body, randomUUID().toString());
        assertThat(registration.status()).as(registration.body().toString()).isBetween(200, 201);
        assertThat(registration.body().required("study_id").asText()).isEqualTo(id);
        return (ObjectNode) registration.body();
    }
}
