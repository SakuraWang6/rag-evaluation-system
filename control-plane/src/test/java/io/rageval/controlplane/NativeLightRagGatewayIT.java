package io.rageval.controlplane;

import static org.assertj.core.api.Assertions.assertThat;
import static org.awaitility.Awaitility.await;

import com.fasterxml.jackson.databind.node.ObjectNode;
import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Duration;
import java.util.HashSet;
import java.util.List;
import java.util.UUID;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;
import org.springframework.boot.test.context.TestConfiguration;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Import;

/** Synthetic documents, an isolated native Python runtime and a simulated generator. */
@Import(NativeLightRagGatewayIT.EmbeddingConfiguration.class)
class NativeLightRagGatewayIT extends MeteredStudySupport {
    @TempDir static Path inputs;
    private static final NativeEmbedding EMBED = NativeEmbedding.configured();

    @Override
    Duration requestTimeout() {
        // Admission starts real workers. Let the synchronous verification finish
        // before the next scenario resets the shared catalog.
        return Duration.ofSeconds(30);
    }

    @TestConfiguration(proxyBeanMethods = false)
    static class EmbeddingConfiguration {
        @Bean
        NativeEmbedding embeddingRoute() {
            return EMBED;
        }
    }

    @AfterEach
    void verifyEmbeddingInstallation() throws Exception {
        EMBED.verifyInstallation(mapper);
    }

    @Override
    void setupEngine() throws Exception {
        EMBED.verifyInstallation(mapper);
        expectedTemperature = 0;
        if (!Files.exists(inputs.resolve("suite.json"))) {
            ENGINE.cli(home, "init", "--managed");
            ENGINE.planningInputs(inputs, "native");
            var configuration = inputs.resolve("native-context.json");
            if (EMBED.local() || Boolean.getBoolean("rageval.it.embedding1024")) {
                var config = (ObjectNode) mapper.readTree(configuration.toFile());
                config.withObject("/models/embedding").put("model", EMBED.name()).put("provider", EMBED.provider())
                        .put("revision", EMBED.revision()).put("dimensions", 1024);
                mapper.writeValue(configuration.toFile(), config);
            }
            var deployment = mapper.readTree(ENGINE.cli(home, "managed-deploy", configuration.toString()));
            var suite = mapper.readTree(ENGINE.cli(home, "import-public", "--managed", inputs.resolve("source.json").toString(),
                    "--metadata", inputs.resolve("metadata.json").toString(), "--split", "sealed_test")).at("/suites/0");
            String plans = ENGINE.cli(home, "create-suite-plans", suite.required("suite_key").asText(), "1",
                    "--digest", suite.required("manifest_digest").asText(),
                    "--deployment", deployment.required("deployment_digest").asText(), "--seed", "17", "--repetitions", "2");
            Files.writeString(inputs.resolve("suite.json"), plans);
            assertThat(requests).isEmpty();
        }
        ENGINE.start(home, port, true);
    }

    private UUID byArm(String code) {
        return jdbc.queryForObject("""
                SELECT job_id FROM eval_jobs JOIN study_arms USING(arm_id) WHERE arm_code=?
                """, UUID.class, code);
    }

    private ObjectNode startStudy(String arms) throws Exception {
        var published = (ObjectNode) mapper.readTree(inputs.resolve("suite.json").toFile());
        var reduced = published.deepCopy();
        var refs = reduced.putArray("plans");
        for (var ref : published.required("plans")) {
            if (List.of("A", "B").contains(ref.required("arm_code").asText())) {
                refs.add(ref);
            }
        }
        if (refs.size() < published.required("plans").size()) {
            assertThat(postAs("curator", "custodian", "suites", reduced, 409).path("code").textValue())
                    .isEqualTo("INCOMPLETE_PLAN_BATCH");
            assertThat(count("SELECT count(*) FROM suite_plan_batches")).isZero();
        }
        var catalog = postAs("curator", "custodian", "suites", published, 201);
        var study = studyBody(List.of(UUID.fromString(catalog.required("suite_id").asText())));
        var codes = study.putArray("arm_codes");
        arms.chars().forEach(code -> codes.add(Character.toString(code)));
        study.withObject("/execution_policy").putArray("allowed_models").add("mock/test-chat@r1")
                .add(EMBED.identity());
        return approveAndStart(study);
    }

