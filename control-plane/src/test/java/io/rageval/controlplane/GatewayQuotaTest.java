package io.rageval.controlplane;

import static org.assertj.core.api.Assertions.assertThat;

import java.util.Map;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;

class GatewayQuotaTest extends GatewayTestSupport {
    @Test
    void redisCannotConfirmRemainingCapacitySoNoRequestIsSent() throws Exception {
        // WRONGTYPE in the Lua script simulates an unreadable quota without stopping shared Redis.
        redis.opsForValue().set("gateway:quota:mock:test-chat", "invalid-state");
        var reply = post(activate(queryPermit()), CHAT, REQUEST);

        reply.assertError(503, false);
        assertThat(requests).isEmpty();
        assertThat(rows()).extracting("outcome").containsExactly("QUOTA_UNAVAILABLE");
        assertThat(breakers.circuitBreaker("mock:test-chat").getMetrics().getNumberOfFailedCalls()).isZero();
    }

    @ParameterizedTest
    @ValueSource(strings = {"\"n\":0", "\"max_tokens\":-1", "\"max_completion_tokens\":2.5", "\"n\":\"2\""})
    void invalidOutputOptionsCannotBypassAccounting(String option) throws Exception {
        var reply = post(activate(queryPermit()), CHAT, REQUEST.replace("\"seed\":73", option));

        reply.assertError(422, false);
        assertThat(requests).isEmpty();
        assertThat(rows()).extracting("outcome").containsExactly("INVALID_TOKEN_OPTIONS");
        assertThat(redis.hasKey("gateway:quota:mock:test-chat")).isFalse();
    }

    @ParameterizedTest
    @ValueSource(strings = {"\"n\":2", "\"max_completion_tokens\":9223372036854775808"})
    void multipleCompletionsAndHugeLimitsCannotOverflowTheTokenEstimate(String option) throws Exception {
        var body = REQUEST.replace("test-chat", "slow").replace("\"seed\":73", option);
        var reply = post(activate(queryPermit()), CHAT, body);

        reply.assertError(429, false);
        assertThat(rows()).extracting("outcome").containsExactly("LOCAL_THROTTLE");
        assertThat(requests).isEmpty();
    }

    @Test
    void identicalModelNamesHaveIndependentCredentialsQuotasAndCaches() throws Exception {
        String token = activate(queryPermit("DEV", "STANDARD", "OPT_IN_ENABLED", "shared-scope"));
        String body = REQUEST.replace("test-chat", "shared");
        var first = Map.of("X-Provider", "mock");
        var second = Map.of("X-Provider", "another");
        post(token, CHAT, body).assertError(422, false);

        // Both buckets admit just one request per minute. A shared quota would reject the second,
        // and a shared cache would return the first response without contacting the second provider.
        assertThat(post(token, CHAT, body, first).status()).isEqualTo(200);
        assertThat(post(token, CHAT, body, second).status()).isEqualTo(200);
        assertThat(post(token, CHAT, body, second).status()).isEqualTo(200);
        assertThat(post(token, CHAT, body, first).status()).isEqualTo(200);
        post(token, CHAT, body.replace("73", "74"), first).assertError(429, false);

        assertThat(requests).extracting(request -> request.getHeader("Authorization"))
                .containsExactly("Bearer " + KEY, "Bearer " + OTHER_KEY);
        assertThat(rows()).extracting("provider").containsExactly("mock", "another", "another", "mock", "mock");
        assertThat(rows()).extracting("outcome")
                .containsExactly("SUCCESS", "SUCCESS", "CACHE_HIT", "CACHE_HIT", "LOCAL_THROTTLE");
        assertThat(redis.keys("gateway:cache:*")).hasSize(2);
    }
}
