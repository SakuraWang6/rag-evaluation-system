package io.rageval.controlplane;

import static org.assertj.core.api.Assertions.assertThat;
import static org.awaitility.Awaitility.await;

import java.net.HttpURLConnection;
import java.net.URI;
import java.nio.charset.StandardCharsets;
import java.time.Duration;
import java.util.Map;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;
import okhttp3.mockwebserver.MockResponse;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;
import org.springframework.boot.test.web.server.LocalServerPort;

class GatewayBoundaryTest extends GatewayTestSupport {
    private static final Map<String, String> KEY_HEADER = Map.of("Idempotency-Key", "provider-operation-18");

    @Test
    void revocationDuringUploadBlocksEvenTheFirstSend(@LocalServerPort int port) throws Exception {
        var permit = queryPermit();
        String token = activate(permit);
        byte[] body = REQUEST.getBytes(StandardCharsets.UTF_8);
        var url = URI.create("http://127.0.0.1:" + port + CHAT).toURL();
        var connection = (HttpURLConnection) url.openConnection(java.net.Proxy.NO_PROXY);
        try {
            connection.setConnectTimeout(8000);
            connection.setReadTimeout(8000);
            connection.setRequestMethod("POST");
            connection.setRequestProperty("Authorization", "Bearer " + token);
            connection.setRequestProperty("Content-Type", "application/json");
            connection.setDoOutput(true);
            connection.setFixedLengthStreamingMode(body.length);
            // A publisher can request the second chunk before it flushes the first.
            // Send the prefix explicitly before waiting for server-side admission.
            try (var stream = connection.getOutputStream()) {
                stream.write(body, 0, 1);
                stream.flush();
                await().atMost(Duration.ofSeconds(4)).until(() ->
                        jdbc.queryForObject("SELECT count(*) FROM gateway_permit_audit WHERE job_id = ?",
                                Integer.class, permit.jobId()) == 1);
                permits.revoke(permit.jobId());
                stream.write(body, 1, body.length - 1);
            }
            assertThat(connection.getResponseCode()).isEqualTo(403);
            try (var error = connection.getErrorStream()) {
                assertThat(mapper.readTree(error).get("code").textValue()).isEqualTo("GRANT_REVOKED");
            }
        } finally {
            connection.disconnect();
        }
        assertThat(requests).isEmpty();
        assertThat(rows()).isEmpty();
    }

    @Test
    void failedAdmissionCannotLeaveAPhantomIdempotencyKey() throws Exception {
        var token = activate(queryPermit());
        jdbc.execute("ALTER TABLE llm_usage_ledger ADD CONSTRAINT simulate_insert_error CHECK (false)");
        try {
            post(token, CHAT, REQUEST, KEY_HEADER).assertError(503, false);
            assertThat(jdbc.queryForObject("SELECT count(*) FROM gateway_call_keys", Integer.class)).isZero();
            assertThat(requests).isEmpty();
        } finally {
            jdbc.execute("ALTER TABLE llm_usage_ledger DROP CONSTRAINT simulate_insert_error");
        }
        assertThat(post(token, CHAT, REQUEST, KEY_HEADER).body()).isEqualTo(mapper.readTree(ANSWER));
        assertThat(requests).hasSize(1);
    }

    @Test
    void permanentRejectionIsNeitherRetriedNorMarkedUnknown() throws Exception {
        respondWith(i -> new MockResponse().setResponseCode(400)
                .setHeader("X-Upstream-Executed", "false").setBody("private-prompt"));
        var reply = post(activate(queryPermit()), CHAT, REQUEST);
        reply.assertError(502, false);
        assertThat(reply.body().required("retryable").booleanValue()).isFalse();
        assertThat(rows()).extracting("outcome").containsExactly("UPSTREAM_REJECTED");
        assertThat(requests).hasSize(1);
    }

