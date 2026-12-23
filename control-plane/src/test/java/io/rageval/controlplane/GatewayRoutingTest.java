package io.rageval.controlplane;

import static org.assertj.core.api.Assertions.assertThat;

import io.rageval.controlplane.security.ExecutionPermit;
import java.time.Instant;
import java.util.Map;
import java.util.Set;
import java.util.UUID;
import okhttp3.mockwebserver.MockResponse;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.extension.ExtendWith;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.CsvSource;
import org.junit.jupiter.params.provider.ValueSource;
import org.springframework.boot.test.system.CapturedOutput;
import org.springframework.boot.test.system.OutputCaptureExtension;

@ExtendWith(OutputCaptureExtension.class)
class GatewayRoutingTest extends GatewayTestSupport {
    @ParameterizedTest
    @ValueSource(strings = {CHAT, EMBEDDINGS, RERANK})
    void tracesWorkerToProviderAndLedgerWithoutPersistingPayloads(String path, CapturedOutput output)
            throws Exception {
        var permit = queryPermit();
        String token = activate(permit);
        boolean embedding = EMBEDDINGS.equals(path);
        String body = switch (path) {
            case EMBEDDINGS -> EMBEDDING_REQUEST;
            case RERANK -> """
                    {"model":"test-chat","query":"private-prompt","documents":["private-document"]}
                    """;
            default -> REQUEST;
        };
        respondWith(i -> (embedding ? embeddingSuccess() : success())
                .setHeader("X-Private", KEY).setHeader("Set-Cookie", KEY));

        var reply = post(token, path, body,
                Map.of("X-Trace-Id", "tr_61ae", "X-Caller", "private-gold", "X-Provider", "mock"));

        assertThat(reply.status()).as(reply.body().toString()).isEqualTo(200);
        assertThat(reply.body()).isEqualTo(mapper.readTree(embedding ? EMBEDDING_ANSWER : ANSWER));
        assertThat(reply.header("X-Trace-Id")).isEqualTo("tr_61ae");
        assertThat(reply.header("Cache-Control")).contains("no-store");
        assertThat(reply.headers().toString()).doesNotContain(KEY, token);
        assertThat(sockets.caller.isVirtual()).isTrue();
        assertThat(requests).singleElement().satisfies(upstream -> {
            assertThat(upstream.getPath()).isEqualTo(path);
            assertThat(upstream.getMethod()).isEqualTo("POST");
            assertThat(upstream.getHeaders().values("Authorization")).containsExactly("Bearer " + KEY);
            assertThat(upstream.getHeader("X-Caller")).isNull();
            assertThat(upstream.getHeader("X-Trace-Id")).isEqualTo("tr_61ae");
        });
        assertThat(mapper.readTree(requests.getFirst().getBody().readUtf8())).isEqualTo(mapper.readTree(body));
        assertThat(rows()).singleElement().satisfies(row -> {
            assertThat(row)
                    .containsEntry("registration_id", permit.registrationId())
                    .containsEntry("job_id", permit.jobId())
                    .containsEntry("run_id", permit.runId())
                    .containsEntry("checkpoint_id", permit.checkpointId())
                    .containsEntry("case_id", permit.caseId())
                    .containsEntry("attempt_id", permit.attemptId())
                    .containsEntry("phase", "query")
                    .containsEntry("route", path)
                    .containsEntry("trace_id", "tr_61ae")
                    .containsEntry("call_id", UUID.fromString(reply.header("X-Call-Id")))
                    .containsEntry("attempt_no", 1)
                    .containsEntry("provider", "mock")
                    .containsEntry("model", embedding ? "test-embed" : "test-chat")
                    .containsEntry("model_revision", "r1")
                    .containsEntry("input_tokens", 21L)
                    .containsEntry("output_tokens", embedding ? 0L : 5L)
                    .containsEntry("cache_hit", false)
                    .containsEntry("outcome", "SUCCESS");
            assertThat((long) row.get("latency_ms")).isNotNegative();
        });
        assertThat(rows() + output.getAll()).doesNotContain(KEY, token, "private-prompt", "private-answer",
                "private-document", "private-gold");
    }

    @Test
    void upstreamErrorsNeverEscapeEvenWhenTheyEchoTheProviderCredential(CapturedOutput output) throws Exception {
        var token = activate(queryPermit());
        respondWith(i -> new MockResponse().setResponseCode(502).setHeader("X-Secret", KEY)
                .setBody(KEY + " private-prompt private-answer private-gold"));
        var reply = post(token, CHAT, REQUEST);
        reply.assertError(502, true);
        assertThat(reply.body().size()).isEqualTo(6);
        assertThat(output.getAll() + rows() + reply.body() + reply.headers())
                .doesNotContain(KEY, token, "private-prompt", "private-answer", "private-gold", "stackTrace");
    }

