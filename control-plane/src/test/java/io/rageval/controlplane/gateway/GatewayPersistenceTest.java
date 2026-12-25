package io.rageval.controlplane.gateway;

import static org.assertj.core.api.Assertions.assertThat;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.times;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import io.rageval.controlplane.GatewayTestSupport;
import io.rageval.controlplane.api.ModelCall;
import io.rageval.controlplane.config.GatewayProperties;
import io.rageval.controlplane.ledger.UsageLedger;
import java.util.UUID;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.data.redis.RedisConnectionFailureException;
import org.springframework.data.redis.core.StringRedisTemplate;

class GatewayPersistenceTest extends GatewayTestSupport {
    @Test
    void unavailableOptionalCacheDoesNotLoseOrReplayTheSuccessfulResponse(
            @Autowired GatewayProperties settings, @Autowired UsageLedger ledger,
            @Autowired ProviderDispatch dispatch, @Autowired GatewayMetrics metrics) throws Exception {
        // Fail only the optional cache. The quota still goes through real Redis.
        var unavailable = mock(StringRedisTemplate.class);
        when(unavailable.opsForValue()).thenThrow(new RedisConnectionFailureException("offline"));
        var cache = new DevelopmentCache(unavailable, mapper, settings);
        var service = new GatewayService(settings, ledger, permits, cache, dispatch, metrics);
        var permit = queryPermit("DEV", "STANDARD", "OPT_IN_ENABLED", "scope");
        permits.activate(permit);
        var binding = settings.resolve("mock", "test-chat", CHAT);
        var call = new ModelCall(UUID.randomUUID(), "tr_1234", permit, binding, CHAT, mapper.readTree(REQUEST));

        assertThat(service.execute(call, null).body()).isEqualTo(mapper.readTree(ANSWER));
        verify(unavailable, times(2)).opsForValue();
        assertThat(requests).hasSize(1);
        assertThat(rows()).extracting("outcome").containsExactly("SUCCESS");
    }

    @Test
    void failedLedgerFinalizationLeavesDurableUncertaintyAndNeverResends() throws Exception {
        jdbc.execute("ALTER TABLE llm_usage_ledger ADD CONSTRAINT simulate_write_error CHECK (outcome <> 'SUCCESS')");
        try {
            var reply = post(activate(queryPermit()), CHAT, REQUEST);
            reply.assertError(502, true);
            assertThat(requests).hasSize(1);
            assertThat(rows()).singleElement().satisfies(row ->
                    assertThat(row).containsEntry("outcome", "INDETERMINATE").containsEntry("finished_at", null));
        } finally {
            jdbc.execute("ALTER TABLE llm_usage_ledger DROP CONSTRAINT simulate_write_error");
        }
    }
}
