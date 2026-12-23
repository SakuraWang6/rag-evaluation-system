package io.rageval.controlplane.jobs;

import io.rageval.controlplane.api.GatewayException;
import jakarta.annotation.PreDestroy;
import java.io.IOException;
import java.util.UUID;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Semaphore;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.slf4j.MDC;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.scheduling.annotation.EnableScheduling;
import org.springframework.scheduling.annotation.Scheduled;
import org.springframework.stereotype.Component;

/** PostgreSQL arbitrates replicas. A local slot stays occupied through the entire active lease. */
@Component
public class JobDispatcher {
    private static final Logger LOG = LoggerFactory.getLogger(JobDispatcher.class);
    private final String owner = UUID.randomUUID().toString();
    private final ExecutorService workers = Executors.newVirtualThreadPerTaskExecutor();
    private final JobService jobs;
    private final PythonClient engine;
    private final TerminalStops stops;
    private final Semaphore slots;
    private final int limit;

    JobDispatcher(JobService jobs, PythonClient engine, TerminalStops stops, @Value("${jobs.max-active:2}") int limit) {
        if (limit < 1) {
            throw new IllegalArgumentException("jobs.max-active must be positive");
        }
        this.jobs = jobs;
        this.engine = engine;
        this.stops = stops;
        this.limit = limit;
        this.slots = new Semaphore(limit);
    }

    public void tick() {
        for (Lease expired : jobs.sweep()) {
            workers.execute(() -> stop(expired));
        }
        stops.drain(workers);
        // A fast rejection must not reclaim the same job in a tight loop.
        for (int i = 0; i < limit && slots.tryAcquire(); i++) {
            boolean submitted = false;
            try {
                var next = jobs.claim(owner, limit);
                if (next.isEmpty()) {
                    return;
                }
                workers.execute(() -> dispatch(next.get()));
                submitted = true;
            } finally {
                if (!submitted) {
                    slots.release();
                }
            }
        }
    }

    private void dispatch(Lease lease) {
        try (var ignored = MDC.putCloseable("trace_id", lease.traceId())) {
            if (!jobs.active(lease)) {
                return;
            }
            String runId = engine.accept(lease);
            jobs.bind(lease, runId);
            while (jobs.active(lease)) {
                Thread.sleep(250);
            }
            stops.drain(workers);
        } catch (GatewayException refused) {
            jobs.reject(lease, refused.code());
            stop(lease);
        } catch (IOException unavailable) {
            jobs.interrupt(lease, "ENGINE_UNREACHABLE");
            stop(lease);
        } catch (InterruptedException shuttingDown) {
            Thread.currentThread().interrupt();
            // Lease expiry and live Python heartbeats arbitrate takeover across JVM restarts.
        } finally {
            slots.release();
        }
    }

    private void stop(Lease lease) {
        try {
            engine.stop(lease, null);
        } catch (IOException | GatewayException failure) {
            // A missed stop cannot revive a fenced lease. Never log the remote body or token.
            LOG.warn("Engine stop unconfirmed trace_id={}", lease.traceId());
        }
    }

    @PreDestroy
    void shutdown() {
        workers.shutdownNow();
    }
}

@Component
@EnableScheduling
@ConditionalOnProperty(name = "jobs.dispatch-enabled", havingValue = "true")
class QueuePoller {
    private final JobDispatcher dispatcher;

    QueuePoller(JobDispatcher dispatcher, ServiceTokens tokens) {
        tokens.requireConfigured();
        this.dispatcher = dispatcher;
    }

    @Scheduled(fixedDelayString = "${jobs.poll-ms:1000}")
    void poll() {
        dispatcher.tick();
    }
}
