package io.rageval.controlplane;

import static org.assertj.core.api.Assertions.assertThat;
import static org.awaitility.Awaitility.await;

import io.github.resilience4j.circuitbreaker.CircuitBreaker.State;
import io.rageval.controlplane.security.ExecutionPermit;
import java.time.Duration;
import java.util.UUID;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;
import okhttp3.mockwebserver.MockResponse;
import okhttp3.mockwebserver.SocketPolicy;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;

class GatewayRetryTest extends GatewayTestSupport {
    private final ExecutionPermit permit = queryPermit("SEALED", "STANDARD", "DISABLED", "sealed-scope");

    private static MockResponse rejected(int status) {
        return new MockResponse().setResponseCode(status)
                .setHeader("X-Upstream-Executed", "false")
                .setHeader("Retry-After", status == 429 ? "1" : "0");
    }

    /** A retry stays within one sealed query entitlement. There is no new case attempt or grant to charge. */
    private void assertAttempts(Exchange reply, String... outcomes) {
        UUID callId = UUID.fromString(reply.header("X-Call-Id"));
        var attempts = jdbc.queryForList("SELECT * FROM llm_usage_ledger WHERE call_id=? ORDER BY attempt_no", callId);
        assertThat(attempts).extracting("outcome").containsExactly((Object[]) outcomes);
        for (int i = 0; i < attempts.size(); i++) {
            assertThat(attempts.get(i))
                    .containsEntry("attempt_no", i + 1)
                    .containsEntry("route", CHAT)
                    .containsEntry("attempt_id", permit.attemptId())
                    .containsEntry("checkpoint_id", permit.checkpointId())
                    .containsEntry("job_id", permit.jobId())
                    .containsEntry("trace_id", reply.header("X-Trace-Id"));
        }
        assertThat(reply.elapsed()).isLessThan(Duration.ofSeconds(5));
    }

    @ParameterizedTest
    @ValueSource(ints = {429, 502, 503})
    void provenRejectionRetriesUnderTheSameCallAndSucceeds(int status) throws Exception {
        respondWith(i -> i == 1 ? rejected(status) : success());

        var reply = post(activate(permit), CHAT, REQUEST);

        assertThat(reply.status()).isEqualTo(200);
        assertThat(reply.elapsed().toMillis()).isGreaterThanOrEqualTo(status == 429 ? 980 : 15);
        assertThat(requests).hasSize(2).allSatisfy(request ->
                assertThat(request.getHeader("X-Call-Id")).isEqualTo(reply.header("X-Call-Id")));
        assertThat(rows()).hasSize(2);
        assertAttempts(reply, "UPSTREAM_" + status, "SUCCESS");
    }

    @ParameterizedTest
    @ValueSource(ints = {429, 502, 503})
    void provenRejectionStopsAtAttemptBudgetWithoutReview(int status) throws Exception {
        respondWith(i -> rejected(status));

        var reply = post(activate(permit), CHAT, REQUEST);

        reply.assertError(status == 429 ? 429 : 503, false);
        assertThat(reply.elapsed().toMillis()).isGreaterThanOrEqualTo(status == 429 ? 1980 : 50);
        if (status == 429) {
            assertThat(reply.header("Retry-After")).isEqualTo("1");
        }
        assertThat(requests).hasSize(3).allSatisfy(request ->
                assertThat(request.getHeader("X-Call-Id")).isEqualTo(reply.header("X-Call-Id")));
        assertThat(rows()).hasSize(3);
        String outcome = "UPSTREAM_" + status;
        assertAttempts(reply, outcome, outcome, outcome);
    }

    @Test
    void cannotRetryEarlyWhenRetryAfterExceedsRemainingDeadline() throws Exception {
        respondWith(i -> rejected(429).setHeader("Retry-After", 20));
        var reply = post(activate(permit), CHAT, REQUEST);
        reply.assertError(429, false);
        assertThat(reply.header("Retry-After")).isEqualTo("20");
        assertThat(requests).hasSize(1);
        assertAttempts(reply, "UPSTREAM_429");
    }

    @ParameterizedTest
    @ValueSource(booleans = {false, true})
    void tcpTimeoutOrRefusalBeforeSendingRecovers(boolean refused) throws Exception {
        sockets.failures = 1;
        sockets.refused = refused;

        var reply = post(activate(permit), CHAT, REQUEST);

        assertThat(reply.status()).isEqualTo(200);
        assertThat(reply.elapsed().toMillis()).isGreaterThanOrEqualTo(15);
        assertThat(sockets.connects.get()).isEqualTo(2);
        assertThat(requests).hasSize(1);
        assertAttempts(reply, "CONNECT_FAILED", "SUCCESS");
    }

