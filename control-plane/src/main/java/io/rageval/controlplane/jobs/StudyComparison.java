package io.rageval.controlplane.jobs;

import static io.rageval.controlplane.jobs.Job.field;
import static io.rageval.controlplane.jobs.Job.require;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.JsonNodeFactory;
import com.fasterxml.jackson.databind.node.ObjectNode;
import io.rageval.controlplane.api.GatewayException;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Set;
import java.util.regex.Pattern;

/** The same bounded, member-free projection is used for both independent decisions. */
final class StudyComparison {
    private static final String ID = "[A-Za-z0-9][A-Za-z0-9._+-]{0,127}";
    private static final Pattern LABEL = Pattern.compile(ID);
    private static final Pattern MODEL = Pattern.compile(ID + "/(?:" + ID + "/)?" + ID + "(?::" + ID + ")?@" + ID);
    private static final Pattern PRIVATE = Pattern.compile(
            "(?i)(?:\\.\\.|(?:^|[./@:_+-])(?:sk-|gh[oprsu]_|github_pat_|xox[baprs]-|"
                    + "(?:AKIA|ASIA)[A-Z0-9]{16}|bearer|secret|password|passwd|token|api[_-]?key|"
                    + "authorization|eyJ[\\w-]+\\.[\\w-]+\\.[\\w-]+))");
    private static final Pattern DIGEST = Pattern.compile("sha256:[0-9a-f]{64}");
    // The same codes can appear in sealed owner progress. Never forward exception text,
    // field values or domain-specific errors from the frozen registration.
    private static final Set<String> PUBLIC_CONFLICTS = Set.of(
            "PROTOCOL_DRIFT", "INVALID_ANALYSIS", "INFERENCE_PLAN_REQUIRED", "INVALID_INFERENCE_PLAN",
            "INVALID_DOMAIN_RULE", "INFERENCE_FAMILY_MISMATCH", "INVALID_PRIMARY_SCOPE", "INVALID_ARM",
            "ARM_BINDING_DRIFT", "CONFIG_DRIFT", "INCOMPLETE_MATRIX", "REPORT_CAPACITY_EXCEEDED",
            "INVALID_REPORT_IDENTIFIER", "UNVERIFIED_DOMAIN", "DEPENDENT_DOMAINS");

    private StudyComparison() {}

    static ObjectNode conflict(GatewayException conflict) {
        if (conflict.status() != 422 && conflict.status() != 409) {
            throw conflict;
        }
        String code = PUBLIC_CONFLICTS.contains(conflict.code()) ? conflict.code() : "UNSUPPORTED_REGISTRATION";
        return JsonNodeFactory.instance.objectNode().put("version", "execution-comparison/1")
                .put("conflict", code).set("arms", JsonNodeFactory.instance.arrayNode());
    }

    static ObjectNode project(JsonNode manifest, StudyProtocol protocol) {
        var analysis = manifest.required("analysis");
        var policy = manifest.required("execution_policy");
        var definition = protocol.definition();
        var result = JsonNodeFactory.instance.objectNode().put("version", "execution-comparison/1")
                .put("protocol_version", field(definition, "version"))
                .put("treatment", field(definition, "treatment"));
        result.set("pair", definition.required("pair"));
        result.set("controls", definition.required("controls"));
        number(result, "bootstrap_seed", analysis.path("inference").path("seed"));
        for (String name : List.of("share_index", "concurrency", "failure_policy")) {
            result.set(name, policy.required(name));
        }
        var suites = result.putArray("suites");
        for (var item : manifest.required("suites")) {
            require(item.hasNonNull("batch_id") && item.hasNonNull("source_dataset")
                    && item.path("synthetic_source").isBoolean(), 409, "UNSUPPORTED_REGISTRATION");
            String domain = field(item, "domain");
            var rule = analysis.path("inference").path("domains").path(domain);
            var row = suites.addObject().put("suite_id", field(item, "suite_id"))
                    .put("batch_id", field(item, "batch_id"))
                    .put("domain", domain);
            number(row, "revision", item.path("revision"));
            number(row, "family_count", item.path("family_count"));
            row.put("primary_family_count", StudyQualification.primaryFamilies(item));
            number(row, "refusal_only_family_count", item.path("refusal_only_family_count"));
            number(row, "minimum_documents", rule.path("minimum_documents"));
            row.put("source_dataset", label(item.path("source_dataset")));
            row.set("synthetic_source", item.get("synthetic_source"));
        }
        var arms = new LinkedHashMap<String, ObjectNode>();
        for (var item : manifest.required("plans")) {
            String code = field(item, "arm_code");
            var expected = item.required("expected");
            var row = binding(code, expected, protocol.role(code));
            require(manifest.path("arms").path(code).equals(row.path("config_digest")), 409, "CONFIG_DRIFT");
            var previous = arms.putIfAbsent(code, row);
            require(previous == null || previous.equals(row), 409, "ARM_BINDING_DRIFT");
        }
        require(arms.size() == manifest.required("arms").size(), 409, "INCOMPLETE_MATRIX");
        var rows = result.putArray("arms");
        arms.values().forEach(rows::add);
        return result;
    }

