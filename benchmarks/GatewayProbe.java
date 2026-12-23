import com.fasterxml.jackson.databind.ObjectMapper;
import io.github.resilience4j.circuitbreaker.CircuitBreaker;
import io.github.resilience4j.circuitbreaker.CircuitBreakerRegistry;
import io.rageval.controlplane.ControlPlaneApplication;
import io.rageval.controlplane.security.ExecutionPermit;
import io.rageval.controlplane.security.ExecutionTokens;
import io.rageval.controlplane.security.InMemoryPermitRegistry;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.time.Duration;
import java.time.Instant;
import java.util.ArrayList;
import java.util.Collections;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.UUID;
import java.util.concurrent.CopyOnWriteArrayList;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import org.springframework.boot.SpringApplication;
import org.springframework.context.ConfigurableApplicationContext;
import org.springframework.jdbc.core.JdbcTemplate;

/** Disposable gateway microbenchmark. No endpoints or signing code are added to the demo. */
public class GatewayProbe {
    private final ConfigurableApplicationContext context;
    private final URI url;
    private final HttpClient client = HttpClient.newBuilder().version(HttpClient.Version.HTTP_1_1).build();
    private final List<String> transitions = new CopyOnWriteArrayList<>();
    private final CircuitBreaker breaker;
    private record Reading(int code, long micros) {}

    GatewayProbe(ConfigurableApplicationContext context) {
        this.context = context;
        url = URI.create("http://127.0.0.1:" + context.getEnvironment().getRequiredProperty("local.server.port")
                + "/v1/chat/completions");
        breaker = context.getBean(CircuitBreakerRegistry.class).circuitBreaker("mock:faults");
        breaker.getEventPublisher().onStateTransition(e -> transitions.add(e.getStateTransition().getToState().name()));
    }

    static void check(boolean valid, String reason) {
        if (!valid) throw new IllegalStateException(reason);
    }

    Reading post(UUID group, String model, String mode) throws Exception {
        var id = UUID.randomUUID();
        var permit = new ExecutionPermit("MODEL_CALL", group, id, "synthetic", UUID.randomUUID(), "dev",
                UUID.randomUUID(), null, "sha256:" + "1".repeat(64), 1, "query", "DEV", "STANDARD",
                Set.of("mock/" + model + "@r1"), "bench-" + group, "DISABLED", Instant.now().plusSeconds(120));
        var registry = context.getBean(InMemoryPermitRegistry.class);
        registry.activate(permit);
        try {
            String token = context.getBean(ExecutionTokens.class).issue(permit);
            String body = """
                    {"model":"%s","messages":[{"role":"user","content":"%s"}]}
                    """.formatted(model, mode);
            var request = HttpRequest.newBuilder(url).timeout(Duration.ofSeconds(20))
                    .header("Content-Type", "application/json").header("Authorization", "Bearer " + token)
                    .POST(HttpRequest.BodyPublishers.ofString(body)).build();
            long start = System.nanoTime();
            var response = client.send(request, HttpResponse.BodyHandlers.discarding());
            return new Reading(response.statusCode(), (System.nanoTime() - start) / 1000);
        } finally {
            registry.revoke(id);
        }
    }

    Map<String, Object> summary(UUID group, List<Reading> readings) {
        var db = context.getBean(JdbcTemplate.class);
        var outcomes = new HashMap<String, Integer>();
        db.query("SELECT outcome, count(*) FROM llm_usage_ledger WHERE registration_id=? GROUP BY outcome",
                rs -> { outcomes.put(rs.getString(1), rs.getInt(2)); }, group);
        int count = readings.size();
        int attempts = outcomes.values().stream().mapToInt(Integer::intValue).sum();
        var samples = readings.stream().map(Reading::micros).sorted().toList();
        var codes = new HashMap<Integer, Integer>();
        readings.forEach(r -> codes.merge(r.code, 1, Integer::sum));
        return Map.of("calls", count, "attempts", attempts, "retries", attempts - count,
                "http", codes, "ledger", outcomes, "p99_ms", samples.get((int)Math.ceil(0.99 * count) - 1) / 1000.0);
    }

