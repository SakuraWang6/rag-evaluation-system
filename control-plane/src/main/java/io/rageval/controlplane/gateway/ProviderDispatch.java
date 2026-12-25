package io.rageval.controlplane.gateway;

import com.fasterxml.jackson.databind.JsonNode;
import io.github.resilience4j.circuitbreaker.CircuitBreaker;
import io.github.resilience4j.circuitbreaker.CircuitBreakerRegistry;
import io.rageval.controlplane.api.GatewayException;
import io.rageval.controlplane.api.ModelCall;
import io.rageval.controlplane.config.GatewayProperties;
import io.rageval.controlplane.transport.BeforeDispatchException;
import io.rageval.controlplane.transport.UpstreamClient;
import io.rageval.controlplane.transport.UpstreamResponse;
import java.io.IOException;
import java.io.InterruptedIOException;
import java.time.Duration;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.ConcurrentMap;
import java.util.concurrent.Semaphore;
import java.util.concurrent.TimeUnit;
import org.springframework.stereotype.Component;

/** Admit at most one upstream exchange. Only the ledger-owning caller can retry. */
@Component
final class ProviderDispatch {
    private final ConcurrentMap<String, Semaphore> slots = new ConcurrentHashMap<>();
    private final CircuitBreakerRegistry breakers;
    private final ProviderQuota quota;
    private final UpstreamClient client;
    private final GatewayProperties settings;

    ProviderDispatch(CircuitBreakerRegistry breakers, ProviderQuota quota,
                     UpstreamClient client, GatewayProperties settings) {
        this.breakers = breakers;
        this.quota = quota;
        this.client = client;
        this.settings = settings;
    }

    JsonNode send(ModelCall call, int requestBytes, long deadline) {
        var model = call.binding();
        String key = model.provider() + ":" + model.model();
        Semaphore limit = slots.computeIfAbsent(key, ignored -> new Semaphore(model.concurrency()));
        if (!limit.tryAcquire()) {
            throw new GatewayException(429, "LOCAL_CONCURRENCY", true, false, settings.initialBackoff());
        }
        try {
            CircuitBreaker breaker = breakers.circuitBreaker(key);
            if (!breaker.tryAcquirePermission()) {
                throw new GatewayException(503, "CIRCUIT_OPEN");
            }
            Duration remaining;
            try {
                quota.acquire(key, call, requestBytes);
                remaining = Duration.ofNanos(deadline - System.nanoTime());
                if (!remaining.isPositive() || Thread.currentThread().isInterrupted()) {
                    throw new GatewayException(503, "DISPATCH_CANCELLED");
                }
            } catch (RuntimeException localRejection) {
                // In HALF_OPEN these permissions are scarce. A local rejection is no probe.
                breaker.releasePermission();
                throw localRejection;
            }
            return exchange(call, remaining, breaker);
        } finally {
            limit.release();
        }
    }

    private JsonNode exchange(ModelCall call, Duration remaining, CircuitBreaker breaker) {
        long started = System.nanoTime();
        try {
            JsonNode response = interpret(call, request(call, remaining));
            breaker.onSuccess(System.nanoTime() - started, TimeUnit.NANOSECONDS);
            return response;
        } catch (GatewayException failure) {
            if (failure.status() == 429) {
                breaker.releasePermission();
            } else {
                // Only sanitized codes reach breaker events and metrics.
                breaker.onError(System.nanoTime() - started, TimeUnit.NANOSECONDS, failure);
            }
            throw failure;
        }
    }

    private UpstreamResponse request(ModelCall call, Duration remaining) {
        try {
            UpstreamResponse response = client.send(call, remaining);
            if (Thread.currentThread().isInterrupted()) {
                throw new InterruptedException();
            }
            return response;
        } catch (BeforeDispatchException unreachable) {
            throw new GatewayException(503, "CONNECT_FAILED", true, false, null);
        } catch (InterruptedIOException timeout) {
            throw indeterminate(504);
        } catch (InterruptedException interrupted) {
            Thread.currentThread().interrupt();
            throw indeterminate(502);
        } catch (IOException | RuntimeException unknown) {
            throw indeterminate(502);
        }
    }

    private static JsonNode interpret(ModelCall call, UpstreamResponse response) {
        int status = response.status();
        JsonNode body = response.body();
        if (status >= 200 && status < 300 && body != null && body.isObject() && !body.has("error")) {
            var binding = call.binding();
            if (body.has("model") && !binding.model().equals(body.get("model").textValue())
                    && !binding.revision().equals(body.get("model").textValue())) {
                throw indeterminate(502);
            }
            if (body.has("model_revision") && !binding.revision().equals(body.get("model_revision").textValue())) {
                throw indeterminate(502);
            }
            if ("/v1/embeddings".equals(call.route())) {
                if (binding.dimensions() == null || !body.hasNonNull("model")) {
                    throw indeterminate(502);
                }
                validateEmbeddings(call.body().path("input"), body.path("data"), binding.dimensions());
            }
            return body;
        }
        if (response.rejectedBeforeExecution()) {
            if (status == 429 || status == 502 || status == 503) {
                throw new GatewayException(status == 429 ? 429 : 503, "UPSTREAM_" + status,
                        true, false, response.retryAfter());
            }
            throw new GatewayException(502, "UPSTREAM_REJECTED");
        }
        // A status by itself cannot prove whether inference ran.
        throw indeterminate(status == 504 ? 504 : 502);
    }

    // A malformed response may still have consumed a model call. Fail before
    // writing SUCCESS or caching any bytes. Never retry a dispatched batch.
    private static void validateEmbeddings(JsonNode input, JsonNode rows, int size) {
        int expected = input.isArray() && !input.path(0).isIntegralNumber() ? input.size() : 1;
        if (!rows.isArray() || rows.isEmpty() || rows.size() != expected) {
            throw indeterminate(502);
        }
        int index = 0;
        for (var row : rows) {
            var vector = row.path("embedding");
            if (!row.path("index").isInt() || row.get("index").intValue() != index++
                    || !vector.isArray() || vector.size() != size) {
                throw indeterminate(502);
            }
            for (var value : vector) {
                if (!value.isNumber() || !Double.isFinite(value.doubleValue())) {
                    throw indeterminate(502);
                }
            }
        }
    }

    private static GatewayException indeterminate(int status) {
        return new GatewayException(status, "INDETERMINATE", false, true, null);
    }
}
