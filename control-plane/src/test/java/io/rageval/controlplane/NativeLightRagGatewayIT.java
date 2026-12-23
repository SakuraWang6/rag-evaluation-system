package io.rageval.controlplane;

import static org.assertj.core.api.Assertions.assertThat;

import com.fasterxml.jackson.databind.node.ObjectNode;
import java.io.IOException;
import java.nio.file.Files;
import java.time.Instant;
import java.util.HashSet;
import java.util.List;
import java.util.UUID;
import java.util.concurrent.atomic.AtomicInteger;
import okhttp3.mockwebserver.MockResponse;
import okhttp3.mockwebserver.RecordedRequest;
import org.junit.jupiter.api.Test;

/** Run explicitly with the isolated native Python runtime. Only the upstream models are simulated. */
class NativeLightRagGatewayIT extends GovernanceSupport {
    private static final String API = "/api/v1/";
    private final AtomicInteger extractions = new AtomicInteger();
    private final AtomicInteger keywords = new AtomicInteger();
    private final AtomicInteger answers = new AtomicInteger();
    private boolean failAnswer;

    private MockResponse upstream(int index, RecordedRequest request) {
        try {
            var body = mapper.readTree(request.getBody().clone().readUtf8());
            String model = body.required("model").asText();
            var result = mapper.createObjectNode().put("model", model).put("model_revision", "r1");
            result.putObject("usage").put("prompt_tokens", 21).put("total_tokens", 26)
                    .put("completion_tokens", 5);
            if (EMBEDDINGS.equals(request.getPath())) {
                result.put("model", "r1");
                var data = result.putArray("data");
                for (int i = 0; i < body.required("input").size(); ++i) {
                    var values = data.addObject().put("object", "embedding").put("index", i).putArray("embedding");
                    for (int j = 0; j < 1536; ++j) {
                        values.add(0.125);
                    }
                }
                result.put("object", "list");
            } else {
                String messages = body.required("messages").toString();
                String content;
                if (messages.contains("high_level_keywords")) {
                    keywords.incrementAndGet();
                    content = """
                            {"high_level_keywords":["water filtration"],"low_level_keywords":["Reedbank Basin"]}
                            """;
                } else if (messages.contains("<|COMPLETE|>")) {
                    extractions.incrementAndGet();
                    content = """
                            entity<|#|>Reedbank Basin<|#|>location<|#|>A wetland.
                            entity<|#|>North River<|#|>location<|#|>A river.
                            relation<|#|>North River<|#|>Reedbank Basin<|#|>water filtration<|#|>The river flows into the basin.
                            <|COMPLETE|>
                            """;
                } else {
                    answers.incrementAndGet();
                    if (failAnswer) {
                        return new MockResponse().setResponseCode(502);
                    }
                    if (body.path("seed").asInt() != 17 || body.path("temperature").asDouble() != 0.25) {
                        return new MockResponse().setResponseCode(400);
                    }
                    content = "Water filtration in Reedbank Basin.";
                }
                result.put("id", "mock-" + index).put("object", "chat.completion").put("created", 1);
                result.putArray("choices").addObject().put("index", 0).put("finish_reason", "stop")
                        .putObject("message").put("role", "assistant").put("content", content);
            }
            return new MockResponse().setBody(result.toString());
        } catch (IOException | RuntimeException failure) {
            return new MockResponse().setResponseCode(400);
        }
    }

    private ObjectNode postAs(String actor, String role, String path, ObjectNode body, int expected) throws Exception {
        var response = write(actor, role, API + path, body, UUID.randomUUID().toString());
        assertThat(response.status()).as("%s %s", path, response.body()).isEqualTo(expected);
        return (ObjectNode) response.body();
    }

    private ObjectNode startNativePair() throws Exception {
        ENGINE.stop();
        Files.writeString(home.resolve("prepare-native"), "");
        ENGINE.start(home, port);
        var catalog = postAs("curator", "custodian", "suites",
                (ObjectNode) mapper.readTree(home.resolve("native-suite.json").toFile()), 201);
        var study = studyBody(List.of(UUID.fromString(catalog.required("suite_id").asText())));
        study.putArray("arm_codes").add("A").add("B");
        study.withObject("/execution_policy").putArray("allowed_models").add("mock/test-chat@r1")
                .add("mock/test-embed@r1");
        var proposed = postAs("owner", "researcher", "studies", study, 201);
        assertThat(proposed.required("classification").asText()).isEqualTo("CONFIRMATORY");
        var preview = mapper.createObjectNode().put("study_id", proposed.required("study_id").asText())
                .put("preview_digest", proposed.required("preview_digest").asText());
        var registered = postAs("owner", "researcher", "registrations", preview, 201);
        String id = registered.remove("study_id").asText();
        postAs("reviewer", "approver", "grants", registered.deepCopy().put("reason", "native synthetic pair")
                .put("expires_at", Instant.now().plusSeconds(900).toString()), 200);
        postAs("owner", "researcher", "studies/" + id + "/start", registered, 202);
        assertThat(requests).isEmpty();
        return registered;
    }

    @Test
    void ambiguousAnswerIsNeverDispatchedAgain() throws Exception {
        failAnswer = true;
        respondToRequest(this::upstream);
        startNativePair();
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

    @Test
    void nativeMixUsesOnlyMeteredRoutesAndReusesTheAuthorizedSnapshot() throws Exception {
        respondToRequest(this::upstream);
        var registered = startNativePair();
        int builds = 0;
        for (String arm : List.of("native-A", "native-B")) {
            UUID job = jdbc.queryForObject("SELECT job_id FROM eval_jobs WHERE experiment_id=?", UUID.class, arm);
            dispatch(job);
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
        assertThat(answers.get()).isEqualTo(4);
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
        System.out.printf("Native A/B: %d upstream calls, %d ledger rows, %d extraction, %d keywords, %d answers%n",
                requests.size(), usage.size(), builds, keywords.get(), answers.get());
    }
}