    Map<String, Object> quota() throws Exception {
        // Measure both the initial admission and subsequent token refills during backoff.
        var group = UUID.randomUUID();
        var readings = new ArrayList<Reading>();
        var bursts = new ArrayList<Map<String, Object>>();
        var db = context.getBean(JdbcTemplate.class);
        int sent = 0;
        for (int round = 0; round < 5; round++) {
            Thread.sleep(1100); // full two-request bucket
            long start = System.nanoTime();
            var pending = new ArrayList<Future<Reading>>();
            try (var pool = Executors.newVirtualThreadPerTaskExecutor()) {
                for (int i = 0; i < 24; i++) pending.add(pool.submit(() -> post(group, "quota", "ok")));
                for (var task : pending) {
                    var result = task.get();
                    check(result.code == 200 || result.code == 429, "Unexpected local throttle status " + result.code);
                    readings.add(result);
                }
            }
            long millis = (System.nanoTime() - start) / 1_000_000;
            int total = (int) readings.stream().filter(r -> r.code == 200).count();
            int ceiling = 2 + (int)(millis / 500);
            check(total - sent >= 2 && total - sent <= ceiling, "RPS token bucket violated");
            int first = db.queryForObject("""
                    SELECT count(*) FROM llm_usage_ledger WHERE registration_id=?
                    AND attempt_no=1 AND outcome='SUCCESS'
                    """, Integer.class, group);
            bursts.add(Map.of("ms", millis, "accepted", total - sent, "ceiling", ceiling,
                    "initial_accepted_cumulative", first));
            sent = total;
        }
        var result = new HashMap<>(summary(group, readings));
        result.put("bursts", bursts);
        return result;
    }

    void awaitState(CircuitBreaker.State expected) throws Exception {
        long deadline = System.nanoTime() + Duration.ofSeconds(10).toNanos();
        while (breaker.getState() != expected && System.nanoTime() < deadline) Thread.sleep(10);
        check(breaker.getState() == expected, "Missing breaker state " + expected);
    }

    Map<String, Object> run() throws Exception {
        for (int i = 0; i < 12; i++) check(post(UUID.randomUUID(), "faults", "ok").code == 200, "Warmup failed");
        var limits = quota();
        var retryGroup = UUID.randomUUID();
        var retry = new ArrayList<Reading>();
        for (int i = 0; i < 100; i++) {
            var result = post(retryGroup, "faults", "429");
            check(result.code == 200, "429 retry failed " + result.code);
            retry.add(result);
        }
        var spikeGroup = UUID.randomUUID();
        var spikes = new ArrayList<Reading>();
        for (int i = 0; i < 3; i++) {
            // Fill the ten-call closed window with successes before each new fault burst.
            for (int j = 0; j < 10; j++) check(post(UUID.randomUUID(), "faults", "ok").code == 200, "Reset failed");
            for (int j = 0; j < 5; j++) {
                var result = post(spikeGroup, "faults", "504");
                check(result.code == 504, "Expected 504, got " + result.code);
                spikes.add(result);
            }
            awaitState(CircuitBreaker.State.OPEN);
            var rejected = post(spikeGroup, "faults", "ok");
            check(rejected.code == 503, "Circuit did not reject");
            spikes.add(rejected);
            awaitState(CircuitBreaker.State.HALF_OPEN);
            for (int j = 0; j < 2; j++) {
                var probe = post(spikeGroup, "faults", "ok");
                check(probe.code == 200, "Probe failed");
                spikes.add(probe);
            }
            awaitState(CircuitBreaker.State.CLOSED);
        }
        check(transitions.equals(Collections.nCopies(3, List.of("OPEN", "HALF_OPEN", "CLOSED"))
                .stream().flatMap(List::stream).toList()), "Unexpected transitions " + transitions);
        return Map.of("quota", limits, "burst_429", summary(retryGroup, retry),
                "spike_504", summary(spikeGroup, spikes), "breaker", transitions, "jdk", Runtime.version().toString());
    }

    public static void main(String[] args) throws Exception {
        try (var app = SpringApplication.run(ControlPlaneApplication.class, args)) {
            System.out.println("BENCH_JSON " + new ObjectMapper().writeValueAsString(new GatewayProbe(app).run()));
        }
    }
}