    @Test
    void rejectsMissingAndTamperedBearerBeforeProviderAdmission() throws Exception {
        var token = activate(queryPermit());
        post(null, CHAT, REQUEST).assertError(401, false);
        post(token + "invalid", CHAT, REQUEST).assertError(401, false);
        assertThat(requests).isEmpty();
        assertThat(rows()).isEmpty();
        assertThat(jdbc.queryForList("SELECT decision FROM gateway_permit_audit", String.class))
                .containsExactly("DENY", "DENY");
    }

    @ParameterizedTest
    @CsvSource({
        "purpose,403,WRONG_PURPOSE",
        "job,403,GRANT_REVOKED",
        "plan,409,PLAN_DRIFT",
        "epoch,409,STALE_LEASE",
        "expiry,401,TOKEN_EXPIRED",
        "revoked,403,GRANT_REVOKED"
    })
    void rejectsSignedButUnauthorizedExecution(String change, int status, String code) throws Exception {
        var p = queryPermit();
        permits.activate(p);
        if (change.equals("revoked")) {
            permits.revoke(p.jobId());
        }
        var modified = new ExecutionPermit(
                change.equals("purpose") ? "ARTIFACT_PUBLISH" : p.purpose(),
                p.registrationId(), change.equals("job") ? UUID.randomUUID() : p.jobId(),
                p.runId(), p.checkpointId(), p.caseId(), p.attemptId(), p.reviewDigest(),
                change.equals("plan") ? "sha256:" + "b".repeat(64) : p.planDigest(),
                change.equals("epoch") ? p.leaseEpoch() + 1 : p.leaseEpoch(),
                p.phase(), p.studyMode(), p.protocol(), p.allowedModels(), p.authScope(), p.cachePolicy(),
                change.equals("expiry") ? Instant.now().minusSeconds(1) : p.expiresAt());

        var reply = post(tokens.issue(modified), CHAT, REQUEST);

        reply.assertError(status, false);
        assertThat(reply.body().get("code").asText()).isEqualTo(code);
        assertThat(requests).isEmpty();
        assertThat(rows()).isEmpty();
        assertThat(jdbc.queryForList("""
                SELECT reason_code FROM gateway_permit_audit WHERE decision='DENY' AND trace_id=?
                """, String.class, reply.header("X-Trace-Id"))).containsExactly(code);
    }

    @Test
    void rejectsConfiguredModelWhoseRevisionDoesNotMatchTheFrozenPermit() throws Exception {
        var p = queryPermit();
        var wrongRevision = new ExecutionPermit(p.purpose(), p.registrationId(), p.jobId(), p.runId(),
                p.checkpointId(), p.caseId(), p.attemptId(), p.reviewDigest(), p.planDigest(), p.leaseEpoch(),
                p.phase(), p.studyMode(), p.protocol(), Set.of("mock/test-chat@r2"),
                p.authScope(), p.cachePolicy(), p.expiresAt());
        var reply = post(activate(wrongRevision), CHAT, REQUEST);
        reply.assertError(403, false);
        assertThat(reply.body().required("code").asText()).isEqualTo("MODEL_FORBIDDEN");
        assertThat(requests).isEmpty();
        assertThat(rows()).isEmpty();
    }

    @Test
    void failsClosedOnUnroutedRequestsAndStreaming() throws Exception {
        var token = activate(queryPermit());
        var unknown = post(token, "/v1/images/generations", REQUEST);
        unknown.assertError(404, false);
        assertThat(unknown.body().get("code").asText()).isEqualTo("UNSUPPORTED_ROUTE");
        var stream = post(token, CHAT, REQUEST.replace("\"seed\":73", "\"stream\":true"));
        stream.assertError(422, false);
        assertThat(stream.body().get("code").asText()).isEqualTo("STREAMING_UNSUPPORTED");
        post(token, CHAT, REQUEST.replace("test-chat", "other-model")).assertError(403, false);
        assertThat(requests).isEmpty();
    }

    @Test
    void declaresUnknownExternalCoverageWithoutInventingIdentityOrZeroCost() throws Exception {
        var reply = post(activate(queryPermit()), "/v1/unmetered-external", "",
                Map.of("Idempotency-Key", UUID.randomUUID().toString()));
        assertThat(reply.status()).isEqualTo(200);
        assertThat(requests).isEmpty();
        assertThat(rows()).singleElement().satisfies(row -> {
            assertThat(row).containsEntry("outcome", "UNMETERED_EXTERNAL")
                    .containsEntry("route", "/v1/unmetered-external")
                    .containsEntry("call_id", UUID.fromString(reply.header("X-Call-Id")));
            for (String field : new String[]{"latency_ms", "input_tokens", "output_tokens", "cache_hit",
                    "provider", "model", "model_revision"}) {
                assertThat(row).containsEntry(field, null);
            }
        });
    }
}
