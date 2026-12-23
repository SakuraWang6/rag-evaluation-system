package io.rageval.controlplane;

import static org.assertj.core.api.Assertions.assertThat;

import com.fasterxml.jackson.databind.node.ObjectNode;
import java.io.IOException;
import java.time.Instant;
import java.util.UUID;
import java.util.concurrent.atomic.AtomicInteger;
import okhttp3.mockwebserver.MockResponse;
import okhttp3.mockwebserver.RecordedRequest;

abstract class MeteredStudySupport extends GovernanceSupport {
    static final String API = "/api/v1/";
    final AtomicInteger extractions = new AtomicInteger();
    final AtomicInteger keywords = new AtomicInteger();
    final AtomicInteger answers = new AtomicInteger();
    final AtomicInteger closedAnswers = new AtomicInteger();
    final AtomicInteger contextualAnswers = new AtomicInteger();
    boolean failAnswer;
    double expectedTemperature = 0.25;

    MockResponse upstream(int index, RecordedRequest request) {
        try {
            var body = mapper.readTree(request.getBody().clone().readUtf8());
            String model = body.required("model").asText();
            var result = mapper.createObjectNode().put("model", model).put("model_revision", "r1");
            result.putObject("usage").put("prompt_tokens", 21).put("total_tokens", 26)
                    .put("completion_tokens", 5);
            if (EMBEDDINGS.equals(request.getPath())) {
                result.put("model", "r1");
                int dimensions = model.equals("test-embed-1024") ? 1024 : 1536;
                var data = result.putArray("data");
                for (int i = 0; i < body.required("input").size(); ++i) {
                    var values = data.addObject().put("object", "embedding").put("index", i).putArray("embedding");
                    for (int j = 0; j < dimensions; ++j) {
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
                    if (messages.contains("using your own knowledge")) {
                        if (messages.contains("North River") || messages.contains("Context:")
                                || messages.contains("wetland") || body.get("messages").size() != 1) {
                            return new MockResponse().setResponseCode(400);
                        }
                        closedAnswers.incrementAndGet();
                    } else if (messages.contains("using only the context") && messages.contains("North River")) {
                        contextualAnswers.incrementAndGet();
                    }
                    if (failAnswer) {
                        return new MockResponse().setResponseCode(502);
                    }
                    if (body.path("seed").asInt() != 17 || body.path("temperature").asDouble(-1) != expectedTemperature) {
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

    ObjectNode postAs(String actor, String role, String path, ObjectNode body, int expected) throws Exception {
        var response = write(actor, role, API + path, body, UUID.randomUUID().toString());
        assertThat(response.status()).as("%s %s", path, response.body()).isEqualTo(expected);
        return (ObjectNode) response.body();
    }

    void verifySyntheticResults(ObjectNode frozen) throws Exception {
        var request = mapper.createObjectNode().put("subject_id", "owner")
                .put("registration_id", frozen.required("registration_id").asText())
                .put("report_digest", frozen.required("report_digest").asText())
                .put("expires_at", Instant.now().plusSeconds(900).toString())
                .put("reason", "inspect synthetic metered results");
        var issued = postAs("reviewer", "approver", "disclosures", request, 201);
        var path = API + "studies/" + frozen.required("study_id").asText() + "/report?disclosure_id="
                + issued.required("disclosure_id").asText() + "&report_digest=" + frozen.required("report_digest").asText();
        var response = exchange("GET", path, null, headers("owner", "researcher"));
        assertThat(response.status()).as(response.body().toString()).isEqualTo(200);
        var report = response.body();
        assertThat(report.required("classification").asText()).isEqualTo("CONFIRMATORY");
        assertThat(report.required("metering_complete").asBoolean()).isTrue();
        assertThat(report.required("comparison_eligible").asBoolean()).isTrue();
        assertThat(report.at("/inference/data_kind").asText()).isEqualTo("SYNTHETIC");
        assertThat(report.at("/inference/effect").asText()).isEqualTo("NOT_ESTABLISHED");
        var domain = report.at("/domains/0");
        assertThat(domain.at("/inference/status").asText()).isEqualTo("DESCRIPTIVE");
        assertThat(domain.at("/inference/reasons").toString()).contains("INSUFFICIENT_DOCUMENTS", "SYNTHETIC");
        assertThat(domain.at("/inference/lower").isNull()).isTrue();
        assertThat(domain.at("/inference/adjusted_p_value").isNull()).isTrue();
        for (var arm : domain.required("arms")) {
            int measured = count("""
                    SELECT sum(input_tokens+coalesce(output_tokens,0)) FROM llm_usage_ledger u
                    JOIN eval_jobs j USING(job_id,registration_id) JOIN eval_runs r USING(job_id,run_id)
                    JOIN study_arms a USING(arm_id)
                    WHERE a.arm_code=? AND u.phase='query' AND u.outcome='SUCCESS'
                    """, arm.required("arm_code").asText());
            assertThat(arm.required("query_tokens").intValue()).isEqualTo(measured).isPositive();
            assertThat(arm.required("tokens_per_query").asDouble())
                    .isEqualTo((double) measured / arm.required("queries").intValue());
        }
        assertThat(report.toString()).doesNotContain("Reedbank", "content_sha256", "prompt_trace", "api_key");
    }

    ObjectNode approveAndStart(ObjectNode study) throws Exception {
        var proposed = postAs("owner", "researcher", "studies", study, 201);
        assertThat(proposed.required("classification").asText()).isEqualTo("CONFIRMATORY");
        var preview = mapper.createObjectNode().put("study_id", proposed.required("study_id").asText())
                .put("preview_digest", proposed.required("preview_digest").asText());
        var registered = postAs("owner", "researcher", "registrations", preview, 201);
        String id = registered.remove("study_id").asText();
        postAs("reviewer", "approver", "grants", registered.deepCopy().put("reason", "synthetic Worker study")
                .put("expires_at", Instant.now().plusSeconds(900).toString()), 200);
        postAs("owner", "researcher", "studies/" + id + "/start", registered, 202);
        assertThat(requests).isEmpty();
        return registered;
    }
}
