package io.rageval.controlplane.jobs;

import static io.rageval.controlplane.jobs.Job.digest;
import static io.rageval.controlplane.jobs.Job.field;
import static io.rageval.controlplane.jobs.Job.require;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import io.rageval.controlplane.config.GatewayProperties;
import java.util.HashSet;
import java.util.List;
import java.util.Set;
import org.springframework.stereotype.Component;

/** Formal status is derived from the trusted plan identities, never a request flag. */
@Component
class StudyQualification {
    private final GatewayProperties gateway;

    StudyQualification(GatewayProperties gateway) {
        this.gateway = gateway;
    }

    void qualify(ObjectNode manifest) {
        var protocol = StudyProtocol.frozen(manifest.required("analysis"));
        var pair = protocol.pair();
        var execution = manifest.required("execution_policy");
        var plans = manifest.required("plans");
        var required = new HashSet<String>();
        boolean rehearsal = plans.get(0).path("expected").path("research").path("synthetic").asBoolean(false);
        JsonNode left = null;
        for (var plan : plans) {
            String arm = field(plan, "arm_code");
            var expected = plan.required("expected");
            var research = expected.path("research");
            require(research.path("synthetic").isBoolean() && research.get("synthetic").asBoolean() == rehearsal,
                    409, "MIXED_OR_UNVERIFIED_STUDY");
            ObjectNode policy = (ObjectNode) plan.required("policy");
            policy.set("analysis", manifest.required("analysis"));
            if (rehearsal) {
                continue;
            }
            var role = protocol.role(arm);
            require(execution.get("share_index").asBoolean() == protocol.shared()
                    && research.path("formal").isBoolean() && research.path("formal").asBoolean()
                    && research.path("identity_pinned").isBoolean() && research.path("identity_pinned").asBoolean()
                    && role.path("adapter").asText().equals(field(research, "adapter_id")), 409, "UNVERIFIED_IDENTITY");
            digest(research, "worker_identity_digest");
            if (pair.getFirst().equals(arm)) {
                left = expected;
            } else {
                require(left != null && field(left.required("research"), "generation_model")
                        .equals(field(research, "generation_model")), 409, "GENERATION_MODEL_DRIFT");
                if (pair.getLast().equals(arm)) {
                    checkPair(left, expected, protocol);
                }
            }
            var models = research.path("required_models");
            require(models.isArray() && models.size() == ("none".equals(role.path("index").asText()) ? 1 : 2),
                    409, "MODEL_LOCK_REQUIRED");
            var names = new HashSet<String>();
            for (var name : models) {
                require(name.isTextual() && names.add(name.asText()), 409, "MODEL_LOCK_INVALID");
            }
            require(models.get(0).asText().equals(field(research, "generation_model")), 409, "GENERATION_MODEL_DRIFT");
            required.addAll(names);
            policy.set("allowed_models", models);
            policy.set("model_profile", role.required("metering"));
            ModelStages.resolve(expected, policy);
        }
        var analysis = manifest.required("analysis");
        var inference = analysis.path("inference");
        require(rehearsal || inference.isObject(), 422, "INFERENCE_PLAN_REQUIRED");
        if (inference.isObject()) {
            var domains = new HashSet<String>();
            manifest.required("suites").forEach(suite -> domains.add(field(suite, "domain")));
            var rules = inference.required("domains");
            require(domains.size() == rules.size() && domains.stream().allMatch(rules::has),
                    422, "INFERENCE_FAMILY_MISMATCH");
            if ("PUBLIC_HOLDOUT".equals(field(inference, "data_kind"))) {
                require(!rehearsal && required.stream().noneMatch(model -> model.startsWith("mock/")),
                        409, "SYNTHETIC_STUDY");
                require(domains.size() == 2, 422, "INFERENCE_FAMILY_MISMATCH");
            }
        }
        if (!rehearsal) {
            require("v1".equals(field(analysis, "scoring_rubric"))
                    && "document_bootstrap".equals(field(analysis, "uncertainty"))
                    && "holm".equals(field(analysis, "correction"))
                    && analysis.required("exclusions").isEmpty(), 422, "UNSUPPORTED_ANALYSIS");
            var allowed = new HashSet<String>();
            execution.required("allowed_models").forEach(item -> allowed.add(item.textValue()));
            require(allowed.equals(required) && allowed.size() == execution.get("allowed_models").size(),
                    409, "MODEL_SCOPE_MISMATCH");
            verifyRoutes(manifest);
        }
        manifest.put("classification", rehearsal ? "EXPLORATORY" : "CONFIRMATORY");
    }

    private void checkPair(JsonNode left, JsonNode right, StudyProtocol protocol) {
        var a = left.required("research");
        var b = right.required("research");
        for (String key : List.of("comparison_spec_digest", "analysis_contract_digest",
                "latency_protocol_digest", "model_lock_digest")) {
            require(digest(a, key).equals(digest(b, key)), 409, "COMPARISON_DRIFT");
        }
        require(protocol.shared() == digest(a, "worker_identity_digest").equals(digest(b, "worker_identity_digest")),
                409, "COMPARISON_DRIFT");
        var ids = a.path("experiment_ids");
        require(a.path("required_models").equals(b.path("required_models"))
                && ids.isArray() && ids.size() == 2 && ids.equals(b.path("experiment_ids"))
                && ids.get(0).equals(left.required("experiment_id")) && ids.get(1).equals(right.required("experiment_id")),
                409, "COMPARISON_DRIFT");
    }

    void verifyRoutes(JsonNode manifest) {
        if ("EXPLORATORY".equals(manifest.path("classification").asText())) {
            return;
        }
        var checked = new HashSet<String>();
        for (var plan : manifest.required("plans")) {
            verifyModels(plan.required("expected").required("research"), checked);
        }
    }

    void verifyModels(JsonNode research, Set<String> checked) {
        for (var id : research.required("required_models")) {
            String model = id.asText();
            boolean chat = model.equals(field(research, "generation_model"));
            var dimension = research.path("embedding_dimension");
            String key = model + ":" + (chat ? "chat" : "embed:" + dimension);
            if (checked.contains(key)) {
                continue;
            }
            var binding = gateway.models().stream().filter(m -> model.equals(
                    m.provider() + "/" + m.model() + "@" + m.revision())).findFirst();
            require(binding.isPresent(), 409, "MODEL_NOT_CONFIGURED");
            var target = binding.get();
            if (!chat) {
                require(target.dimensions() == null ? dimension.isMissingNode()
                        : dimension.isInt() && target.dimensions() == dimension.intValue(),
                        409, "EMBEDDING_DIMENSION_DRIFT");
            }
            gateway.resolve(target.provider(), target.model(),
                    chat ? "/v1/chat/completions" : "/v1/embeddings");
            checked.add(key);
        }
    }
}
