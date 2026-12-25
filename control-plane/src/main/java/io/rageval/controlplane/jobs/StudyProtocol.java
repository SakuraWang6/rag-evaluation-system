package io.rageval.controlplane.jobs;

import static io.rageval.controlplane.jobs.Job.digest;
import static io.rageval.controlplane.jobs.Job.field;
import static io.rageval.controlplane.jobs.Job.require;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import java.io.IOException;
import java.util.HashSet;
import java.util.List;
import java.util.Set;
import java.util.stream.StreamSupport;

/** Both services load the same packaged registry. Request data cannot define or relax a role. */
record StudyProtocol(JsonNode definition) {
    static final int MAX_RESAMPLES = 100_000;
    static final List<String> QUERY_LIMITS = List.of("retrieval_candidate_k", "final_context_k", "max_context_tokens");
    private static final JsonNode CATALOG = load();

    private static JsonNode load() {
        try (var stream = StudyProtocol.class.getResourceAsStream("/protocols.json")) {
            return new ObjectMapper().readTree(stream);
        } catch (IOException error) {
            throw new ExceptionInInitializerError(error);
        }
    }

    static StudyProtocol requested(JsonNode request) {
        String version = field(request, "protocol_version");
        require(CATALOG.has(version), 422, "UNSUPPORTED_PROTOCOL");
        return new StudyProtocol(CATALOG.required(version).deepCopy());
    }

    static StudyProtocol frozen(JsonNode analysis) {
        var frozen = analysis.path("protocol");
        require(frozen.isObject() && frozen.path("version").isTextual()
                && frozen.equals(CATALOG.path(frozen.get("version").textValue())), 409, "PROTOCOL_DRIFT");
        var protocol = new StudyProtocol(frozen);
        protocol.validateAnalysis(analysis);
        return protocol;
    }

    void validateAnalysis(JsonNode analysis) {
        require(analysis.size() == 8 && analysis.path("exclusions").isArray()
                && String.join(":", pair()).equals(field(analysis, "paired_comparison"))
                && "answer_pass_rate".equals(field(analysis, "primary_metric")), 422, "INVALID_ANALYSIS");
        require(analysis.has("inference"), 422, "INFERENCE_PLAN_REQUIRED");
        validateInference(analysis);
    }

    private static void validateInference(JsonNode analysis) {
        var plan = analysis.path("inference");
        var rules = plan.path("domains");
        String version = field(plan, "version");
        String primaryTest = field(plan, "primary_test");
        boolean guarded = "document-bootstrap/2".equals(version)
                && "hoeffding_guarded_bootstrap_greater".equals(primaryTest);
        require(plan.isObject() && plan.size() == 9 && rules.isObject() && !rules.isEmpty() && guarded
                && Set.of("SYNTHETIC", "PUBLIC_HOLDOUT").contains(field(plan, "data_kind"))
                && "registered_domains".equals(field(plan, "correction_scope"))
                && "complete_pairs".equals(field(plan, "missing_policy"))
                && "v1".equals(field(analysis, "scoring_rubric"))
                && "document_bootstrap".equals(field(analysis, "uncertainty"))
                && "holm".equals(field(analysis, "correction"))
                && analysis.path("exclusions").isEmpty(), 422, "INVALID_INFERENCE_PLAN");
        decimal(plan, "confidence_level", 0.90, 0.99);
        integer(plan, "resamples", 1000, MAX_RESAMPLES);
        integer(plan, "seed", 0, Integer.MAX_VALUE);
        rules.fields().forEachRemaining(entry -> {
            var rule = entry.getValue();
            require(entry.getKey().matches("[A-Za-z0-9_-]{1,80}") && rule.isObject() && rule.size() == 3,
                    422, "INVALID_DOMAIN_RULE");
            integer(rule, "minimum_documents", 2, 1_000_000);
            decimal(rule, "minimum_gain", 0, 1);
            decimal(rule, "minimum_evidence_observation_rate", 0, 1);
        });
    }

    private static void decimal(JsonNode plan, String key, double minimum, double maximum) {
        var value = plan.path(key);
        require(value.isNumber() && value.asDouble() >= minimum && value.asDouble() <= maximum,
                422, "INVALID_INFERENCE_PLAN");
    }

    private static void integer(JsonNode plan, String key, int minimum, int maximum) {
        var value = plan.path(key);
        require(value.isIntegralNumber() && value.canConvertToInt() && value.intValue() >= minimum
                && value.intValue() <= maximum, 422, "INVALID_INFERENCE_PLAN");
    }

    static Set<String> knownCodes() {
        var names = new HashSet<String>();
        CATALOG.forEach(item -> item.required("roles").fieldNames().forEachRemaining(names::add));
        return Set.copyOf(names);
    }

    static boolean supportedMatrix(Set<String> codes) {
        return StreamSupport.stream(CATALOG.spliterator(), false).map(StudyProtocol::new)
                .anyMatch(p -> codes.containsAll(p.pair()) && codes.stream().allMatch(p::supports));
    }

    boolean supports(String code) {
        return definition.required("roles").has(code);
    }

    JsonNode role(String code) {
        require(supports(code), 422, "INVALID_ARM");
        return definition.required("roles").required(code);
    }

    List<String> pair() {
        var names = definition.required("pair");
        return List.of(names.get(0).asText(), names.get(1).asText());
    }

    boolean shared() {
        return definition.required("share_index").booleanValue();
    }

    void validatePair(JsonNode left, JsonNode right) {
        require(digest(left, "comparison_digest").equals(digest(right, "comparison_digest"))
                && shared() == digest(left, "system_digest").equals(digest(right, "system_digest")),
                409, "UNPAIRED_PLAN");
        for (String key : QUERY_LIMITS) {
            require(left.path(key).equals(right.path(key)), 409, "UNPAIRED_PLAN");
        }
        for (var plan : List.of(left, right)) {
            var role = role(pair().get(plan == left ? 0 : 1));
            require(role.path("mode").equals(plan.path("query_mode"))
                    && (role.has("context") ? role.get("context").equals(plan.path("context_policy"))
                                            : !plan.hasNonNull("context_policy")), 409, "UNPAIRED_PLAN");
        }
        if (!shared()) {
            var a = left.required("research");
            var b = right.required("research");
            require(!a.path("synthetic").asBoolean() && !b.path("synthetic").asBoolean()
                    && !digest(a, "version_digest").equals(digest(b, "version_digest"))
                    && definition.path("treatment").equals(a.path("treatment"))
                    && definition.path("treatment").equals(b.path("treatment")), 409, "VERSION_REQUIRED");
        }
    }
}
