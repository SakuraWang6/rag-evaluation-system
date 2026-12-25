package io.rageval.controlplane;

import java.io.IOException;
import java.net.InetAddress;
import java.util.Optional;
import okhttp3.mockwebserver.MockWebServer;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.boot.test.context.TestConfiguration;
import org.springframework.boot.testcontainers.service.connection.ServiceConnection;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Primary;
import org.springframework.test.context.DynamicPropertyRegistrar;
import org.springframework.test.context.DynamicPropertyRegistry;
import org.testcontainers.containers.GenericContainer;
import org.testcontainers.containers.PostgreSQLContainer;

@TestConfiguration(proxyBeanMethods = false)
class GatewayTestInfrastructure {
    @Bean
    @ServiceConnection
    PostgreSQLContainer<?> postgres(@Value("${test.count-statements:false}") boolean countStatements) {
        var db = new PostgreSQLContainer<>("postgres:18-alpine");
        if (countStatements) {
            db.withCommand("postgres", "-c", "fsync=off", "-c", "shared_preload_libraries=pg_stat_statements");
        }
        return db;
    }

    @Bean
    @ServiceConnection(name = "redis")
    GenericContainer<?> redisContainer() {
        return new GenericContainer<>("redis:8-alpine").withExposedPorts(6379);
    }

    @Bean
    MockWebServer upstream() throws IOException {
        var server = new MockWebServer();
        // Keep failed-connect tests on one address even on dual-stack hosts.
        server.start(InetAddress.getByName("127.0.0.1"), 0);
        return server;
    }

    @Bean
    @Primary
    TestSocketFactory testSocketFactory() {
        return new TestSocketFactory();
    }

    @Bean
    DynamicPropertyRegistrar testSettings(MockWebServer server, Optional<NativeEmbedding> embedding) {
        boolean localBge = embedding.filter(NativeEmbedding::local).isPresent();
        return properties -> {
            String baseUrl = "http://127.0.0.1:" + server.getPort() + "/v1";
            properties.add("gateway.providers.mock.base-url", () -> baseUrl);
            properties.add("gateway.providers.mock.api-key", () -> GatewayTestSupport.KEY);
            properties.add("gateway.providers.another.base-url", () -> baseUrl);
            properties.add("gateway.providers.another.api-key", () -> GatewayTestSupport.OTHER_KEY);
            properties.add("gateway.hmac-secret", () -> "isolated-test-signing-key-" + "x".repeat(32));
            properties.add("gateway.max-attempts", () -> 3);
            properties.add("gateway.initial-backoff", () -> "40ms");
            properties.add("gateway.max-backoff", () -> "100ms");
            properties.add("gateway.call-timeout", () -> localBge ? "30s" : "3500ms");
            properties.add("gateway.connect-timeout", () -> "500ms");
            properties.add("gateway.read-timeout", () -> localBge ? "20s" : "900ms");
            properties.add("gateway.cache-ttl", () -> "1m");
            model(properties, 0, "mock", "test-chat", 100, 600_000);
            model(properties, 1, "mock", "rps", 1, 600_000);
            model(properties, 2, "mock", "tpm", 100, 197);
            model(properties, 3, "mock", "slow", 100, 100);
            model(properties, 4, "mock", "shared", 100, 100);
            model(properties, 5, "another", "shared", 100, 100);
            model(properties, 6, "mock", "test-embed", 100, 600_000);
            model(properties, 7, "another", "test-embed", 100, 600_000);
            model(properties, 8, "mock", "test-embed-1024", 100, 600_000);
            embedding.ifPresent(route -> route.register(properties, 9));
            String breaker = "resilience4j.circuitbreaker.configs.default.";
            properties.add(breaker + "minimum-number-of-calls", () -> 3);
            properties.add(breaker + "sliding-window-size", () -> 3);
            properties.add(breaker + "failure-rate-threshold", () -> 100);
            properties.add(breaker + "permitted-number-of-calls-in-half-open-state", () -> 1);
            properties.add(breaker + "wait-duration-in-open-state", () -> "1s");
            properties.add(breaker + "automatic-transition-from-open-to-half-open-enabled", () -> true);
        };
    }

    private static void model(DynamicPropertyRegistry properties, int index, String provider, String name,
                              int rps, int tpm) {
        String prefix = "gateway.models[" + index + "].";
        properties.add(prefix + "provider", () -> provider);
        properties.add(prefix + "model", () -> name);
        properties.add(prefix + "revision", () -> "r1");
        if ("test-embed-1024".equals(name) || "test-embed".equals(name)) {
            properties.add(prefix + "routes[0]", () -> GatewayTestSupport.EMBEDDINGS);
            properties.add(prefix + "dimensions", () -> "test-embed-1024".equals(name) ? 1024 : 1536);
        } else {
            properties.add(prefix + "routes[0]", () -> GatewayTestSupport.CHAT);
            properties.add(prefix + "routes[1]", () -> GatewayTestSupport.RERANK);
        }
        properties.add(prefix + "rps", () -> rps);
        properties.add(prefix + "tpm", () -> tpm);
        properties.add(prefix + "minimum-tokens", () -> 100);
        properties.add(prefix + "concurrency", () -> 1);
    }
}