    @Test
    void ambiguousAnswerIsNeverDispatchedAgain() throws Exception {
        failAnswer = true;
        respondToRequest(this::upstream);
        startStudy("AB");
        UUID job = byArm("A");
        dispatch(job);
        expect(job, "NEEDS_REVIEW");
        assertThat(count("""
                SELECT count(*) FROM eval_case_checkpoints JOIN eval_runs USING(run_pk)
                WHERE job_id=? AND status='UNKNOWN'
                """, job)).isOne();
        assertThat(count("""
                SELECT count(*) FROM llm_usage_ledger WHERE job_id=? AND phase='query'
                AND route=? AND outcome='INDETERMINATE'
                """, job, CHAT)).isOne();
        assertThat(change(job, "resume", mapper.createObjectNode()).status()).isEqualTo(409);
        assertThat(answers.get()).isOne();
    }

    @ParameterizedTest
    @ValueSource(strings = {"ABC", "ABCD"})
    void nativeMixUsesOnlyMeteredRoutesAndReusesTheAuthorizedSnapshot(String arms) throws Exception {
        respondToRequest(this::upstream);
        var registered = startStudy(arms);
        await().atMost(Duration.ofSeconds(90)).pollInterval(Duration.ofMillis(80)).until(() -> {
            dispatcher.tick();
            assertThat(jdbc.queryForList("""
                    SELECT status, reason_code FROM eval_jobs WHERE status IN ('FAILED','NEEDS_REVIEW','CANCELLED')
                    """)).as("unexpected terminal state in the synthetic batch").isEmpty();
            return count("SELECT count(*) FROM eval_jobs WHERE status <> 'COMPLETED'") == 0;
        });
        int builds = 0;
        for (String arm : List.of("A", "B")) {
            UUID job = byArm(arm);
            expect(job, "COMPLETED");
            ENGINE.verify(home, runId(job));
            if (arm.equals("A")) {
                builds = extractions.get();
                assertThat(builds).isPositive();
            } else {
                assertThat(extractions.get()).isEqualTo(builds);
                assertThat(count("SELECT count(*) FROM llm_usage_ledger WHERE job_id=? AND phase='ingestion'", job))
                        .isZero();
            }
            for (int round = 1; round <= 2; ++round) {
                if (arm.equals("A")) {
                    assertThat(count("""
                            SELECT count(DISTINCT route) FROM llm_usage_ledger
                            WHERE job_id=? AND phase='ingestion' AND repetition=? AND outcome='SUCCESS'
                            """, job, round)).isEqualTo(2);
                }
                for (String phase : List.of("warmup", "query")) {
                    assertThat(count("""
                            SELECT count(DISTINCT route) FROM llm_usage_ledger WHERE job_id=? AND phase=?
                            AND repetition=? AND outcome='SUCCESS'
                            AND (warmup_index=1 OR (phase='query' AND checkpoint_id IS NOT NULL
                            AND attempt_id IS NOT NULL AND warmup_index IS NULL))
                            """, job, phase, round)).isEqualTo(2);
                }
            }
        }
        assertThat(keywords.get()).isEqualTo(8);
        assertThat(answers.get()).isEqualTo(arms.length() * 2);
        assertThat(closedAnswers.get()).isEqualTo(arms.contains("D") ? 2 : 0);
        assertThat(contextualAnswers.get()).isEqualTo(2);
        for (String arm : arms.substring(2).split("")) {
            UUID job = byArm(arm);
            expect(job, "COMPLETED");
            ENGINE.verify(home, runId(job));
            for (int round = 1; round <= 2; round++) {
                assertThat(count("""
                        SELECT count(*) FROM llm_usage_ledger WHERE job_id=? AND phase='query' AND repetition=?
                        AND route=? AND outcome='SUCCESS' AND checkpoint_id IS NOT NULL AND attempt_id IS NOT NULL
                        """, job, round, CHAT)).isOne();
                assertThat(count("""
                        SELECT count(DISTINCT phase) FROM llm_usage_ledger WHERE job_id=? AND repetition=?
                        AND route=? AND outcome='SUCCESS' AND (phase<>'warmup' OR warmup_index=1)
                        """, job, round, EMBEDDINGS)).isEqualTo(arm.equals("C") ? 3 : 0);
            }
        }
        var traces = jdbc.queryForList("SELECT DISTINCT trace_id FROM eval_jobs", String.class);
        assertThat(traces).hasSize(1);
        var usage = rows();
        var successes = usage.stream().filter(r -> "SUCCESS".equals(r.get("outcome"))).toList();
        var seen = new HashSet<UUID>();
        if (EMBED.local()) {
            // Ollama receives requests directly from Java. Only the synthetic
            // generation service exposes per-request headers to this test.
            assertThat(requests).extracting(r -> r.getPath()).containsOnly(CHAT);
            var vectors = successes.stream().filter(r -> EMBEDDINGS.equals(r.get("route"))).toList();
            assertThat(vectors).isNotEmpty();
            for (var row : vectors) {
                assertThat(seen.add((UUID) row.get("call_id"))).isTrue();
                assertThat(row).containsEntry("provider", EMBED.provider())
                        .containsEntry("model", EMBED.name()).containsEntry("model_revision", EMBED.revision())
                        .containsEntry("registration_id", UUID.fromString(registered.required("registration_id").asText()))
                        .containsEntry("cache_hit", false);
                assertThat((Long) row.get("input_tokens")).isPositive();
            }
            System.out.printf("Local BGE-M3 %s: %d batches, %d input tokens%n", arms, vectors.size(),
                    vectors.stream().mapToLong(row -> (Long) row.get("input_tokens")).sum());
        }
        assertThat(successes).hasSize(requests.size() + seen.size());
        for (var request : requests) {
            UUID id = UUID.fromString(request.getHeader("X-Call-Id"));
            assertThat(seen.add(id)).isTrue();
            assertThat(request.getHeader("Authorization")).isEqualTo("Bearer " + KEY);
            assertThat(request.getHeader("X-Trace-Id")).isEqualTo(traces.getFirst());
            assertThat(request.getPath()).isIn(CHAT, EMBEDDINGS);
            var row = successes.stream().filter(r -> id.equals(r.get("call_id"))).findFirst().orElseThrow();
            assertThat(row).containsEntry("outcome", "SUCCESS")
                    .containsEntry("route", request.getPath()).containsEntry("provider", "mock")
                    .containsEntry("model", CHAT.equals(request.getPath()) ? "test-chat" : EMBED.name())
                    .containsEntry("model_revision", "r1").containsEntry("cache_hit", false)
                    .containsEntry("registration_id", UUID.fromString(registered.required("registration_id").asText()));
        }
        // Concurrent embeddings can hit the local limiter before dispatch.
        // Those attempts must have the same call ID and no upstream request.
        for (var row : usage) {
            assertThat(seen).contains((UUID) row.get("call_id"));
            assertThat(row.get("outcome")).isIn("SUCCESS", "LOCAL_CONCURRENCY");
            assertThat(row.get("trace_id")).isEqualTo(traces.getFirst());
        }
        assertThat(usage.toString()).doesNotContain("Reedbank", "high_level_keywords", KEY, "Bearer ");
        var frozen = postAs("curator", "custodian", "reports", registered, 201);
        assertThat(frozen.required("classification").asText()).isEqualTo("CONFIRMATORY");
        verifySyntheticResults(frozen);
        System.out.printf("Managed %s: %d upstream calls, %d ledger rows, %d extraction, %d keywords, %d answers%n",
                arms, successes.size(), usage.size(), builds, keywords.get(), answers.get());
    }
}
