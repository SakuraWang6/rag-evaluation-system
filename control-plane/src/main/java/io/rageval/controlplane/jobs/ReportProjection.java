package io.rageval.controlplane.jobs;

import static io.rageval.controlplane.jobs.Job.require;

import com.fasterxml.jackson.databind.JsonNode;
import java.util.Set;

/** Only these fields may leave the trusted report service. Check every level before adding the case index. */
final class ReportProjection {
    private static final Set<String> LOCATION = Set.of("body_ordinal", "paragraph_index", "table_index",
            "row_index", "column_index", "text_start", "text_end");

    private ReportProjection() {}

    static void check(JsonNode scope, JsonNode result) {
        for (String key : Set.of("study_id", "registration_id", "report_digest", "run_id", "case_id", "repetition")) {
            require(scope.path(key).equals(result.path(key)), 409, "ARTIFACT_INVALID");
        }
        boolean versioned = result.has("version");
        require(!versioned || "managed-report/2".equals(result.path("version").textValue()), 409, "ARTIFACT_INVALID");
        if (scope.has("run_id")) {
            checkCase(result, versioned);
        } else {
            checkSummary(result, versioned);
        }
    }

    private static void checkCase(JsonNode result, boolean versioned) {
        if (versioned) {
            fields(result, Set.of("evidence", "stages", "comparison"), "study_id", "registration_id", "report_digest",
                    "run_id", "case_id", "repetition", "domain", "arm_code", "question", "answer", "verdict", "version");
            for (var stage : array(result, "stages")) {
                fields(stage, Set.of("positions"), "stage", "observation_status", "completeness", "item_count");
                for (var position : array(stage, "positions")) {
                    fields(position, Set.of("locations"), "rank");
                    locations(position);
                }
            }
            var comparison = result.path("comparison");
            if (!comparison.isNull()) {
                fields(comparison, Set.of("stages"), "status", "shared_index_verified");
                for (var stage : array(comparison, "stages")) {
                    fields(stage, Set.of(), "stage", "status", "first_difference");
                }
            }
        } else {
            fields(result, Set.of("evidence"), "study_id", "registration_id", "report_digest", "run_id", "case_id",
                    "repetition", "domain", "arm_code", "question", "answer", "verdict");
        }
        for (var item : array(result, "evidence")) {
            fields(item, Set.of("locations"), "rank", "snippet");
            locations(item);
        }
    }

    private static void locations(JsonNode item) {
        for (var location : array(item, "locations")) {
            require(location.isObject(), 409, "ARTIFACT_INVALID");
            location.fields().forEachRemaining(entry -> require(LOCATION.contains(entry.getKey())
                    && entry.getValue().isIntegralNumber() && entry.getValue().asLong() >= 0, 409, "ARTIFACT_INVALID"));
        }
    }

    private static void checkSummary(JsonNode result, boolean versioned) {
        if (versioned) {
            fields(result, Set.of("domains", "inference"), "study_id", "registration_id", "report_digest",
                    "classification", "version", "metering_complete", "comparison_eligible", "protocol_version");
            fields(result.path("inference"), Set.of(), "data_kind", "method", "primary_test", "correction", "interval",
                    "family_size", "confidence_level", "seed", "resamples", "effect");
        } else {
            fields(result, Set.of("domains"), "study_id", "registration_id", "report_digest", "classification");
        }
        for (var domain : array(result, "domains")) {
            if (versioned) {
                checkDomain(domain);
            } else {
                fields(domain, Set.of("arms"), "domain", "documents", "wins", "losses", "ties", "paired", "missing", "delta");
                for (var arm : array(domain, "arms")) {
                    fields(arm, Set.of(), "arm_code", "answerable", "judged", "correct", "pass_rate", "unanswerable",
                            "correct_refusals");
                }
            }
        }
    }

    private static void checkDomain(JsonNode domain) {
        fields(domain, Set.of("arms", "document_results", "inference", "attribution"), "domain", "documents", "wins",
                "losses", "ties", "paired", "missing", "delta", "planned", "questions");
        for (var arm : array(domain, "arms")) {
            fields(arm, Set.of(), "arm_code", "answerable", "judged", "correct", "pass_rate", "unanswerable",
                    "correct_refusals", "primary", "adapter_id", "config_digest", "worker_identity_digest", "queries",
                    "failed", "needs_review", "unavailable", "evidence_observed", "evidence_coverage",
                    "query_tokens", "tokens_per_query");
        }
        for (var document : array(domain, "document_results")) {
            fields(document, Set.of("arms"), "member_id", "planned", "paired", "missing", "questions", "delta");
            for (var arm : array(document, "arms")) {
                fields(arm, Set.of(), "arm_code", "run_id", "answerable", "judged", "correct", "pass_rate",
                        "unanswerable", "correct_refusals");
            }
        }
        var inference = domain.path("inference");
        fields(inference, Set.of("reasons"), "status", "effect", "complete_documents", "minimum_documents",
                "minimum_gain", "evidence_coverage", "lower", "upper", "p_value", "adjusted_p_value");
        for (var reason : array(inference, "reasons")) {
            require(reason.isTextual() && reason.asText().matches("[A-Z_]{1,64}"), 409, "ARTIFACT_INVALID");
        }
        var attribution = domain.path("attribution");
        fields(attribution, Set.of("stages"), "scope", "paired", "upstream_differences", "unavailable",
                "unverified_control", "less_context_loss", "more_context_loss");
        for (var stage : array(attribution, "stages")) {
            fields(stage, Set.of(), "stage", "matched", "different", "unavailable", "comparable");
        }
    }

    private static JsonNode array(JsonNode node, String key) {
        require(node.path(key).isArray(), 409, "ARTIFACT_INVALID");
        return node.get(key);
    }

    private static void fields(JsonNode node, Set<String> nested, String... scalars) {
        require(node.isObject() && node.size() == scalars.length + nested.size()
                && nested.stream().allMatch(node::has), 409, "ARTIFACT_INVALID");
        for (var key : scalars) {
            require(node.path(key).isValueNode(), 409, "ARTIFACT_INVALID");
        }
    }
}
