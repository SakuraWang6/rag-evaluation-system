package io.rageval.controlplane.security;

import io.rageval.controlplane.recovery.QueryRecovery.ReviewRequired;
import java.math.BigDecimal;
import java.time.Instant;
import java.util.Map;
import java.util.UUID;
import java.util.concurrent.ConcurrentHashMap;
import org.springframework.context.event.EventListener;
import org.springframework.core.Ordered;
import org.springframework.core.annotation.Order;
import org.springframework.lang.Nullable;
import org.springframework.stereotype.Component;

/** Single-process bootstrap authority. Only trusted in-process code may activate grants. */
@Component
public class InMemoryPermitRegistry implements ExecutionPermitVerifier {
    private record Review(UUID registrationId, String digest) {}

    private final Map<UUID, ExecutionPermit> jobs = new ConcurrentHashMap<>();
    private final Map<Review, ExecutionPermit> reviews = new ConcurrentHashMap<>();
    private final PermitAudit audit;

    InMemoryPermitRegistry(PermitAudit audit) {
        this.audit = audit;
    }

    public void activate(ExecutionPermit permit) {
        activate(permit, null);
    }

    public void activate(ExecutionPermit permit, @Nullable BigDecimal hardCostCeiling) {
        // #8 has no verified price version or proof that all model calls are metered.
        // A provider token quota cannot guarantee a study's monetary ceiling.
        if (hardCostCeiling != null) {
            throw audit.reject(permit, 409, "COST_LIMIT_UNVERIFIABLE");
        }
        if ("review".equals(permit.phase())) {
            reviews.put(new Review(permit.registrationId(), permit.reviewDigest()), permit);
        } else {
            jobs.put(permit.jobId(), permit);
        }
    }

    public void revoke(UUID jobId) {
        jobs.remove(jobId);
    }

    @EventListener
    @Order(Ordered.HIGHEST_PRECEDENCE)
    public void pause(ReviewRequired review) {
        // A delayed failure cannot revoke a different attempt or a newer lease.
        jobs.computeIfPresent(review.jobId(), (id, current) ->
                review.registrationId().equals(current.registrationId())
                        && review.leaseEpoch() == current.leaseEpoch()
                        && review.checkpointId().equals(current.checkpointId())
                        && review.attemptId().equals(current.attemptId()) ? null : current);
    }

    public void revokeReview(UUID registrationId, String digest) {
        reviews.remove(new Review(registrationId, digest));
    }

    @Override
    public void verify(ExecutionPermit permit) {
        if (permit.expiresAt() == null || !permit.expiresAt().isAfter(Instant.now())) {
            throw audit.reject(permit, 401, "TOKEN_EXPIRED");
        }
        boolean review = "review".equals(permit.phase());
        ExecutionPermit current = review
                ? reviews.get(new Review(permit.registrationId(), permit.reviewDigest()))
                : jobs.get(permit.jobId());
        if (current == null) {
            throw audit.reject(permit, 403, "GRANT_REVOKED");
        }
        if (!review && current.leaseEpoch() != permit.leaseEpoch()) {
            throw audit.reject(permit, 409, "STALE_LEASE");
        }
        if (!review && !permit.planDigest().equals(current.planDigest())) {
            throw audit.reject(permit, 409, "PLAN_DRIFT");
        }
        if (!current.equals(permit)) {
            throw audit.reject(permit, 403, "INVALID_SCOPE");
        }
        audit.allow(permit);
    }
}
