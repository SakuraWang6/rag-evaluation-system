package io.rageval.controlplane;

import static org.assertj.core.api.Assertions.assertThat;
import static org.awaitility.Awaitility.await;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Duration;
import java.util.List;
import java.util.UUID;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;
import org.springframework.test.annotation.DirtiesContext;
import org.springframework.test.context.TestPropertySource;

/** Only the public CLI and HTTP create state. SQL assertions observe side effects. */
@DirtiesContext
@TestPropertySource(properties = "jobs.dispatch-enabled=true")
class ControlledWorkflowTest extends MeteredStudySupport {
    @TempDir Path inputs;

    // This class owns a fresh Testcontainers database. The automatic dispatcher is
    // already polling, so assert the empty schema instead of racing it with TRUNCATE.
    @BeforeEach
    @Override
    protected void resetGateway() {
        assertThat(count("SELECT count(*) FROM llm_usage_ledger")).isZero();
    }

    @BeforeEach
    @Override
    void setupGovernance() {
        assertThat(count("SELECT count(*) FROM eval_studies")).isZero();
    }

    @BeforeEach
    @Override
    void setupJobs() throws Exception {
        assertThat(count("SELECT count(*) FROM eval_jobs")).isZero();
        try (var files = Files.list(home)) {
            assertThat(files.toList()).isEmpty();
        }
        assertThat(cli("init", "--managed").path("managed").asBoolean()).isTrue();
        ENGINE.planningInputs(inputs, "versions");
        ENGINE.start(home, port, true);
        expectedTemperature = 0;
        respondToRequest(this::upstream);
    }

    private ObjectNode cli(String... args) throws Exception {
        return (ObjectNode) mapper.readTree(ENGINE.cli(home, args));
    }

    private ObjectNode freeze(JsonNode suite, String name, String seed, String... options) throws Exception {
        String deployment = cli("managed-deploy", inputs.resolve(name + ".json").toString())
                .required("deployment_digest").asText();
        var args = new java.util.ArrayList<>(List.of("create-suite-plans", suite.required("suite_key").asText(),
                "1", "--digest", suite.required("manifest_digest").asText(), "--deployment", deployment, "--seed", seed));
        args.addAll(List.of(options));
        return cli(args.toArray(String[]::new));
    }

