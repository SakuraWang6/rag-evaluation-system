package io.rageval.controlplane.jobs;

import com.fasterxml.jackson.databind.JsonNode;
import io.rageval.controlplane.api.GatewayException;
import io.rageval.controlplane.api.RequestDigest;
import io.rageval.controlplane.security.ExecutionPermit;
import java.nio.charset.StandardCharsets;
import java.time.Instant;
import java.util.HashSet;
import java.util.Set;
import java.util.UUID;

/** A locked job row with the immutable admission, never a caller-supplied plan. */
record Job(UUID id, UUID studyId, UUID registrationId, UUID grantId, String owner,
           String status, long version, long epoch, long handoffEpoch, boolean leased, boolean current,
           String planDigest, JsonNode plan, JsonNode policy, int completed, int total, String reason, String traceId) {
    boolean formal() {
        return policy.path("formal_latency").asBoolean();
    }

    boolean failedOrCancelled() {
        return status.equals("FAILED") || status.equals("CANCELLED");
    }

    boolean awaitingHandoff() {
        return leased && handoffEpoch < epoch;
    }

    int concurrency() {
        return policy.path("concurrency").intValue();
    }

    String runId() {
        return id.toString().replace("-", "");
    }

    void requireCurrent(String digest, long leaseEpoch) {
        require(current && epoch == leaseEpoch, 409, "STALE_LEASE");
        require(planDigest.equals(digest), 409, "PLAN_DRIFT");
    }

    Set<String> models() {
        Set<String> models = new HashSet<>();
        policy.path("allowed_models").forEach(item -> models.add(item.textValue()));
        return models;
    }

    boolean pinnedModels() {
        var research = plan.path("research");
        return research.path("identity_pinned").asBoolean() || research.path("formal").asBoolean();
    }

    Set<String> models(String phase) {
        if (!pinnedModels()) {
            require(plan.at("/research/synthetic").isBoolean() && plan.at("/research/synthetic").booleanValue()
                    || models().isEmpty(), 409, "UNVERIFIED_IDENTITY");
            return models();
        }
        return ModelStages.resolve(plan, policy).scope(phase, id, policy, models(),
                field(plan.required("research"), "generation_model"));
    }

    ExecutionPermit permit(String phase, UUID checkpoint, String caseId, UUID attempt, Instant expires,
                           Integer repetition, Integer warmupIndex) {
        var research = plan.path("research");
        String generation = pinnedModels()
                ? field(research, "generation_model") : null;
        // Independent admissions may reuse deterministic responses only within an
        // explicitly opted-in, immutable development plan belonging to the same owner.
        boolean cache = grantId == null && !formal() && "dev".equals(plan.path("split").textValue())
                && owner.equals(plan.path("suite_binding").path("owner_id").textValue())
                && "OPT_IN_ENABLED".equals(policy.path("cache_policy").textValue());
        String scope = cache ? RequestDigest.sha256("dev-cache/1\n" + owner, planDigest.getBytes(StandardCharsets.UTF_8))
                : registrationId.toString();
        return new ExecutionPermit("MODEL_CALL", registrationId, id, runId(), checkpoint, caseId, attempt,
                null, planDigest, epoch, phase, grantId == null ? "DEV" : "SEALED",
                formal() ? "FORMAL_LATENCY" : "STANDARD", models(phase), scope, cache ? "OPT_IN_ENABLED" : "DISABLED", expires,
                repetition, warmupIndex, generation, pinnedModels() && !"query".equals(phase) ? version : null);
    }

    static void require(boolean valid, int status, String code) {
        if (!valid) {
            throw new GatewayException(status, code);
        }
    }

    static String field(JsonNode node, String key) {
        String value = node.path(key).textValue();
        require(value != null && !value.isBlank() && value.length() <= 1024, 422, "INVALID_REQUEST");
        return value;
    }

    static String digest(JsonNode node, String key) {
        String value = field(node, key);
        require(value.matches("sha256:[0-9a-f]{64}"), 422, "INVALID_DIGEST");
        return value;
    }

    static UUID uuid(JsonNode node, String key) {
        return uuid(field(node, key));
    }

    static UUID uuid(String value) {
        try {
            UUID id = UUID.fromString(value);
            require(id.toString().equalsIgnoreCase(value), 422, "INVALID_ID");
            return id;
        } catch (IllegalArgumentException invalid) {
            throw new GatewayException(422, "INVALID_ID");
        }
    }
}
