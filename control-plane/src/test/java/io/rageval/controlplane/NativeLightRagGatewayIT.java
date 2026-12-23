package io.rageval.controlplane;

import static org.assertj.core.api.Assertions.assertThat;
import static org.awaitility.Awaitility.await;

import com.fasterxml.jackson.databind.node.ObjectNode;
import java.nio.file.Files;
import java.time.Duration;
import java.util.HashSet;
import java.util.List;
import java.util.UUID;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;

/** Run explicitly with the isolated native Python runtime. Only the upstream models are simulated. */
class NativeLightRagGatewayIT extends MeteredStudySupport {
    private ObjectNode startStudy(String arms) throws Exception {
        ENGINE.stop();
        Files.writeString(home.resolve("prepare-native"), "");
        ENGINE.start(home, port);
        var catalog = postAs("curator", "custodian", "suites",
                (ObjectNode) mapper.readTree(home.resolve("native-suite.json").toFile()), 201);
        var study = studyBody(List.of(UUID.fromString(catalog.required("suite_id").asText())));
        var codes = study.putArray("arm_codes");
        arms.chars().forEach(code -> codes.add(Character.toString(code)));
        study.withObject("/execution_policy").putArray("allowed_models").add("mock/test-chat@r1")
                .add("mock/test-embed@r1");
        return approveAndStart(study);
    }

    @Test
    void ambiguousAnswerIsNeverDispatchedAgain() throws Exception {
        failAnswer = true;
        respondToRequest(this::upstream);
        startStudy("AB");
        UUID job = jdbc.queryForObject("SELECT job_id FROM eval_jobs WHERE experiment_id='native-A'", UUID.class);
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
            return count("SELECT count(*) FROM eval_jobs WHERE status NOT IN ('COMPLETED','FAILED','NEEDS_REVIEW','CANCELLED')") == 0;
        });
        int builds = 0;
        for (String arm : List.of("native-A", "native-B")) {
            UUID job = jdbc.queryForObject("SELECT job_id FROM eval_jobs WHERE experiment_id=?", UUID.class, arm);
            expect(job, "COMPLETED");
            ENGINE.verify(home, runId(job));
            if (arm.equals("native-A")) {
                builds = extractions.get();
                assertThat(builds).isPositive();
            } else {
                assertThat(extractions.get()).isEqualTo(builds);
                assertThat(count("SELECT count(*) FROM llm_usage_ledger WHERE job_id=? AND phase='ingestion'", job))
                        .isZero();
            }
            for (int round = 1; round <= 2; ++round) {
                if (arm.equals("native-A")) {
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
            UUID job = jdbc.queryForObject("SELECT job_id FROM eval_jobs WHERE experiment_id=?", UUID.class, "native-" + arm);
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
        var usage = rows();
        var successes = usage.stream().filter(r -> "SUCCESS".equals(r.get("outcome"))).toList();
        assertThat(successes).hasSize(requests.size());
        var seen = new HashSet<UUID>();
        for (var request : requests) {
            UUID id = UUID.fromString(request.getHeader("X-Call-Id"));
            assertThat(seen.add(id)).isTrue();
            assertThat(request.getHeader("Authorization")).isEqualTo("Bearer " + KEY);
            assertThat(request.getPath()).isIn(CHAT, EMBEDDINGS);
            var row = successes.stream().filter(r -> id.equals(r.get("call_id"))).findFirst().orElseThrow();
            assertThat(row).containsEntry("outcome", "SUCCESS")
                    .containsEntry("route", request.getPath()).containsEntry("provider", "mock")
                    .containsEntry("model", CHAT.equals(request.getPath()) ? "test-chat" : "test-embed")
                    .containsEntry("model_revision", "r1").containsEntry("cache_hit", false)
                    .containsEntry("registration_id", UUID.fromString(registered.required("registration_id").asText()));
        }
        // Concurrent embeddings can hit the local limiter before dispatch.
        // Those attempts must have the same call ID and no upstream request.
        for (var row : usage) {
            assertThat(seen).contains((UUID) row.get("call_id"));
            assertThat(row.get("outcome")).isIn("SUCCESS", "LOCAL_CONCURRENCY");
        }
        assertThat(usage.toString()).doesNotContain("Reedbank", "high_level_keywords", KEY, "Bearer ");
        var frozen = postAs("curator", "custodian", "reports", registered, 201);
        assertThat(frozen.required("classification").asText()).isEqualTo("CONFIRMATORY");
        System.out.printf("Managed %s: %d upstream calls, %d ledger rows, %d extraction, %d keywords, %d answers%n",
                arms, requests.size(), usage.size(), builds, keywords.get(), answers.get());
    }
}
