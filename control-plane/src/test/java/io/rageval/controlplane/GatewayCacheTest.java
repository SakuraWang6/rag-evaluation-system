package io.rageval.controlplane;

import static org.assertj.core.api.Assertions.assertThat;

import java.util.Map;
import java.util.UUID;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.CsvSource;
import org.junit.jupiter.params.provider.ValueSource;

class GatewayCacheTest extends GatewayTestSupport {
    private String optIn(String scope) {
        return activate(queryPermit("DEV", "STANDARD", "OPT_IN_ENABLED", scope));
    }

    @Test
    void sharesOnlyWithinOneAuthorizedScopeAndFullCanonicalRequest() throws Exception {
        String token = optIn("a");
        var original = post(token, CHAT, REQUEST);
        var hit = post(token, CHAT, """
                {"seed":73, "temperature":0,
                 "messages":[{"content":"private-prompt","role":"user"}],"model":"test-chat"}
                """);

        assertThat(requests).hasSize(1);
        assertThat(hit.status()).isEqualTo(200);
        assertThat(hit.body()).isEqualTo(original.body());
        assertThat(hit.header("X-Call-Id")).isNotEqualTo(original.header("X-Call-Id"));
        assertThat(rows()).hasSize(2).last().satisfies(row -> {
            assertThat(row).containsEntry("outcome", "CACHE_HIT")
                    .containsEntry("attempt_no", 1)
                    .containsEntry("cache_hit", true)
                    .containsEntry("call_id", UUID.fromString(hit.header("X-Call-Id")));
        });
        assertThat(redis.keys("gateway:cache:*")).singleElement().satisfies(key -> {
            assertThat(key).matches("gateway:cache:[a-f0-9]{64}");
            assertThat(redis.getExpire(key)).isBetween(1L, 60L);
        });

        assertThat(post(token, CHAT, REQUEST.replace("73", "74")).status()).isEqualTo(200);
        assertThat(post(token, CHAT, REQUEST.replace("private-prompt", "else")).status()).isEqualTo(200);
        assertThat(post(optIn("b"), CHAT, REQUEST).status()).isEqualTo(200);
        assertThat(requests).hasSize(4);
        assertThat(rows()).extracting("outcome")
                .containsExactly("SUCCESS", "CACHE_HIT", "SUCCESS", "SUCCESS", "SUCCESS");
    }

    @ParameterizedTest
    @ValueSource(strings = {EMBEDDINGS, RERANK})
    void deterministicNonChatCallsNeedNoTemperature(String path) throws Exception {
        String token = optIn("a");
        String body = path.equals(EMBEDDINGS)
                ? EMBEDDING_REQUEST
                : "{\"model\":\"test-chat\",\"query\":\"private-prompt\",\"documents\":[\"a\"]}";
        var provider = Map.of("X-Provider", "mock");
        respondWith(i -> path.equals(EMBEDDINGS) ? embeddingSuccess() : success());
        assertThat(post(token, path, body, provider).status()).isEqualTo(200);
        assertThat(post(token, path, body, provider).status()).isEqualTo(200);
        assertThat(requests).hasSize(1);
        assertThat(rows()).extracting("outcome").containsExactly("SUCCESS", "CACHE_HIT");
    }

    @ParameterizedTest
    @CsvSource({
        "DEV,STANDARD,DISABLED",
        "SEALED,STANDARD,OPT_IN_ENABLED",
        "DEV,FORMAL_LATENCY,OPT_IN_ENABLED"
    })
    void restrictedCallsNeitherReadNorPopulateCache(String mode, String protocol, String policy) throws Exception {
        String eligible = optIn("a");
        String restricted = activate(queryPermit(mode, protocol, policy, "a"));
        assertThat(post(eligible, CHAT, REQUEST).status()).isEqualTo(200);
        assertThat(post(restricted, CHAT, REQUEST).status()).isEqualTo(200);
        String changed = REQUEST.replace("73", "74");
        assertThat(post(restricted, CHAT, changed).status()).isEqualTo(200);
        assertThat(post(eligible, CHAT, changed).status()).isEqualTo(200);
        assertThat(requests).hasSize(4);
        assertThat(rows()).extracting("cache_hit").containsOnly(false);
    }

    @ParameterizedTest
    @ValueSource(strings = {"\"temperature\":0", "\"seed\":73", "\"temperature\":0.5,\"seed\":73"})
    void evenOptInCannotCacheUnseededOrStochasticChat(String options) throws Exception {
        String token = optIn("a");
        String body = REQUEST.replace("\"temperature\":0,\"seed\":73", options);
        assertThat(post(token, CHAT, body).status()).isEqualTo(200);
        assertThat(post(token, CHAT, body).status()).isEqualTo(200);
        assertThat(requests).hasSize(2);
        assertThat(redis.keys("gateway:cache:*")).isEmpty();
    }

    @Test
    void revocationBlocksAnOtherwiseEligibleCacheHit() throws Exception {
        var permit = queryPermit("DEV", "STANDARD", "OPT_IN_ENABLED", "a");
        String token = activate(permit);
        assertThat(post(token, CHAT, REQUEST).status()).isEqualTo(200);
        permits.revoke(permit.jobId());
        post(token, CHAT, REQUEST).assertError(403, false);
        assertThat(requests).hasSize(1);
        assertThat(rows()).extracting("outcome").containsExactly("SUCCESS");
    }
}