    @Test
    void keyReplayOnlyReturnsResourceReferenceAndAlwaysRechecksAuthorization() throws Exception {
        var permit = queryPermit("SEALED", "STANDARD", "DISABLED", "sealed");
        var token = activate(permit);
        var original = post(token, CHAT, REQUEST, KEY_HEADER);
        String callId = original.header("X-Call-Id");
        var duplicate = post(token, CHAT, """
                {"temperature":0,"seed":73,"model":"test-chat",
                 "messages":[{"content":"private-prompt","role":"user"}]}
                """, KEY_HEADER);
        assertThat(duplicate.header("X-Call-Id")).isEqualTo(callId);
        assertThat(duplicate.body()).isEqualTo(mapper.createObjectNode().put("call_id", callId));

        var conflict = post(token, CHAT, REQUEST.replace("73", "74"), KEY_HEADER);
        conflict.assertError(409, false);
        assertThat(conflict.body().get("code").textValue()).isEqualTo("IDEMPOTENCY_CONFLICT");
        permits.revoke(permit.jobId());
        post(token, CHAT, REQUEST, KEY_HEADER).assertError(403, false);
        assertThat(requests).hasSize(1);
        assertThat(rows()).hasSize(1);
        assertThat(jdbc.queryForList("SELECT * FROM gateway_call_keys").toString())
                .doesNotContain("private-prompt", "private-answer", "provider-operation-18", token);
    }

    @Test
    void concurrentDuplicateDoesNotRaceIntoAnIndependentDispatch() throws Exception {
        var token = activate(queryPermit());
        var pending = new CountDownLatch(1);
        var release = new CountDownLatch(1);
        respondWith(index -> {
            pending.countDown();
            try {
                release.await(2, TimeUnit.SECONDS);
            } catch (InterruptedException interrupted) {
                Thread.currentThread().interrupt();
            }
            return success();
        });
        try (var executor = Executors.newVirtualThreadPerTaskExecutor()) {
            var first = executor.submit(() -> post(token, CHAT, REQUEST, KEY_HEADER));
            try {
                assertThat(pending.await(5, TimeUnit.SECONDS)).isTrue();
                var duplicate = post(token, CHAT, REQUEST, KEY_HEADER);
                assertThat(duplicate.body().required("call_id").textValue())
                        .isEqualTo(requests.getFirst().getHeader("X-Call-Id"));
            } finally {
                release.countDown();
            }
            assertThat(first.get().status()).isEqualTo(200);
        }
        assertThat(rows()).hasSize(1);
        assertThat(requests).hasSize(1);
    }

    @Test
    void externalReportsRequireAKeyAndAreCountedOnce() throws Exception {
        String token = activate(queryPermit());
        String path = "/v1/unmetered-external";
        post(token, path, "").assertError(400, false);
        var first = post(token, path, "", KEY_HEADER);
        var next = post(token, path, "", KEY_HEADER);
        assertThat(first.status()).isEqualTo(200);
        assertThat(next.body()).isEqualTo(first.body());
        assertThat(rows()).hasSize(1);
        assertThat(requests).isEmpty();
    }

    @ParameterizedTest
    @ValueSource(strings = {"{", "null", "[]", "{}", "{\"model\":\"test-chat\"} {}",
            "{\"model\":\"test-chat\", \"model\":\"test-chat\"}"})
    void malformedJsonFailsBeforeDispatchAndUnsafeTraceIsReplaced(String body) throws Exception {
        var reply = post(activate(queryPermit()), CHAT, body, Map.of("X-Trace-Id", "private-prompt"));
        reply.assertError(400, false);
        assertThat(reply.header("X-Trace-Id")).matches("tr_[a-f0-9]{32}");
        assertThat(requests).isEmpty();
        assertThat(rows()).isEmpty();
    }

    @ParameterizedTest
    @ValueSource(strings = {"redirect", "echo", "ambiguous-proof", "broken-json", "model", "model_revision"})
    void unsafeProviderRepliesCannotLeakOrReplay(String kind) throws Exception {
        respondWith(index -> switch (kind) {
            case "redirect" -> new MockResponse().setResponseCode(307).addHeader("Location", server.url("/redirect"));
            case "model", "model_revision" -> success().setBody("{\"" + kind + "\":\"fallback\"}");
            case "echo" -> new MockResponse().setBody("{\"reply\":[{\"secret\":\"" + KEY + "\"}]}");
            case "ambiguous-proof" -> new MockResponse().setResponseCode(503)
                    .addHeader("X-Upstream-Executed", "true").addHeader("X-Upstream-Executed", "false");
            default -> new MockResponse().setBody("{");
        });
        var reply = post(activate(queryPermit()), CHAT, REQUEST);
        reply.assertError(502, true);
        assertThat(rows()).extracting("outcome").containsExactly("INDETERMINATE");
        assertThat(requests).hasSize(1);
    }
}