    @ParameterizedTest
    @ValueSource(booleans = {false, true})
    void tcpTimeoutOrRefusalExhaustsBudgetBeforeAnyRequestBytes(boolean refused) throws Exception {
        sockets.failures = Integer.MAX_VALUE;
        sockets.refused = refused;

        var reply = post(activate(permit), CHAT, REQUEST);

        reply.assertError(503, false);
        assertThat(reply.elapsed().toMillis()).isGreaterThanOrEqualTo(50);
        assertThat(sockets.connects.get()).isEqualTo(3);
        assertThat(requests).isEmpty();
        assertAttempts(reply, "CONNECT_FAILED", "CONNECT_FAILED", "CONNECT_FAILED");
    }

    @ParameterizedTest
    @ValueSource(strings = {"rps", "tpm"})
    void localRedisBucketWaitsForRefillThenSendsOnce(String model) throws Exception {
        String token = activate(permit);
        String body = REQUEST.replace("test-chat", model);
        // The first request drains the 1-RPS bucket or uses 100 of 197 TPM.
        assertThat(post(token, CHAT, body).status()).isEqualTo(200);

        var reply = post(token, CHAT, body);

        assertThat(reply.status()).isEqualTo(200);
        assertThat(reply.elapsed().toMillis()).isGreaterThanOrEqualTo(500);
        assertThat(requests).hasSize(2);
        assertAttempts(reply, "LOCAL_THROTTLE", "SUCCESS");
    }

    @Test
    void rpsExhaustsAttemptBudgetWhenRedisClockMovesBackwards() throws Exception {
        String token = activate(permit);
        String body = REQUEST.replace("test-chat", "rps");
        assertThat(post(token, CHAT, body).status()).isEqualTo(200);
        // A clock correction cannot generate credits. Keep the real, exhausted
        // one-request bucket at its last timestamp through all three checks.
        String bucket = "gateway:quota:mock:rps";
        long consumedAt = Long.parseLong((String) redis.opsForHash().get(bucket, "updated"));
        redis.opsForHash().put(bucket, "updated", Long.toString(consumedAt + 60_000));

        var reply = post(token, CHAT, body);

        reply.assertError(429, false);
        assertThat(reply.header("Retry-After")).isEqualTo("1");
        assertThat(reply.elapsed().toMillis()).isGreaterThanOrEqualTo(1980);
        assertThat(requests).hasSize(1);
        assertAttempts(reply, "LOCAL_THROTTLE", "LOCAL_THROTTLE", "LOCAL_THROTTLE");
    }

    @Test
    void tokenBudgetCannotRefillBeforeDeadlineAndDoesNotConsumeAnotherModelsQuota() throws Exception {
        String token = activate(permit);
        String body = REQUEST.replace("test-chat", "slow");
        assertThat(post(token, CHAT, body).status()).isEqualTo(200);

        var reply = post(token, CHAT, body);

        reply.assertError(429, false);
        assertThat(Integer.parseInt(reply.header("Retry-After"))).isBetween(55, 60);
        assertThat(requests).hasSize(1);
        assertAttempts(reply, "LOCAL_THROTTLE");
        assertThat(post(token, CHAT, REQUEST).status()).isEqualTo(200);
        assertThat(requests).hasSize(2);
    }

    @Test
    void refusesOversizedRequestBeforeUpstreamDispatch() throws Exception {
        var reply = post(activate(permit), CHAT, REQUEST.replace("test-chat", "slow")
                .replace("\"seed\":73", "\"max_tokens\":200"));
        reply.assertError(429, false);
        assertThat(requests).isEmpty();
        assertAttempts(reply, "LOCAL_THROTTLE");
    }

    @ParameterizedTest
    @ValueSource(booleans = {false, true})
    void overlapRetriesOnlyWhenTheFirstCallReleasesItsSlot(boolean releaseDuringBackoff) throws Exception {
        String token = activate(permit);
        var inFlight = new CountDownLatch(1);
        var release = new CountDownLatch(1);
        respondWith(i -> {
            inFlight.countDown();
            try {
                release.await(3, TimeUnit.SECONDS);
            } catch (InterruptedException ex) {
                Thread.currentThread().interrupt();
            }
            return success();
        });

        try (var executor = Executors.newVirtualThreadPerTaskExecutor()) {
            var first = executor.submit(() -> post(token, CHAT, REQUEST));
            try {
                assertThat(inFlight.await(5, TimeUnit.SECONDS)).isTrue();
                var second = executor.submit(() -> post(token, CHAT, REQUEST));
                if (releaseDuringBackoff) {
                    await().pollDelay(Duration.ZERO).pollInterval(Duration.ofMillis(2))
                            .atMost(Duration.ofSeconds(1)).until(() -> jdbc.queryForObject("""
                                    SELECT EXISTS (SELECT 1 FROM llm_usage_ledger WHERE outcome='LOCAL_CONCURRENCY')
                                    """, Boolean.class));
                    release.countDown();
                    var retry = second.get();
                    assertThat(retry.status()).isEqualTo(200);
                    assertAttempts(retry, "LOCAL_CONCURRENCY", "SUCCESS");
                } else {
                    var blocked = second.get();
                    blocked.assertError(429, false);
                    assertAttempts(blocked, "LOCAL_CONCURRENCY", "LOCAL_CONCURRENCY", "LOCAL_CONCURRENCY");
                }
            } finally {
                release.countDown();
            }
            assertThat(first.get().status()).isEqualTo(200);
        }
        assertThat(requests).hasSize(releaseDuringBackoff ? 2 : 1);
    }