    @Test
    void sealedPreviewAndOwnedDevelopmentJobFromEmptyHome() throws Exception {
        var suites = cli("import-public", "--managed", inputs.resolve("source.json").toString(),
                "--metadata", inputs.resolve("metadata.json").toString(), "--holdout-families", "1").required("suites");
        var sealed = freeze(suites.get(1), "hybrid-version", "17");
        var invalid = sealed.deepCopy();
        invalid.withObject("/plans/0").put("arm_code", "candidate");
        postAs("curator", "custodian", "suites", invalid, 409);
        postAs("owner", "researcher", "suites", sealed, 403);
        var catalog = postAs("curator", "custodian", "suites", sealed, 201);
        var study = studyBody(List.of(UUID.fromString(catalog.required("suite_id").asText())));
        study.put("protocol_version", "hybrid-version/1").putArray("arm_codes").add("baseline").add("candidate");
        study.withObject("/analysis").put("paired_comparison", "baseline:candidate");
        study.withObject("/execution_policy").put("share_index", false).putArray("allowed_models")
                .add("mock/test-chat@r1").add("mock/test-embed@r1");
        var proposed = postAs("owner", "researcher", "studies", study, 201);
        var preview = exchange("GET", API + "studies/" + proposed.required("study_id").asText() + "/preview",
                null, headers("owner", "researcher"));
        assertThat(preview.body()).isEqualTo(proposed);
        assertThat(proposed.required("run_count").asInt()).isEqualTo(2);
        var comparison = proposed.required("comparison");
        assertThat(comparison.at("/arms/0/system_version").asText()).startsWith("0.1.0+src.");
        assertThat(comparison.at("/arms/1/system_version").asText()).isNotBlank()
                .isNotEqualTo(comparison.at("/arms/0/system_version").asText());
        for (var arm : comparison.required("arms")) {
            assertThat(arm.required("adapter_id").asText()).isEqualTo("hybrid-rag");
            assertThat(arm.required("adapter_version").textValue()).isNotBlank();
            assertThat(arm.required("generation_model").textValue()).isEqualTo("mock/test-chat@r1");
            assertThat(arm.required("embedding_model").textValue()).isEqualTo("mock/test-embed@r1");
            assertThat(arm.required("scorer_digest").textValue()).startsWith("sha256:");
            assertThat(arm.required("answer_scorer_version").textValue()).isEqualTo("1.6");
            assertThat(arm.required("retrieval_candidate_k").intValue()).isEqualTo(20);
            assertThat(arm.required("final_context_k").intValue()).isEqualTo(5);
            assertThat(arm.required("max_context_tokens").intValue()).isEqualTo(12000);
            assertThat(arm.has("ranked_cutoff")).isFalse();
            assertThat(arm.required("seed").intValue()).isEqualTo(17);
            assertThat(arm.required("temperature").isNumber()).isTrue();
            assertThat(arm.required("deployment_digest").textValue()).startsWith("sha256:");
        }
        assertThat(proposed.toString() + catalog + sealed).doesNotContain(
                "Ice floes", "Garden walls", "What was studied", "release_id", "gold", "case_ids");

        var second = freeze(suites.get(1), "hybrid-version", "18");
        assertThat(second.at("/plans/0/experiment_id")).isNotEqualTo(sealed.at("/plans/0/experiment_id"));
        var mixed = sealed.deepCopy();
        mixed.withArray("plans").set(0, second.at("/plans/0"));
        postAs("curator", "custodian", "suites", mixed, 409);
        var nextBatch = postAs("curator", "custodian", "suites", second, 201);
        assertThat(nextBatch.required("suite_id")).isEqualTo(catalog.required("suite_id"));
        assertThat(nextBatch.required("batch_id")).isNotEqualTo(catalog.required("batch_id"));
        postAs("owner", "researcher", "studies", study, 409);
        for (var batch : List.of(catalog, nextBatch)) {
            study.putObject("plan_batches").set(catalog.required("suite_id").asText(), batch.required("batch_id"));
            var previewed = postAs("owner", "researcher", "studies", study, 201);
            var pins = mapper.createObjectNode().put("study_id", previewed.required("study_id").textValue())
                    .put("preview_digest", previewed.required("preview_digest").textValue());
            var identities = jdbc.queryForList("SELECT expected FROM suite_plans WHERE batch_id=?",
                    String.class, UUID.fromString(batch.required("batch_id").asText()));
            for (var identity : identities) {
                var frozen = mapper.readTree(identity);
                var resolved = stubPython.resolve(frozen.required("experiment_id").asText());
                frozen.fields().forEachRemaining(entry -> assertThat(resolved.get(entry.getKey()))
                        .as("catalog round trip of %s", entry.getKey()).isEqualTo(entry.getValue()));
                assertThat(resolved.size()).isEqualTo(frozen.size());
            }
            var registered = postAs("owner", "researcher", "registrations", pins, 201);
            var review = exchange("GET", API + "registrations/" + registered.required("registration_id").asText(),
                    null, headers("reviewer", "approver"));
            assertThat(review.status()).as(review.body().toString()).isEqualTo(200);
            assertThat(review.body().required("comparison")).isEqualTo(previewed.required("comparison"));
            assertThat(review.body().at("/comparison/arms/0/seed").intValue()).isEqualTo(batch == catalog ? 17 : 18);
            assertThat(review.body().at("/comparison/bootstrap_seed").intValue()).isEqualTo(17);
            assertThat(review.body().at("/comparison/suites/0/batch_id")).isEqualTo(batch.required("batch_id"));
            assertThat(review.body().toString()).doesNotContain(inputs.toString(), home.toString(), "plan_ref",
                    "experiment_id", "release_id", "member_id", "private-prompt", "source.json");
        }
        assertThat(count("SELECT count(*) FROM experiment_registrations")).isEqualTo(2);
        assertThat(count("SELECT count(DISTINCT manifest #>> '{plans,0,expected,seed}') FROM eval_studies")).isEqualTo(2);
        var development = freeze(suites.get(0), "development", "17", "--owner", "owner");
        var item = (ObjectNode) development.at("/plans/0");
        String endpoint = "development-admissions";
        postAs("other", "researcher", endpoint, item, 403);
        postAs("owner", "researcher", endpoint, item.deepCopy().put("plan_digest", EVIDENCE), 409);
        postAs("owner", "researcher", endpoint,
                item.deepCopy().set("experiment_id", sealed.at("/plans/0/experiment_id")), 403);
        assertThat(count("SELECT count(*) FROM audit_logs WHERE action='development.admit' AND decision='DENY'"))
                .isEqualTo(3);
        postAs("owner", "researcher", endpoint, item.deepCopy().put("cache_policy", "AUTO"), 422);
        postAs("owner", "researcher", endpoint, item.deepCopy().put("cache_policy", true), 422);
        postAs("owner", "researcher", endpoint, item.deepCopy().put("auth_scope", "other"), 422);
        String key = UUID.randomUUID().toString();
        var admission = write("owner", "researcher", API + endpoint, item, key);
        assertThat(admission.status()).as(admission.body().toString()).isEqualTo(201);
        assertThat(write("owner", "researcher", API + endpoint, item, key).body()).isEqualTo(admission.body());
        assertThat(count("SELECT count(*) FROM job_admissions")).isOne();
        ObjectNode submit = (ObjectNode) admission.body();
        postAs("other", "researcher", "jobs", submit, 403);
        postAs("reviewer", "approver", "jobs", submit, 403);
        var path = home.resolve("resolved-run-plans").resolve(item.path("experiment_id").asText() + ".json");
        byte[] plan = Files.readAllBytes(path);
        Files.writeString(path, "{}");
        postAs("owner", "researcher", "jobs", submit, 409);
        Files.write(path, plan);
        assertThat(requests).isEmpty();
        assertThat(count("SELECT count(*) FROM eval_jobs")).isZero();

        var submission = headers("owner", "researcher");
        submission.put("Idempotency-Key", UUID.randomUUID().toString());
        submission.put("X-Trace-Id", "tr_1234abcd");
        var reply = exchange("POST", JOBS, submit, submission);
        assertThat(reply.status()).isEqualTo(202);
        var accepted = reply.body();
        String job = accepted.required("job_id").asText();
        assertThat(postAs("owner", "researcher", "jobs", submit, 202).path("job_id").asText()).isEqualTo(job);
        await().atMost(Duration.ofSeconds(30)).untilAsserted(() -> {
            var response = exchange("GET", JOBS + "/" + job, null, headers("owner", "researcher"));
            assertThat(response.body().path("status").asText()).as(response.body().toString()).isEqualTo("COMPLETED");
        });
        ENGINE.verify(home, runId(UUID.fromString(job)));
        assertThat(count("SELECT count(*) FROM eval_jobs")).isOne();
        assertThat(count("SELECT count(*) FROM llm_usage_ledger WHERE outcome='SUCCESS'")).isEqualTo(3);
        assertThat(requests).hasSize(3).allSatisfy(request ->
                assertThat(request.getHeader("X-Trace-Id")).isEqualTo("tr_1234abcd"));
        assertThat(count("SELECT count(*) FROM eval_jobs WHERE trace_id='tr_1234abcd'")).isOne();
        assertThat(count("SELECT count(*) FROM llm_usage_ledger WHERE trace_id='tr_1234abcd'")).isEqualTo(3);
        assertThat(count("SELECT count(*) FROM job_audit WHERE actor_id='engine' AND request_id='tr_1234abcd'"))
                .isPositive();
        assertThat(count("SELECT count(*) FROM job_audit WHERE actor_id='engine' AND request_id<>'tr_1234abcd'"))
                .isZero();
        var cached = item.deepCopy().put("cache_policy", "OPT_IN_ENABLED");
        for (int i = 0; i < 2; i++) {
            var next = postAs("owner", "researcher", endpoint, cached, 201);
            var nextJob = postAs("owner", "researcher", "jobs", next, 202).required("job_id").asText();
            assertThat(nextJob).isNotEqualTo(job);
            await().atMost(Duration.ofSeconds(30)).untilAsserted(() ->
                    assertThat(exchange("GET", JOBS + "/" + nextJob, null, headers("owner", "researcher"))
                            .body().path("status").asText()).isEqualTo("COMPLETED"));
            ENGINE.verify(home, runId(UUID.fromString(nextJob)));
            assertThat(requests).hasSize(6); // The default-off job did not populate the cache.
            assertThat(count("SELECT count(*) FROM llm_usage_ledger WHERE outcome='CACHE_HIT'")).isEqualTo(i * 3);
        }
        for (String table : List.of("job_grants", "sealed_test_grants", "grant_arms")) {
            assertThat(count("SELECT count(*) FROM " + table)).isZero();
        }
    }
}
