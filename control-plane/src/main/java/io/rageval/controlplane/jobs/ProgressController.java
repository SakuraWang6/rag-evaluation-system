package io.rageval.controlplane.jobs;

import static io.rageval.controlplane.jobs.Job.require;

import com.fasterxml.jackson.databind.node.ObjectNode;
import io.micrometer.core.instrument.MeterRegistry;
import io.rageval.controlplane.api.CorrelationFilter;
import io.rageval.controlplane.api.GatewayException;
import io.rageval.controlplane.jobs.ProgressStore.Snapshot;
import io.rageval.controlplane.jobs.ProgressStore.Target;
import jakarta.annotation.PreDestroy;
import jakarta.servlet.http.HttpServletRequest;
import java.io.IOException;
import java.util.Collections;
import java.util.UUID;
import java.util.concurrent.Executors;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Semaphore;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicBoolean;
import org.slf4j.MDC;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.http.MediaType;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RestController;
import org.springframework.web.servlet.mvc.method.annotation.SseEmitter;

@RestController
@RequestMapping("/api/v1")
@ConditionalOnProperty(name = "jobs.governance-enabled", havingValue = "true")
class ProgressController {
    private final GovernanceRequests requests;
    private final ProgressStore progress;
    private final ProgressSignals signals;
    private final ExecutorService workers = Executors.newVirtualThreadPerTaskExecutor();
    private final Semaphore capacity;
    private final MeterRegistry metrics;
    private final int window;
    private final long interval;
    private final long heartbeat;

    ProgressController(GovernanceRequests requests, ProgressStore progress, ProgressSignals signals,
                       MeterRegistry metrics, @Value("${jobs.progress-limit:128}") int limit,
                       @Value("${jobs.progress-window:512}") int window,
                       @Value("${jobs.progress-poll-ms:2000}") long interval,
                       @Value("${jobs.progress-heartbeat-ms:15000}") long heartbeat) {
        if (limit < 1 || window < 1 || window > 4096 || interval < 50 || heartbeat < 100) {
            throw new IllegalArgumentException("Invalid progress stream limits");
        }
        this.requests = requests;
        this.progress = progress;
        this.signals = signals;
        this.metrics = metrics;
        this.capacity = new Semaphore(limit);
        this.window = window;
        this.interval = interval;
        this.heartbeat = heartbeat;
        metrics.gauge("rag.progress.active", capacity, slots -> limit - slots.availablePermits());
    }

    private Target run(HttpServletRequest request, String runId) {
        require(runId.matches("[0-9a-f]{32}"), 422, "INVALID_ID");
        UUID job = Job.uuid(runId.replaceFirst("(.{8})(.{4})(.{4})(.{4})(.{12})", "$1-$2-$3-$4-$5"));
        return new Target(job, true, request.getParameter("disclosure_id"), request.getParameter("report_digest"));
    }

    @GetMapping("/runs/{runId}/progress")
    ObjectNode snapshot(HttpServletRequest request, @PathVariable String runId) {
        Target target = run(request, runId);
        return requests.run(request, "researcher", "run.progress", target.id(), null,
                (actor, id, replay) -> progress.read(target, actor, false).body());
    }

    @GetMapping("/runs/{runId}/events")
    ResponseEntity<SseEmitter> events(HttpServletRequest request, @PathVariable String runId) {
        return subscribe(request, run(request, runId));
    }

    @GetMapping("/studies/{id}/events")
    ResponseEntity<SseEmitter> study(HttpServletRequest request, @PathVariable UUID id) {
        return subscribe(request, new Target(id, false, null, null));
    }

