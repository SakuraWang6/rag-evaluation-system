package io.rageval.controlplane.jobs;

import static io.rageval.controlplane.jobs.Job.digest;
import static io.rageval.controlplane.jobs.Job.field;
import static io.rageval.controlplane.jobs.Job.require;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import io.rageval.controlplane.api.GatewayException;
import io.rageval.controlplane.config.GatewayProperties;
import java.util.HashSet;
import java.util.List;
import java.util.Locale;
import java.util.Set;
import java.util.TreeMap;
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
            // The immutable analysis is common to all plans. approved_study_plans
            // binds it to each dispatch at launch instead of duplicating it in the manifest.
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
            var models = lockedModels(expected);
            models.forEach(name -> required.add(name.textValue()));
            policy.set("allowed_models", models);
            policy.set("model_profile", role.required("metering"));
            ModelStages.resolve(expected, policy);
        }
        var analysis = manifest.required("analysis");
        var inference = analysis.path("inference");
        boolean synthetic = "SYNTHETIC".equals(field(inference, "data_kind"));
        var domains = new HashSet<String>();
        for (var suite : manifest.required("suites")) {
            require(suite.path("synthetic_source").isBoolean()
                    && suite.get("synthetic_source").booleanValue() == synthetic, 409, "MATERIAL_KIND_MISMATCH");
            domains.add(field(suite, "domain"));
        }
        var rules = inference.required("domains");
        require(domains.size() == rules.size() && domains.stream().allMatch(rules::has),
                422, "INFERENCE_FAMILY_MISMATCH");
        if (!synthetic) {
            require(!rehearsal && required.stream().noneMatch(model -> model.startsWith("mock/")),
                    409, "SYNTHETIC_STUDY");
            verifyHoldout(manifest);
        }
        if (!rehearsal) {
            var allowed = new HashSet<String>();
            execution.required("allowed_models").forEach(item -> allowed.add(item.textValue()));
            require(allowed.equals(required) && allowed.size() == execution.get("allowed_models").size(),
                    409, "MODEL_SCOPE_MISMATCH");
            verifyRoutes(manifest);
        }
        manifest.put("classification", rehearsal ? "EXPLORATORY" : "CONFIRMATORY");
    }

    /** All selected members have distinct family keys, checked against the immutable catalog.
     * Several suites may contribute to a domain. Two aliases for one source are not two domains. */
    static void verifyHoldout(JsonNode manifest) {
        var inference = manifest.path("analysis").path("inference");
        if (!"PUBLIC_HOLDOUT".equals(inference.path("data_kind").textValue())) {
            return;
        }
        var rules = inference.required("domains");
        require(rules.size() == 2, 422, "INFERENCE_FAMILY_MISMATCH");
        var counts = new TreeMap<String, Long>();
        var sources = new HashSet<String>();
        for (var suite : manifest.required("suites")) {
            String domain = field(suite, "domain");
            String source = switch (domain) {
                case "papers", "science", "qasper" -> "qasper";
                case "finance", "tatqa" -> "tatqa";
                default -> throw new GatewayException(409, "UNVERIFIED_DOMAIN");
            };
            require(source.equals(suite.path("source_dataset").textValue()) && rules.has(domain)
                    && suite.path("synthetic_source").isBoolean() && !suite.get("synthetic_source").asBoolean()
                    && suite.path("family_count").isInt() && suite.get("family_count").asInt() > 0,
                    409, "UNVERIFIED_DOMAIN");
            var primary = suite.path("primary_family_count");
            var refusalOnly = suite.path("refusal_only_family_count");
            require(primary.isInt() && primary.intValue() >= 0 && refusalOnly.isInt() && refusalOnly.intValue() >= 0
                    && primary.longValue() + refusalOnly.longValue() == suite.get("family_count").longValue(),
                    409, "INVALID_PRIMARY_SCOPE");
            sources.add(source);
            counts.merge(domain, primary.longValue(), Long::sum);
        }
        require(counts.size() == 2 && sources.size() == 2, 409, "DEPENDENT_DOMAINS");
        counts.forEach((domain, count) -> require(count >= rules.required(domain).required("minimum_documents").asInt(),
                409, "INSUFFICIENT_DOCUMENTS_" + domain.toUpperCase(Locale.ROOT)));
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
            verifyModels(plan.required("expected"), checked);
        }
    }

    /** The adapter determines the roles. A duplicate chat entry cannot satisfy the embedding slot. */
    private static JsonNode lockedModels(JsonNode plan) {
        boolean embeds = ModelStages.forPlan(plan).embeds();
        var research = plan.path("research");
        var models = research.path("required_models");
        require(models.isArray() && models.size() == (embeds ? 2 : 1), 409, "MODEL_LOCK_REQUIRED");
        require(models.get(0).isTextual() && (!embeds
                || models.get(1).isTextual() && !models.get(1).equals(models.get(0))), 409, "MODEL_LOCK_INVALID");
        require(models.get(0).textValue().equals(field(research, "generation_model")), 409, "GENERATION_MODEL_DRIFT");
        return models;
    }

    void verifyModels(JsonNode plan) {
        verifyModels(plan, new HashSet<>());
    }

    void verifyModels(JsonNode plan, Set<String> checked) {
        var models = lockedModels(plan);
        var dimension = plan.at("/research/embedding_dimension");
        require(models.size() == 1 ? dimension.isMissingNode() : dimension.isInt()
                        && dimension.intValue() >= 1 && dimension.intValue() <= 65536,
                409, "EMBEDDING_DIMENSION_DRIFT");
        for (int i = 0; i < models.size(); i++) {
            String model = models.get(i).textValue();
            boolean chat = i == 0;
            String key = model + ":" + (chat ? "chat" : "embed:" + dimension);
            if (checked.contains(key)) {
                continue;
            }
            var binding = gateway.models().stream().filter(m -> model.equals(
                    m.provider() + "/" + m.model() + "@" + m.revision())).findFirst();
            require(binding.isPresent(), 409, "MODEL_NOT_CONFIGURED");
            var target = binding.get();
            if (!chat) {
                require(target.dimensions() != null && target.dimensions() == dimension.intValue(),
                        409, "EMBEDDING_DIMENSION_DRIFT");
            }
            gateway.resolve(target.provider(), target.model(),
                    chat ? "/v1/chat/completions" : "/v1/embeddings");
            checked.add(key);
        }
    }
}