    private static ObjectNode binding(String code, JsonNode plan, JsonNode role) {
        var research = plan.path("research");
        var row = JsonNodeFactory.instance.objectNode().put("code", code);
        for (String key : List.of("role", "metering", "index")) {
            row.set(key, role.required(key));
        }
        for (String key : List.of("system_id", "adapter_id", "system_version", "adapter_version")) {
            row.put(key, label(research.path(key)));
        }
        for (String key : List.of("worker_identity_digest", "model_lock_digest")) {
            row.put(key, pin(research.path(key)));
        }
        for (String key : List.of("system_digest", "config_digest", "comparison_digest", "scorer_digest",
                "target_source_digest")) {
            row.put(key, pin(plan.path(key)));
        }
        row.put("deployment_digest", pin(plan.path("suite_binding").path("deployment_digest")));
        row.put("answer_scorer_version", label(plan.path("answer_scorer_version")));
        row.put("query_mode", observed(plan.path("query_mode"), role.path("mode")));
        row.put("context_policy", observed(plan.path("context_policy"), role.path("context")));
        var models = research.path("required_models");
        row.put("generation_model", model(research.path("generation_model")));
        row.put("embedding_model", model(models.path(1)));
        number(row, "embedding_dimension", research.path("embedding_dimension"));
        for (String name : List.of("seed", "repetitions", "warmup_queries")) {
            number(row, name, plan.path(name));
        }
        for (String key : StudyProtocol.QUERY_LIMITS) {
            var limit = plan.path(key);
            require(limit.isIntegralNumber() && limit.canConvertToInt() && limit.intValue() > 0,
                    409, "UNSUPPORTED_REGISTRATION");
            row.put(key, limit.intValue());
        }
        require(row.get("final_context_k").intValue() <= row.get("retrieval_candidate_k").intValue(),
                409, "UNSUPPORTED_REGISTRATION");
        var temperature = plan.path("temperature");
        if (temperature.isNumber() && Double.isFinite(temperature.doubleValue())) {
            row.set("temperature", temperature);
        } else {
            row.putNull("temperature");
        }
        row.set("formal_latency", plan.get("formal_latency"));
        return row;
    }

    static ObjectNode analysis(JsonNode analysis) {
        var result = JsonNodeFactory.instance.objectNode();
        // The versioned inference contract accepts only an enumerated method,
        // bounded rules and an empty exclusion list. Historical free text is private.
        for (String key : List.of("primary_metric", "paired_comparison", "protocol", "inference")) {
            if (analysis.has(key)) {
                result.set(key, analysis.get(key));
            }
        }
        result.put("scoring_rubric", choice(analysis.path("scoring_rubric"), Set.of("v1")));
        result.put("uncertainty", choice(analysis.path("uncertainty"), Set.of("document_bootstrap")));
        result.put("correction", choice(analysis.path("correction"), Set.of("holm")));
        var exclusions = result.putArray("exclusions");
        analysis.path("exclusions").forEach(ignored -> exclusions.addNull());
        return result;
    }

    static ObjectNode executionPolicy(JsonNode policy) {
        var result = JsonNodeFactory.instance.objectNode();
        for (String name : List.of("share_index", "concurrency", "failure_policy")) {
            result.set(name, policy.required(name));
        }
        var models = result.putArray("allowed_models");
        policy.required("allowed_models").forEach(item -> models.add(model(item)));
        return result;
    }

    private static String observed(JsonNode actual, JsonNode expected) {
        return actual.equals(expected) ? label(actual) : null;
    }

    private static String choice(JsonNode value, Set<String> values) {
        return value.isTextual() && values.contains(value.textValue()) ? value.textValue() : null;
    }

    private static void number(ObjectNode row, String key, JsonNode value) {
        if (value.isIntegralNumber() && value.canConvertToLong()) {
            row.put(key, value.longValue());
        } else {
            row.putNull(key);
        }
    }

    private static String label(JsonNode value) {
        return display(value, LABEL);
    }

    private static String model(JsonNode value) {
        return display(value, MODEL);
    }

    private static String display(JsonNode value, Pattern allowed) {
        String text = value.textValue();
        return text != null && allowed.matcher(text).matches() && !PRIVATE.matcher(text).find() ? text : null;
    }

    private static String pin(JsonNode value) {
        return value.isTextual() && DIGEST.matcher(value.textValue()).matches() ? value.textValue() : null;
    }
}