    private ResponseEntity<SseEmitter> subscribe(HttpServletRequest request, Target target) {
        var session = new Session(target);
        requests.run(request, "researcher", target.action(), target.id(), null, (actor, id, replay) -> {
            var headers = Collections.list(request.getHeaders("Last-Event-ID"));
            require(headers.size() <= 1, 403, "INVALID_EVENT_CURSOR");
            String cursor = headers.isEmpty() ? request.getParameter("after") : headers.getFirst();
            session.actor = actor;
            session.opening = progress.read(target, actor, true);
            session.after = progress.verify(session.opening, cursor);
            return session.opening.body();
        });
        if (session.opening.terminal() && session.after == session.opening.seq()) {
            return ResponseEntity.noContent().build();
        }
        require(capacity.tryAcquire(), 429, "STREAM_LIMIT");
        try {
            session.start();
            return ResponseEntity.ok().contentType(MediaType.TEXT_EVENT_STREAM)
                    .header("X-Accel-Buffering", "no").body(session.emitter);
        } catch (RuntimeException unavailable) {
            capacity.release();
            throw unavailable;
        }
    }

    private final class Session implements Runnable {
        private final SseEmitter emitter = new SseEmitter(30 * 60_000L);
        private final Target target;
        private final String trace = CorrelationFilter.currentTrace();
        private final AtomicBoolean closed = new AtomicBoolean();
        private String actor;
        private Snapshot opening;
        private long after;
        private ProgressSignals.Watch watch;

        Session(Target target) {
            this.target = target;
        }

        void start() {
            watch = signals.subscribe(opening.dev() ? target.id() : null);
            emitter.onTimeout(this::close);
            emitter.onCompletion(this::close);
            emitter.onError(error -> close());
            try {
                workers.execute(this);
            } catch (RuntimeException stopped) {
                close();
                throw stopped;
            }
        }

        private void close() {
            closed.set(true);
            watch.close();
        }

        private Snapshot current() {
            Snapshot snapshot = progress.read(target, actor, true);
            require(opening.scope().equals(snapshot.scope()), 403, "PROGRESS_FORBIDDEN");
            return snapshot;
        }

        @Override
        public void run() {
            try (var ignored = MDC.putCloseable("trace_id", trace)) {
                try {
                    sendUpdates();
                } catch (GatewayException denied) {
                    requests.deny(actor, target.action(), target.id(), denied.code(),
                            ServiceTokens.digest(new byte[0]));
                } catch (InterruptedException stopping) {
                    Thread.currentThread().interrupt();
                } catch (IOException | IllegalStateException disconnected) {
                    // The container handles a closed client socket. Do not log payloads or reconnect URLs.
                } catch (RuntimeException unavailable) {
                    metrics.counter("rag.progress.read.errors").increment();
                }
            } finally {
                close();
                capacity.release();
                emitter.complete();
            }
        }

        private void sendUpdates() throws IOException, InterruptedException {
            long lastWrite = System.nanoTime();
            boolean first = true;
            while (!closed.get()) {
                var high = current();
                if (after != high.seq()) {
                    if (after >= 0 && high.seq() - after > window) {
                        send("reset", high);
                        return;
                    }
                    if (after < 0 || !high.dev()) {
                        send(high.terminal() ? "terminal" : "progress", high);
                    } else {
                        var events = progress.replay(target, high, after, window);
                        if (events.isEmpty() || events.size() > window || events.getLast().seq() != high.seq()
                                || events.stream().anyMatch(item -> !item.body().hasNonNull("status"))) {
                            send("reset", current());
                            return;
                        }
                        for (var event : events) {
                            if (closed.get()) {
                                return;
                            }
                            current(); // reauthorize each queued item immediately before writing
                            send(event.terminal() ? "terminal" : "progress", event);
                        }
                    }
                    lastWrite = System.nanoTime();
                } else if (first || TimeUnit.NANOSECONDS.toMillis(System.nanoTime() - lastWrite) >= heartbeat) {
                    emitter.send(SseEmitter.event().comment("heartbeat"));
                    lastWrite = System.nanoTime();
                }
                if (high.terminal()) {
                    return;
                }
                first = false;
                watch.await(Math.min(interval, heartbeat));
            }
        }

        private void send(String name, Snapshot item) throws IOException {
            emitter.send(SseEmitter.event().id(item.body().required("cursor").asText()).name(name)
                    .data(item.body(), MediaType.APPLICATION_JSON));
            after = item.seq();
            metrics.counter("rag.progress.sent", "event", name).increment();
        }
    }

    @PreDestroy
    void shutdown() {
        workers.shutdownNow();
    }
}
