package io.rageval.controlplane;

import static org.assertj.core.api.Assertions.assertThat;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import io.github.resilience4j.circuitbreaker.CircuitBreaker;
import io.github.resilience4j.circuitbreaker.CircuitBreakerRegistry;
import io.rageval.controlplane.security.ExecutionPermit;
import io.rageval.controlplane.security.ExecutionTokens;
import io.rageval.controlplane.security.InMemoryPermitRegistry;
import java.io.IOException;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpHeaders;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.time.Duration;
import java.time.Instant;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.UUID;
import java.util.concurrent.CopyOnWriteArrayList;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.function.BiFunction;
import java.util.function.IntFunction;
import okhttp3.mockwebserver.Dispatcher;
import okhttp3.mockwebserver.MockResponse;
import okhttp3.mockwebserver.MockWebServer;
import okhttp3.mockwebserver.RecordedRequest;
import org.junit.jupiter.api.BeforeEach;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.boot.test.web.server.LocalServerPort;
import org.springframework.context.annotation.Import;
import org.springframework.data.redis.core.StringRedisTemplate;
import org.springframework.jdbc.core.JdbcTemplate;

@SpringBootTest(webEnvironment = SpringBootTest.WebEnvironment.RANDOM_PORT)
@Import(GatewayTestInfrastructure.class)
public abstract class GatewayTestSupport {
    protected static final String CHAT = "/v1/chat/completions";
    protected static final String EMBEDDINGS = "/v1/embeddings";
    protected static final String RERANK = "/v1/rerank";
    protected static final String KEY = "mock-provider-key-only";
    protected static final String OTHER_KEY = "another-provider-key-only";
    protected static final String REQUEST = """
            {"model":"test-chat","messages":[{"role":"user","content":"private-prompt"}],"temperature":0,"seed":73}
            """;
    protected static final String ANSWER = """
            {"choices":[{"message":{"content":"private-answer"},"finish_reason":"stop"}],"usage":{"prompt_tokens":21,"completion_tokens":5}}
            """;
    protected static final String EMBEDDING_REQUEST = """
            {"model":"test-embed","input":"private-prompt"}
            """;
    protected static final String EMBEDDING_ANSWER = """
            {"model":"test-embed","data":[{"index":0,"embedding":[%s]}],
            "usage":{"prompt_tokens":21,"completion_tokens":0}}
            """.formatted("0.5,".repeat(1535) + "0.5");

    @Autowired protected JdbcTemplate jdbc;
    @Autowired protected StringRedisTemplate redis;
    @Autowired protected ExecutionTokens tokens;
    @Autowired protected InMemoryPermitRegistry permits;
    @Autowired protected CircuitBreakerRegistry breakers;
    @Autowired protected MockWebServer server;
    @Autowired protected ObjectMapper mapper;
    @Autowired TestSocketFactory sockets;
    @LocalServerPort private int port;

    protected final List<RecordedRequest> requests = new CopyOnWriteArrayList<>();
    private static final HttpClient CLIENT = HttpClient.newBuilder().version(HttpClient.Version.HTTP_1_1).build();

    @BeforeEach
    protected void resetGateway() {
        jdbc.execute("TRUNCATE llm_usage_ledger, gateway_permit_audit, gateway_call_keys");
        try (var connection = redis.getConnectionFactory().getConnection()) {
            connection.serverCommands().flushDb();
        }
        breakers.getAllCircuitBreakers().forEach(CircuitBreaker::reset);
        sockets.reset();
        respondWith(i -> success());
    }

    protected static ExecutionPermit queryPermit() {
        return queryPermit("DEV", "STANDARD", "DISABLED", "scope-a");
    }

    protected static ExecutionPermit queryPermit(String mode, String protocol, String cachePolicy, String scope) {
        return new ExecutionPermit("MODEL_CALL", UUID.randomUUID(), UUID.randomUUID(), "run-173",
                UUID.randomUUID(), "case-205", UUID.randomUUID(), null, "sha256:" + "a".repeat(64),
                1L, "query", mode, protocol,
                Set.of("mock/test-chat@r1", "mock/rps@r1", "mock/tpm@r1", "mock/slow@r1",
                        "mock/shared@r1", "another/shared@r1", "mock/test-embed@r1"),
                scope, cachePolicy, Instant.now().plusSeconds(180));
    }

    protected String activate(ExecutionPermit permit) {
        permits.activate(permit);
        return tokens.issue(permit);
    }

    protected static MockResponse success() {
        return new MockResponse().setBody(ANSWER);
    }

    protected static MockResponse embeddingSuccess() {
        return new MockResponse().setBody(EMBEDDING_ANSWER);
    }

    protected void respondWith(IntFunction<MockResponse> script) {
        respondToRequest((index, request) -> script.apply(index));
    }

    protected void respondToRequest(BiFunction<Integer, RecordedRequest, MockResponse> script) {
        AtomicInteger invocation = new AtomicInteger();
        server.setDispatcher(new Dispatcher() {
            @Override
            public MockResponse dispatch(RecordedRequest request) {
                requests.add(request);
                return script.apply(invocation.incrementAndGet(), request)
                        .setHeader("Content-Type", "application/json")
                        .setHeader("Connection", "close");
            }
        });
    }

    protected record Exchange(int status, HttpHeaders headers, JsonNode body, Duration elapsed) {
        public String header(String name) {
            return headers.firstValue(name).orElseThrow();
        }

        public void assertError(int expectedStatus, boolean indeterminate) {
            assertThat(status).as(body.toString()).isEqualTo(expectedStatus);
            assertThat(body.required("code").asText()).isNotBlank();
            assertThat(body.required("message").asText()).isNotBlank();
            assertThat(body.required("indeterminate").booleanValue()).isEqualTo(indeterminate);
            assertThat(body.required("retryable").isBoolean()).isTrue();
            if (indeterminate) {
                assertThat(body.required("retryable").booleanValue()).isFalse();
            }
            assertThat(body.required("trace_id").asText()).isEqualTo(header("X-Trace-Id"));
            assertThat(body.required("call_id").asText()).isEqualTo(header("X-Call-Id"));
            assertThat(body.toString() + headers).doesNotContain(KEY, "private-prompt", "private-answer", "private-gold");
        }
    }

    protected Exchange post(String token, String path, String body) throws IOException, InterruptedException {
        return post(token, path, body, Map.of());
    }

    protected Exchange post(String token, String path, String body, Map<String, String> headers)
            throws IOException, InterruptedException {
        var request = HttpRequest.newBuilder(URI.create("http://localhost:" + port + path))
                .timeout(Duration.ofSeconds(10))
                .header("Content-Type", "application/json")
                .POST(HttpRequest.BodyPublishers.ofString(body));
        if (token != null) {
            request.header("Authorization", "Bearer " + token);
        }
        headers.forEach(request::header);
        long start = System.nanoTime();
        var reply = CLIENT.send(request.build(), HttpResponse.BodyHandlers.ofString());
        return new Exchange(reply.statusCode(), reply.headers(), mapper.readTree(reply.body()),
                Duration.ofNanos(System.nanoTime() - start));
    }

    protected List<Map<String, Object>> rows() {
        return jdbc.queryForList("SELECT * FROM llm_usage_ledger ORDER BY created_at, attempt_no");
    }
}
