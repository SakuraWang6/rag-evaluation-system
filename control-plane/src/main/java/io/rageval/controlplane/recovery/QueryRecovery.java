package io.rageval.controlplane.recovery;

import io.rageval.controlplane.security.ExecutionPermit;
import java.util.UUID;
import org.springframework.context.ApplicationEventPublisher;
import org.springframework.stereotype.Service;

/** Synchronous handoff to the job owner. Only #9 can verify receipts or resume a job. */
@Service
public class QueryRecovery {
    public record ReviewRequired(UUID registrationId, UUID jobId, long leaseEpoch,
                                 UUID checkpointId, UUID attemptId, UUID callId) {
        public String checkpointStatus() {
            return "UNKNOWN";
        }

        public String jobStatus() {
            return "NEEDS_REVIEW";
        }
    }

    private final ApplicationEventPublisher events;

    public QueryRecovery(ApplicationEventPublisher events) {
        this.events = events;
    }

    public void indeterminate(ExecutionPermit permit, UUID callId) {
        if ("query".equals(permit.phase())) {
            events.publishEvent(new ReviewRequired(permit.registrationId(), permit.jobId(), permit.leaseEpoch(),
                    permit.checkpointId(), permit.attemptId(), callId));
        }
    }

    /** The Worker may have died between model calls, with no single call ID to identify. */
    public void workerLost(ExecutionPermit inFlight, boolean hasValidatedReceipt) {
        if (!hasValidatedReceipt) {
            indeterminate(inFlight, null);
        }
    }
}
