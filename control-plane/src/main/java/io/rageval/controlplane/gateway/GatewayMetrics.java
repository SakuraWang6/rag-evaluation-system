package io.rageval.controlplane.gateway;

import io.github.resilience4j.circuitbreaker.CircuitBreakerRegistry;
import io.micrometer.core.instrument.MeterRegistry;
import io.micrometer.core.instrument.Timer;
import io.rageval.controlplane.api.ModelCall;
import java.util.Set;
import java.util.UUID;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicInteger;
import org.springframework.context.ApplicationEventPublisher;
import org.springframework.stereotype.Component;

/** Logical calls include backoff. Metered tokens and attempts are counted only after the ledger commits. */
@Component
public class GatewayMetrics {
    private static final Set<String> THROTTLES = Set.of("LOCAL_CONCURRENCY", "LOCAL_THROTTLE", "UPSTREAM_429");
    private final MeterRegistry metrics;
    private final ApplicationEventPublisher events;
    private final AtomicInteger active = new AtomicInteger();

    public record Throttled(UUID jobId, long epoch) {}

    GatewayMetrics(MeterRegistry metrics, ApplicationEventPublisher events, CircuitBreakerRegistry breakers) {
        this.metrics = metrics;
        this.events = events;
        metrics.gauge("rag.gateway.active", active);
        breakers.getEventPublisher().onEntryAdded(entry ->
                entry.getAddedEntry().getEventPublisher().onStateTransition(event ->
                        metrics.counter("rag.gateway.breaker.transitions", "to",
                                event.getStateTransition().getToState().name()).increment()));
    }

    long start() {
        active.incrementAndGet();
        return System.nanoTime();
    }

    void stop(ModelCall call, long start, String result) {
        active.decrementAndGet();
        var route = route(call);
        metrics.counter("rag.gateway.calls", "route", route, "result", result).increment();
        Timer.builder("rag.gateway.latency").tag("route", route).publishPercentiles(0.5, 0.95, 0.99)
                .register(metrics).record(System.nanoTime() - start, TimeUnit.NANOSECONDS);
    }

    void attempt(ModelCall call, String outcome, Long input, Long output) {
        String route = route(call);
        String category = switch (outcome) {
            case "SUCCESS", "CACHE_HIT", "INDETERMINATE", "CIRCUIT_OPEN", "QUOTA_UNAVAILABLE" -> outcome;
            default -> THROTTLES.contains(outcome) ? "THROTTLED" : "REJECTED";
        };
        metrics.counter("rag.gateway.attempts", "route", route, "outcome", category).increment();
        if ("SUCCESS".equals(outcome)) {
            if (input != null) {
                metrics.counter("rag.gateway.tokens", "route", route, "direction", "input").increment(input);
            }
            if (output != null) {
                metrics.counter("rag.gateway.tokens", "route", route, "direction", "output").increment(output);
            }
            if (input == null && output == null) {
                metrics.counter("rag.gateway.missing.usage", "route", route).increment();
            }
        } else if ("CIRCUIT_OPEN".equals(outcome)) {
            metrics.counter("rag.gateway.breaker.rejections").increment();
        } else if (THROTTLES.contains(outcome) || "QUOTA_UNAVAILABLE".equals(outcome)) {
            metrics.counter("rag.gateway.quota.rejections", "cause", outcome).increment();
            if (THROTTLES.contains(outcome) && "DEV".equals(call.permit().studyMode())) {
                try {
                    events.publishEvent(new Throttled(call.permit().jobId(), call.permit().leaseEpoch()));
                } catch (RuntimeException failed) {
                    // A progress write must not turn a committed rejection into an ambiguous model outcome.
                    metrics.counter("rag.progress.write.errors").increment();
                }
            }
        }
    }

    private static String route(ModelCall call) {
        return switch (call.route()) {
            case "/v1/chat/completions" -> "chat";
            case "/v1/embeddings" -> "embedding";
            case "/v1/rerank" -> "rerank";
            default -> "other";
        };
    }
}
