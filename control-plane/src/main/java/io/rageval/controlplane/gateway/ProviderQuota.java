package io.rageval.controlplane.gateway;

import com.fasterxml.jackson.databind.JsonNode;
import io.rageval.controlplane.api.GatewayException;
import io.rageval.controlplane.api.ModelCall;
import java.time.Duration;
import java.util.List;
import org.springframework.core.io.ClassPathResource;
import org.springframework.dao.DataAccessException;
import org.springframework.data.redis.core.StringRedisTemplate;
import org.springframework.data.redis.core.script.RedisScript;
import org.springframework.stereotype.Component;

/** Per-model provider capacity. This never reserves or releases study grants. */
@Component
final class ProviderQuota {
    private static final RedisScript<Long> ACQUIRE = RedisScript.of(new ClassPathResource("lua/acquire.lua"), Long.class);

    private final StringRedisTemplate redis;

    ProviderQuota(StringRedisTemplate redis) {
        this.redis = redis;
    }

    void acquire(String key, ModelCall call, int requestBytes) {
        var binding = call.binding();
        long requested = estimate(call.body(), requestBytes, binding.minimumTokens());
        Long waitMillis;
        try {
            waitMillis = redis.execute(ACQUIRE, List.of("gateway:quota:" + key),
                    Integer.toString(binding.rps()), Integer.toString(binding.tpm()), Long.toString(requested));
        } catch (DataAccessException unavailable) {
            throw new GatewayException(503, "QUOTA_UNAVAILABLE");
        }
        if (waitMillis == null) {
            throw new GatewayException(503, "QUOTA_UNAVAILABLE");
        }
        if (waitMillis != 0) {
            // A request larger than a full bucket cannot succeed through backoff.
            boolean canRefill = waitMillis > 0;
            Duration wait = canRefill ? Duration.ofMillis(waitMillis) : Duration.ofMinutes(1);
            throw new GatewayException(429, "LOCAL_THROTTLE", canRefill, false, wait);
        }
    }

    private static long estimate(JsonNode body, int bytes, int minimum) {
        long completions = tokenOption(body.path("n"), 1);
        long cap = Math.max(tokenOption(body.path("max_tokens"), 0), tokenOption(body.path("max_completion_tokens"), 0));
        return Math.max(completions * minimum, (bytes + 3L) / 4 + completions * cap);
    }

    private static int tokenOption(JsonNode value, int fallback) {
        if (value.isMissingNode() || value.isNull()) {
            return fallback;
        }
        if (!value.isIntegralNumber() || value.bigIntegerValue().signum() <= 0) {
            throw new GatewayException(422, "INVALID_TOKEN_OPTIONS");
        }
        // No configured bucket can admit a value larger than Integer.MAX_VALUE.
        return value.canConvertToInt() ? value.intValue() : Integer.MAX_VALUE;
    }
}
