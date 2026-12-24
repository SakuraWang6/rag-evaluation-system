package io.rageval.controlplane.jobs;

import io.rageval.controlplane.api.GatewayException;
import java.io.IOException;
import java.util.List;
import java.util.Optional;
import java.util.UUID;
import java.util.concurrent.Executor;
import java.util.concurrent.Semaphore;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.stereotype.Component;

/** A terminal Job with a nonterminal Run is a durable request to stop that Run.
 * A lost response is safe to reconcile after a dispatcher restart. */
@Component
class TerminalStops {
    private static final Logger LOG = LoggerFactory.getLogger(TerminalStops.class);
    private static final int MAX_IN_FLIGHT = 32;
    private record Delivery(Lease lease, boolean cancel, long version, String reason) {}
    private final JobStore store;
    private final PythonClient engine;
    private final Semaphore slots = new Semaphore(MAX_IN_FLIGHT);

    TerminalStops(JobStore store, PythonClient engine) {
        this.store = store;
        this.engine = engine;
    }

    Optional<Long> reviewVersion(Job job) {
        if (!job.failedOrCancelled()) {
            return Optional.empty();
        }
        return store.jdbc.queryForList("""
                SELECT version FROM eval_runs WHERE job_id=? AND record_state IN ('pending','running')
                  AND stop_due_at='infinity'
                """, Long.class, job.id()).stream().findFirst();
    }

    void retry(Job job, long version) {
        Job.require(store.jdbc.update("""
                UPDATE eval_runs SET stop_due_at=clock_timestamp(), stop_failures=0, version=version+1
                WHERE job_id=? AND version=? AND record_state IN ('pending','running') AND stop_due_at='infinity'
                """, job.id(), version) == 1, 409, "STOP_REVIEW_REQUIRED");
    }

    void drain(Executor executor) {
        // Polls and completed handoffs race here. Never lease work that would wait for a local slot.
        int reserved = slots.drainPermits();
        if (reserved == 0) {
            return;
        }
        try {
            for (var delivery : claim(reserved)) {
                executor.execute(() -> {
                    try {
                        deliver(delivery);
                    } finally {
                        slots.release();
                    }
                });
                reserved--;
            }
        } finally {
            // Includes short pages, failed claims and rejected submissions.
            slots.release(reserved);
        }
    }

    private List<Delivery> claim(int limit) {
        // Lease a page in one statement. Its 30 s deadline exceeds the 20 s HTTP
        // budget and returns work to the queue when a dispatcher disappears.
        return store.jdbc.query("""
                WITH due AS (
                    SELECT r.job_id, j.status, j.plan_digest, j.lease_epoch, j.trace_id, j.reason_code
                    FROM eval_runs r JOIN eval_jobs j USING(job_id)
                    WHERE j.status IN ('CANCELLED','FAILED') AND r.record_state IN ('pending','running')
                      AND coalesce(r.stop_due_at,r.updated_at) <= statement_timestamp()
                    ORDER BY coalesce(r.stop_due_at,r.updated_at), r.job_id
                    LIMIT ? FOR UPDATE OF r SKIP LOCKED
                )
                UPDATE eval_runs r SET stop_due_at=clock_timestamp()+interval '30 seconds', version=r.version+1
                FROM due WHERE r.job_id=due.job_id RETURNING due.*, r.version
                """, (rs, index) -> new Delivery(
                        new Lease(rs.getObject("job_id", UUID.class), rs.getString("plan_digest"),
                                rs.getLong("lease_epoch"), store.mapper.createObjectNode(), rs.getString("trace_id")),
                        rs.getString("status").equals("CANCELLED"), rs.getLong("version"), rs.getString("reason_code")),
                limit);
    }

    private void deliver(Delivery delivery) {
        var lease = delivery.lease();
        try {
            engine.stop(lease, delivery.cancel() ? "cancel" : "terminate");
        } catch (IOException | GatewayException unavailable) {
            LOG.warn("Terminal stop unconfirmed trace_id={}", lease.traceId());
            store.jdbc.update("""
                    UPDATE eval_runs SET stop_failures=stop_failures+1,
                        stop_due_at=dispatch_retry_due(stop_failures+1), version=version+1
                    WHERE job_id=? AND version=? AND record_state IN ('pending','running')
                      AND stop_due_at > clock_timestamp()
                    """, lease.jobId(), delivery.version());
            return;
        }
        // The terminal job (including its lease epoch) is immutable. Every
        // takeover increments the Run version, fencing a stale acknowledgement.
        store.transaction("control-plane", lease.jobId(), "STOP_ACK", () -> {
            if (store.jdbc.update("""
                    UPDATE eval_runs SET record_state=?, stop_due_at=NULL, updated_at=now(), version=version+1
                    WHERE job_id=? AND version=? AND record_state IN ('pending','running')
                      AND stop_due_at > clock_timestamp()
                    """, delivery.cancel() ? "cancelled" : "failed", lease.jobId(), delivery.version()) == 1) {
                store.audit("control-plane", lease.jobId(), "STOP_ACK", "ALLOW", delivery.reason(), null, null);
            }
            return null;
        });
    }
}
