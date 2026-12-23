package io.rageval.controlplane.jobs;

import io.rageval.controlplane.api.GatewayException;
import java.io.IOException;
import java.util.List;
import java.util.Set;
import java.util.UUID;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.Executor;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.stereotype.Component;

/** A terminal Job with a nonterminal Run is a durable request to stop that Run.
 * A lost response is safe to reconcile after a dispatcher restart. */
@Component
class TerminalStops {
    private static final Logger LOG = LoggerFactory.getLogger(TerminalStops.class);
    private final Set<UUID> sending = ConcurrentHashMap.newKeySet();
    private final JobStore store;
    private final PythonClient engine;

    TerminalStops(JobStore store, PythonClient engine) {
        this.store = store;
        this.engine = engine;
    }

    void drain(Executor executor) {
        List<Job> pending = store.find("""
                JOIN eval_runs r ON r.job_id = j.job_id
                WHERE j.status IN ('CANCELLED','FAILED') AND r.record_state IN ('pending','running')
                ORDER BY j.updated_at LIMIT 32
                """);
        for (Job job : pending) {
            if (sending.add(job.id())) {
                executor.execute(() -> {
                    try {
                        deliver(job);
                    } finally {
                        sending.remove(job.id());
                    }
                });
            }
        }
    }

    private void deliver(Job job) {
        boolean cancel = job.status().equals("CANCELLED");
        try {
            engine.stop(new Lease(job.id(), job.planDigest(), job.epoch(), store.mapper.createObjectNode()),
                    cancel ? "cancel" : "terminate");
        } catch (IOException | GatewayException unavailable) {
            LOG.warn("Terminal stop unconfirmed for job {} epoch {}", job.id(), job.epoch());
            return;
        }
        store.transaction("control-plane", job.id(), "STOP_ACK", () -> {
            var current = store.lookup(job.id());
            if (current.isPresent() && current.get().status().equals(job.status()) && current.get().epoch() == job.epoch()
                    && store.jdbc.update("""
                    UPDATE eval_runs SET record_state = ?, updated_at = now(), version = version + 1
                    WHERE job_id = ? AND record_state IN ('pending','running')
                    """, cancel ? "cancelled" : "failed", job.id()) == 1) {
                store.audit("control-plane", job.id(), "STOP_ACK", "ALLOW", job.reason(), null, null);
            }
            return null;
        });
    }
}
