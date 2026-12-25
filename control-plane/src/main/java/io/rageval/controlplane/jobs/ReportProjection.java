package io.rageval.controlplane.jobs;

import static io.rageval.controlplane.jobs.Job.require;

import com.fasterxml.jackson.databind.JsonNode;
import java.util.Set;

/** Only these fields may leave the trusted report service. Check every level before adding the case index. */
final class ReportProjection {
    private static final Set<String> LOCATION = Set.of("body_ordinal", "paragraph_index", "table_index",
            "row_index", "column_index", "text_start", "text_end");

    private static final String SUPPORT_REPORT = "managed-report/4";
    private static final Set<String> SUPPORT_REASONS = Set.of("answer_unavailable", "context_unobserved",
            "context_incomplete", "context_empty", "context_content_missing");

    private ReportProjection() {}

    static void check(JsonNode scope, JsonNode result) {
        for (String key : Set.of("study_id", "registration_id", "report_digest", "run_id", "case_id", "repetition")) {
            require(scope.path(key).equals(result.path(key)), 409, "ARTIFACT_INVALID");
        }
        boolean versioned = result.has("version");
        require(!versioned || Set.of("managed-report/2", "managed-report/3", SUPPORT_REPORT).contains(result.path("version").asText()),
                409, "ARTIFACT_INVALID");
        if (scope.has("run_id")) {
            checkCase(result, versioned);
        } else {
            checkSummary(result, versioned);
        }
    }

    private static void checkCase(JsonNode result, boolean versioned) {
        if (versioned) {
            if (SUPPORT_REPORT.equals(result.path("version").textValue())) {
                fields(result, Set.of("evidence", "stages", "comparison", "answer_support"), "study_id",
                        "registration_id", "report_digest", "run_id", "case_id", "repetition", "domain", "arm_code",
                        "question", "answer", "verdict", "version", "evidence_result");
                checkSupportCase(result);
            } else {
                fields(result, Set.of("evidence", "stages", "comparison"), "study_id", "registration_id", "report_digest",
                        "run_id", "case_id", "repetition", "domain", "arm_code", "question", "answer", "verdict", "version");
            }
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

    static void locations(JsonNode item) {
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
                checkDomain(domain, result.path("version").textValue());
            } else {
                fields(domain, Set.of("arms"), "domain", "documents", "wins", "losses", "ties", "paired", "missing", "delta");
                for (var arm : array(domain, "arms")) {
                    fields(arm, Set.of(), "arm_code", "answerable", "judged", "correct", "pass_rate", "unanswerable",
                            "correct_refusals");
                }
            }
        }
    }

