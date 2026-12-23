package io.rageval.controlplane.security;

import com.fasterxml.jackson.databind.PropertyNamingStrategies;
import com.fasterxml.jackson.databind.annotation.JsonNaming;
import java.time.Instant;
import java.util.Set;
import java.util.UUID;

/** Immutable scope issued by the scheduler or independent review authority. */
@JsonNaming(PropertyNamingStrategies.SnakeCaseStrategy.class)
public record ExecutionPermit(
        String purpose,
        UUID registrationId,
        UUID jobId,
        String runId,
        UUID checkpointId,
        String caseId,
        UUID attemptId,
        String reviewDigest,
        String planDigest,
        long leaseEpoch,
        String phase,
        String studyMode,
        String protocol,
        Set<String> allowedModels,
        String authScope,
        String cachePolicy,
        Instant expiresAt) {
    public ExecutionPermit {
        allowedModels = allowedModels == null ? Set.of() : Set.copyOf(allowedModels);
    }
}