    @Test
    void opensBreakerThenUsesOnlyFrozenModelForHalfOpenProbe() throws Exception {
        String token = activate(permit);
        var breaker = breakers.circuitBreaker("mock:test-chat");
        respondWith(i -> i <= 3 ? rejected(503) : success());

        post(token, CHAT, REQUEST).assertError(503, false);
        assertThat(breaker.getState()).isEqualTo(State.OPEN);
        var blocked = post(token, CHAT, REQUEST);
        blocked.assertError(503, false);
        assertAttempts(blocked, "CIRCUIT_OPEN");
        assertThat(requests).hasSize(3);

        await().atMost(Duration.ofSeconds(4)).until(() -> breaker.getState() == State.HALF_OPEN);
        assertThat(post(token, CHAT, REQUEST).status()).isEqualTo(200);
        assertThat(breaker.getState()).isEqualTo(State.CLOSED);
        assertThat(requests).hasSize(4);
        for (var request : requests) {
            assertThat(mapper.readTree(request.getBody().readUtf8()).get("model").asText()).isEqualTo("test-chat");
        }
    }

    @ParameterizedTest
    @ValueSource(booleans = {true, false})
    void retryRechecksRevocationAndLeaseEpoch(boolean revoke) throws Exception {
        respondWith(i -> {
            if (revoke) {
                permits.revoke(permit.jobId());
            } else {
                permits.activate(new ExecutionPermit(permit.purpose(), permit.registrationId(), permit.jobId(),
                        permit.runId(), permit.checkpointId(), permit.caseId(), permit.attemptId(), null,
                        permit.planDigest(), permit.leaseEpoch() + 1, permit.phase(), permit.studyMode(),
                        permit.protocol(), permit.allowedModels(), permit.authScope(), permit.cachePolicy(), permit.expiresAt()));
            }
            return rejected(503);
        });

        var reply = post(activate(permit), CHAT, REQUEST);

        reply.assertError(revoke ? 403 : 409, false);
        assertThat(reply.body().get("code").asText()).isEqualTo(revoke ? "GRANT_REVOKED" : "STALE_LEASE");
        assertThat(requests).hasSize(1);
        assertAttempts(reply, "UPSTREAM_503");
    }

    @ParameterizedTest
    @ValueSource(ints = {429, 502, 503})
    void statusAloneNeverJustifiesReplayEvenWithRetryAfterZero(int status) throws Exception {
        respondWith(i -> new MockResponse().setResponseCode(status).setHeader("Retry-After", 0));
        assertIndeterminate(502);
    }

    @Test
    void postSendReadTimeoutDoesNotReplay() throws Exception {
        respondWith(i -> success().setBodyDelay(2, TimeUnit.SECONDS));
        assertIndeterminate(504);
    }

    @Test
    void truncatedResponseDoesNotReplay() throws Exception {
        respondWith(i -> success().setSocketPolicy(SocketPolicy.DISCONNECT_DURING_RESPONSE_BODY));
        assertIndeterminate(502);
    }

    @Test
    void interruptAfterRequestTransmissionDoesNotReplay() throws Exception {
        respondWith(i -> {
            sockets.caller.interrupt();
            return success().setBodyDelay(2, TimeUnit.SECONDS);
        });
        assertIndeterminate(502);
    }

    private void assertIndeterminate(int status) throws Exception {
        var reply = post(activate(permit), CHAT, REQUEST);
        reply.assertError(status, true);
        assertThat(requests).hasSize(1);
        assertThat(rows()).singleElement().satisfies(row -> {
            assertThat(row.get("input_tokens")).isNull();
            assertThat(row.get("output_tokens")).isNull();
        });
        assertAttempts(reply, "INDETERMINATE");
    }
}
