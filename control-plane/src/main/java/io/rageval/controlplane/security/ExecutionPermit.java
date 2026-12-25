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
        Instant expiresAt,
        Integer repetition,
        Integer warmupIndex,
        String generationModel,
        Long preparationVersion) {
    public ExecutionPermit {
        allowedModels = allowedModels == null ? Set.of() : Set.copyOf(allowedModels);
    }

    /** Standalone gateway clients and independent review have no managed preparation coordinates. */
    public ExecutionPermit(String purpose, UUID registrationId, UUID jobId, String runId, UUID checkpointId,
                           String caseId, UUID attemptId, String reviewDigest, String planDigest, long leaseEpoch,
                           String phase, String studyMode, String protocol, Set<String> allowedModels,
                           String authScope, String cachePolicy, Instant expiresAt) {
        this(purpose, registrationId, jobId, runId, checkpointId, caseId, attemptId, reviewDigest, planDigest,
                leaseEpoch, phase, studyMode, protocol, allowedModels, authScope, cachePolicy, expiresAt,
                null, null, null, null);
    }
}
