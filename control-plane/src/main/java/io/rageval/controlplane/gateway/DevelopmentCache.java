package io.rageval.controlplane.gateway;

import com.fasterxml.jackson.core.JsonProcessingException;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import io.rageval.controlplane.api.ModelCall;
import io.rageval.controlplane.config.GatewayProperties;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.HexFormat;
import org.springframework.dao.DataAccessException;
import org.springframework.data.redis.core.StringRedisTemplate;
import org.springframework.stereotype.Component;

@Component
final class DevelopmentCache {
    private final StringRedisTemplate redis;
    private final ObjectMapper mapper;
    private final GatewayProperties settings;

    DevelopmentCache(StringRedisTemplate redis, ObjectMapper mapper, GatewayProperties settings) {
        this.redis = redis;
        this.mapper = mapper;
        this.settings = settings;
    }

    String key(ModelCall call, byte[] canonicalRequest) {
        var permit = call.permit();
        if (!"DEV".equals(permit.studyMode()) || !"OPT_IN_ENABLED".equals(permit.cachePolicy())
                || "FORMAL_LATENCY".equals(permit.protocol()) || !deterministic(call)) {
            return null;
        }
        var binding = call.binding();
        var scope = mapper.createArrayNode()
                .add(binding.provider()).add(binding.model()).add(binding.revision())
                .add(permit.purpose()).add(permit.authScope()).add(call.route());
        if (binding.dimensions() != null) {
            scope.add(binding.dimensions().intValue());
        }
        try {
            var digest = MessageDigest.getInstance("SHA-256");
            digest.update(CanonicalJson.bytes(scope));
            return "gateway:cache:" + HexFormat.of().formatHex(digest.digest(canonicalRequest));
        } catch (NoSuchAlgorithmException unavailable) {
            throw new IllegalStateException(unavailable);
        }
    }

    private static boolean deterministic(ModelCall call) {
        JsonNode body = call.body();
        if (body.path("stream").asBoolean()) {
            return false;
        }
        return switch (call.route()) {
            case "/v1/embeddings", "/v1/rerank" -> true;
            case "/v1/chat/completions" -> body.path("temperature").isNumber()
                    && body.path("temperature").decimalValue().signum() == 0
                    && body.path("seed").isIntegralNumber();
            default -> false;
        };
    }

    JsonNode get(String key) {
        if (key == null || Thread.currentThread().isInterrupted()) {
            return null;
        }
        try {
            String value = redis.opsForValue().get(key);
            if (value != null) {
                JsonNode node = mapper.readTree(value);
                if (node.isObject() && !node.has("error")) {
                    return node;
                }
            }
        } catch (DataAccessException | JsonProcessingException unavailable) {
            // A miss still has to pass the mandatory quota check.
        }
        return null;
    }

    void put(String key, JsonNode response) {
        if (key == null || Thread.currentThread().isInterrupted()) {
            return;
        }
        try {
            redis.opsForValue().set(key, mapper.writeValueAsString(response), settings.cacheTtl());
        } catch (DataAccessException | JsonProcessingException unavailable) {
            // The inference already succeeded. A cache write must never trigger a replay.
        }
    }
}
