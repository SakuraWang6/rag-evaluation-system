package io.rageval.controlplane.gateway;

import com.fasterxml.jackson.databind.JsonNode;
import io.rageval.controlplane.api.GatewayException;
import io.rageval.controlplane.api.ModelCall;
import io.rageval.controlplane.config.GatewayProperties;
import io.rageval.controlplane.ledger.UsageLedger;
import io.rageval.controlplane.security.ExecutionPermitVerifier;
import java.time.Duration;
import java.util.UUID;
import java.util.concurrent.ThreadLocalRandom;
import java.util.concurrent.TimeUnit;
import org.springframework.dao.DataAccessException;
import org.springframework.stereotype.Service;
import org.springframework.transaction.TransactionException;

@Service
public class GatewayService {
    private final GatewayProperties settings;
    private final UsageLedger ledger;
    private final ExecutionPermitVerifier permits;
    private final DevelopmentCache cache;
    private final ProviderDispatch dispatch;
    private final GatewayMetrics metrics;

    public GatewayService(GatewayProperties settings, UsageLedger ledger, ExecutionPermitVerifier permits,
                          DevelopmentCache cache, ProviderDispatch dispatch, GatewayMetrics metrics) {
        this.metrics = metrics;
        this.settings = settings;
        this.ledger = ledger;
        this.permits = permits;
        this.cache = cache;
        this.dispatch = dispatch;
    }

    /** A duplicate returns only the original resource reference, never a persisted response. */
    public record Result(UUID callId, JsonNode body) {
        @Override
        public String toString() {
            return "Result[callId=" + callId + "]";
        }
    }

    /** The controller has verified the original grant and model. Recheck after each wait. */
    public Result execute(ModelCall call, String idempotencyKey) {
        long start = metrics.start();
        String outcome = "failure";
        try {
            var result = invoke(call, idempotencyKey);
            outcome = result.body() == null ? "duplicate" : "success";
            return result;
        } finally {
            metrics.stop(call, start, outcome);
        }
    }

    private Result invoke(ModelCall call, String idempotencyKey) {
        long deadline = System.nanoTime() + settings.callTimeout().toNanos();
        byte[] request = CanonicalJson.bytes(call.body());
        String cacheKey = cache.key(call, request);
        UUID original = ledger.start(call, idempotencyKey, request);
        if (!original.equals(call.callId())) {
            return new Result(original, null);
        }
        for (int attempt = 1; ; attempt++) {
            if (attempt > 1) {
                permits.verify(call.permit());
                ledger.begin(call, attempt);
            }
            long started = System.nanoTime();
            if (attempt == 1) {
                JsonNode cached = cache.get(cacheKey);
                if (cached != null) {
                    finish(call, attempt, started, "CACHE_HIT", null);
                    return new Result(original, cached);
                }
            }
            JsonNode response;
            try {
                response = dispatch.send(call, request.length, deadline);
            } catch (GatewayException failure) {
                finish(call, attempt, started, failure.code(), null);
                if (!failure.retryable() || failure.indeterminate() || attempt >= settings.maxAttempts()
                        || !backoff(attempt, failure.retryAfter(), deadline)) {
                    throw failure;
                }
                continue;
            }
            finish(call, attempt, started, "SUCCESS", response.get("usage"));
            cache.put(cacheKey, response);
            return new Result(original, response);
        }
    }

    private void finish(ModelCall call, int attempt, long started, String outcome, JsonNode usage) {
        // The JDBC write must get a chance to commit even after a virtual-thread interrupt.
        Long input = tokens(usage, "prompt_tokens", "input_tokens");
        Long output = tokens(usage, "completion_tokens", "output_tokens");
        boolean interrupted = Thread.interrupted();
        try {
            ledger.finish(call.callId(), attempt, outcome, TimeUnit.NANOSECONDS.toMillis(System.nanoTime() - started),
                    input, output, outcome.equals("CACHE_HIT"));
        } catch (DataAccessException | TransactionException writeFailure) {
            // The committed pre-dispatch row remains indeterminate. Never enter backoff here.
            throw new GatewayException(502, "INDETERMINATE", false, true, null);
        } finally {
            if (interrupted) {
                Thread.currentThread().interrupt();
            }
        }
        metrics.attempt(call, outcome, input, output);
    }

    private static Long tokens(JsonNode usage, String primary, String alternate) {
        if (usage == null) {
            return null;
        }
        JsonNode value = usage.has(primary) ? usage.get(primary) : usage.path(alternate);
        return value.isIntegralNumber() && value.canConvertToLong() && value.longValue() >= 0
                ? value.longValue() : null;
    }

    private boolean backoff(int attempt, Duration retryAfter, long deadline) {
        long ceiling = Math.min(settings.initialBackoff().toNanos() << (attempt - 1), settings.maxBackoff().toNanos());
        Duration delay = Duration.ofNanos(ThreadLocalRandom.current().nextLong(ceiling / 2, ceiling + 1));
        if (retryAfter != null && retryAfter.compareTo(delay) > 0) {
            delay = retryAfter;
        }
        // A Retry-After beyond the deadline forbids sending early.
        if (delay.compareTo(Duration.ofNanos(deadline - System.nanoTime())) >= 0) {
            return false;
        }
        try {
            Thread.sleep(delay);
            return System.nanoTime() < deadline;
        } catch (InterruptedException interrupted) {
            Thread.currentThread().interrupt();
            return false;
        }
    }
}
