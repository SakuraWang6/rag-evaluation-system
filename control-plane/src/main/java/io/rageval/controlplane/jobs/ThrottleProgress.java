package io.rageval.controlplane.jobs;

import io.rageval.controlplane.gateway.GatewayMetrics;
import org.springframework.context.event.EventListener;
import org.springframework.stereotype.Component;
import org.springframework.transaction.annotation.Propagation;
import org.springframework.transaction.annotation.Transactional;

@Component
class ThrottleProgress {
    private final JobStore store;

    ThrottleProgress(JobStore store) {
        this.store = store;
    }

    @EventListener
    @Transactional(propagation = Propagation.REQUIRES_NEW)
    public void throttled(GatewayMetrics.Throttled event) {
        store.find("""
                WHERE j.job_id=? AND j.grant_id IS NULL AND j.lease_epoch=?
                AND j.lease_until > clock_timestamp() FOR UPDATE OF j
                """, event.jobId(), event.epoch()).forEach(job -> store.event(job, "THROTTLED"));
    }
}