    private static void checkDomain(JsonNode domain, String version) {
        boolean current = !"managed-report/2".equals(version);
        var nested = Set.of("arms", "document_results", "inference", "attribution");
        if (current) {
            fields(domain, nested, "domain", "documents", "wins", "losses", "ties", "paired", "missing", "delta",
                    "planned", "questions", "primary_documents", "refusal_only_documents");
        } else {
            fields(domain, nested, "domain", "documents", "wins", "losses", "ties", "paired", "missing", "delta",
                    "planned", "questions");
        }
        for (var arm : array(domain, "arms")) {
            if (current) {
                checkArm(arm, count(domain, "planned"), SUPPORT_REPORT.equals(version));
            } else {
                fields(arm, Set.of(), "arm_code", "answerable", "judged", "correct", "pass_rate", "unanswerable",
                        "correct_refusals", "primary", "adapter_id", "config_digest", "worker_identity_digest", "queries",
                        "failed", "needs_review", "unavailable", "evidence_observed", "evidence_coverage",
                        "query_tokens", "tokens_per_query");
            }
        }
        int applicable = 0;
        int complete = 0;
        long planned = 0;
        long paired = 0;
        var documents = array(domain, "document_results");
        for (var document : documents) {
            fields(document, Set.of("arms"), "member_id", "planned", "paired", "missing", "questions", "delta");
            if (current) {
                long n = count(document, "planned");
                long actual = count(document, "paired");
                require(n == actual + count(document, "missing") && ((n > 0 && n == actual)
                        ? document.path("delta").isNumber() : document.path("delta").isNull()), 409, "ARTIFACT_INVALID");
                planned += n;
                paired += actual;
                if (n > 0) {
                    applicable++;
                    if (n == actual) {
                        complete++;
                    }
                }
            }
            for (var arm : array(document, "arms")) {
                fields(arm, Set.of(), "arm_code", "run_id", "answerable", "judged", "correct", "pass_rate",
                        "unanswerable", "correct_refusals");
            }
        }
        var inference = domain.path("inference");
        fields(inference, Set.of("reasons"), "status", "effect", "complete_documents", "minimum_documents",
                "minimum_gain", current ? "minimum_evidence_observation_rate" : "evidence_coverage",
                "lower", "upper", "p_value", "adjusted_p_value");
        if (current) {
            require(count(domain, "documents") == documents.size()
                    && count(domain, "primary_documents") == applicable
                    && count(domain, "refusal_only_documents") == documents.size() - applicable
                    && count(inference, "complete_documents") == complete
                    && count(domain, "planned") == planned && count(domain, "paired") == paired
                    && count(domain, "missing") == planned - paired, 409, "ARTIFACT_INVALID");
        }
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

    private static void checkArm(JsonNode arm, long planned, boolean withSupport) {
        var nested = withSupport ? Set.of("evidence_unavailable_reasons", "answer_support")
                : Set.of("evidence_unavailable_reasons");
        fields(arm, nested, "arm_code", "answerable", "judged", "correct",
                "pass_rate", "unanswerable", "correct_refusals", "primary", "adapter_id", "config_digest",
                "worker_identity_digest", "queries", "failed", "needs_review", "unavailable", "evidence_observed",
                "evidence_observation_rate", "evidence_complete", "evidence_partial", "evidence_missing",
                "evidence_complete_rate", "evidence_unavailable", "query_tokens", "tokens_per_query");
        var reasons = arm.path("evidence_unavailable_reasons");
        require(reasons.isObject(), 409, "ARTIFACT_INVALID");
        var allowed = Set.of("execution_failed", "no_trace", "unlocalized");
        long unavailable = 0;
        for (var entries = reasons.fieldNames(); entries.hasNext();) {
            String key = entries.next();
            require(allowed.contains(key), 409, "ARTIFACT_INVALID");
            unavailable += count(reasons, key);
        }
        long observed = count(arm, "evidence_observed");
        long hits = count(arm, "evidence_complete");
        require(count(arm, "answerable") == planned && planned + count(arm, "unanswerable") == count(arm, "queries")
                && hits + count(arm, "evidence_partial") + count(arm, "evidence_missing") == observed
                && count(arm, "evidence_unavailable") == unavailable && observed + unavailable == planned,
                409, "ARTIFACT_INVALID");
        rate(arm.path("evidence_observation_rate"), observed, planned);
        rate(arm.path("evidence_complete_rate"), hits, observed);
        if (withSupport) {
            checkSupportCounts(arm, reasons);
        }
    }

    private static void checkSupportCounts(JsonNode arm, JsonNode evidenceReasons) {
        long queries = count(arm, "queries");
        var support = arm.path("answer_support");
        fields(support, Set.of("coverage", "counts"));
        var counts = support.path("counts");
        fields(counts, Set.of(), "supported", "unsupported", "needs_review", "not_reviewed");
        long supported = count(counts, "supported");
        long judged = supported + count(counts, "unsupported");
        long unreviewed = count(counts, "not_reviewed");
        var coverage = support.path("coverage");
        fields(coverage, Set.of("unavailable_reasons"), "eligible", "judged", "supported_rate");
        var reasons = coverage.path("unavailable_reasons");
        require(reasons.isObject(), 409, "ARTIFACT_INVALID");
        long unavailable = 0;
        for (var entries = reasons.fieldNames(); entries.hasNext();) {
            String key = entries.next();
            require(SUPPORT_REASONS.contains(key), 409, "ARTIFACT_INVALID");
            unavailable += count(reasons, key);
        }
        require(judged + count(counts, "needs_review") + unreviewed == queries
                && judged == count(coverage, "judged") && unavailable <= unreviewed
                && count(coverage, "eligible") + unavailable == queries, 409, "ARTIFACT_INVALID");
        // Evidence covers answerable trials only. Support covers every trial,
        // so missing traces and failed executions give lower bounds here.
        long failed = count(arm, "failed");
        long noAnswer = reasons.path("answer_unavailable").asLong();
        long noContext = reasons.path("context_unobserved").asLong();
        long failedAnswerable = evidenceReasons.path("execution_failed").asLong();
        long noTrace = evidenceReasons.path("no_trace").asLong();
        // Failed refusal trials use a missing answer too. They cannot account
        // for an unrelated answerable trial that has no generation trace.
        require(failedAnswerable <= failed && failed - failedAnswerable <= count(arm, "unanswerable")
                && failed <= noAnswer && noAnswer == count(arm, "unavailable")
                && failed + noTrace <= noAnswer + noContext, 409, "ARTIFACT_INVALID");
        rate(coverage.path("supported_rate"), supported, judged);
    }

    private static void checkSupportCase(JsonNode result) {
        var support = result.path("answer_support");
        fields(support, Set.of(), "unavailable_reason", "verdict", "source", "revision");
        var reason = support.path("unavailable_reason");
        var verdict = support.path("verdict");
        var source = support.path("source");
        long revision = count(support, "revision");
        String evidence = result.path("evidence_result").asText();
        require(Set.of("complete", "partial", "missing", "unlocalized", "no_trace", "execution_failed")
                .contains(evidence), 409, "ARTIFACT_INVALID");
        if (verdict.isNull()) {
            require(source.isNull() && revision == 0, 409, "ARTIFACT_INVALID");
        } else {
            require(reason.isNull() && revision > 0 && Set.of("human", "llm").contains(source.asText())
                    && Set.of("supported", "unsupported", "needs_review").contains(verdict.asText()),
                    409, "ARTIFACT_INVALID");
        }
        boolean noAnswer = "answer_unavailable".equals(reason.textValue());
        require(noAnswer == "unavailable".equals(result.path("verdict").asText())
                && (!"execution_failed".equals(evidence) || noAnswer)
                && (!"no_trace".equals(evidence) || noAnswer || "context_unobserved".equals(reason.textValue())),
                409, "ARTIFACT_INVALID");
        if (!reason.isNull()) {
            require(SUPPORT_REASONS.contains(reason.asText()), 409, "ARTIFACT_INVALID");
            return;
        }
        int contexts = 0;
        for (var stage : array(result, "stages")) {
            if ("context".equals(stage.path("stage").asText())) {
                contexts++;
                require("observed".equals(stage.path("observation_status").asText())
                        && "complete".equals(stage.path("completeness").asText())
                        && count(stage, "item_count") > 0, 409, "ARTIFACT_INVALID");
            }
        }
        require(contexts == 1, 409, "ARTIFACT_INVALID");
    }

    private static long count(JsonNode node, String name) {
        var value = node.path(name);
        require(value.isIntegralNumber() && value.canConvertToInt() && value.intValue() >= 0, 409, "ARTIFACT_INVALID");
        return value.longValue();
    }

    private static void rate(JsonNode node, long numerator, long denominator) {
        require(denominator == 0 ? node.isNull() : node.isNumber()
                && Math.abs(node.doubleValue() - (double) numerator / denominator) < 1e-12, 409, "ARTIFACT_INVALID");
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
