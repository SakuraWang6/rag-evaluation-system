package io.rageval.controlplane.jobs;

import static io.rageval.controlplane.jobs.Job.require;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import java.util.Arrays;
import java.util.Set;
import java.util.UUID;

/** The same versioned stage requirements constrain permits and reconcile usage. */
record ModelStages(String profile, String adapter, String mode, int preparationChats,
                   int queryChats, boolean embeds, boolean shared) {
    private static final ModelStages[] SUPPORTED = {
        new ModelStages("native-mix/1", "lightrag", "mix", 1, 2, true, true),
        new ModelStages("hybrid/1", "hybrid-rag", "hybrid", 0, 1, true, false),
        new ModelStages("answer-only/1", "closed-book", "closed_book", 0, 1, false, false)
    };

    static String definitions(ObjectMapper mapper) {
        return mapper.valueToTree(SUPPORTED).toString();
    }

    static ModelStages forPlan(JsonNode plan) {
        var stages = Arrays.stream(SUPPORTED)
                .filter(s -> s.adapter.equals(plan.path("research").path("adapter_id").asText())
                        && s.mode.equals(plan.path("query_mode").asText()))
                .findFirst().orElse(null);
        require(stages != null, 409, "UNSUPPORTED_MODEL_PROFILE");
        return stages;
    }

    static ModelStages resolve(JsonNode plan, JsonNode policy) {
        var stages = forPlan(plan);
        require(stages.profile.equals(policy.path("model_profile").textValue()), 409, "UNSUPPORTED_MODEL_PROFILE");
        return stages;
    }

    Set<String> scope(String phase, UUID job, JsonNode policy, Set<String> allowed, String chat) {
        if (!"query".equals(phase)) {
            if (shared && policy.hasNonNull("index_snapshot") && "ingestion".equals(phase)
                    && !job.toString().equals(policy.path("index_snapshot").path("source_job_id").asText())) {
                return Set.of();
            }
            if (preparationChats == 0) {
                allowed.remove(chat);
            }
        }
        return allowed;
    }
}
