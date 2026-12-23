package io.rageval.controlplane.jobs;

import static io.rageval.controlplane.jobs.Job.digest;
import static io.rageval.controlplane.jobs.Job.field;
import static io.rageval.controlplane.jobs.Job.require;
import static io.rageval.controlplane.jobs.Job.uuid;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import io.rageval.controlplane.api.GatewayException;
import io.rageval.controlplane.gateway.CanonicalJson;
import java.io.IOException;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.TreeMap;
import java.util.TreeSet;
import java.util.UUID;
import org.springframework.stereotype.Component;

/** Build the full matrix from the custodian's catalog. No caller-supplied release or plan bytes. */
@Component
class StudyManifest {
    private final JobStore store;
    private final JobAdmission admission;
    private final PythonClient python;
    private final StudyQualification qualification;

    StudyManifest(JobStore store, JobAdmission admission, PythonClient python, StudyQualification qualification) {
        this.store = store;
        this.admission = admission;
        this.python = python;
        this.qualification = qualification;
    }

    static String fingerprint(JsonNode manifest) {
        return ServiceTokens.digest(CanonicalJson.bytes(manifest));
    }

    ObjectNode build(UUID study, String owner, JsonNode request) {
        var protocol = StudyProtocol.requested(request);
        var pair = protocol.pair();
        JsonNode analysis = request.path("analysis").deepCopy();
        JsonNode execution = request.path("execution_policy");
        require(request.size() == (request.has("protocol_version") ? 5 : 4) && request.path("suite_ids").isArray() && !request.path("suite_ids").isEmpty()
                && request.path("arm_codes").isArray() && analysis.isObject() && execution.isObject(),
                422, "INVALID_STUDY");
        validateAnalysis(analysis, protocol);
        ((ObjectNode) analysis).set("protocol", protocol.definition());
        require(execution.size() == 4 && execution.path("share_index").isBoolean()
                && execution.path("allowed_models").isArray() && execution.hasNonNull("concurrency")
                && execution.path("failure_policy").isTextual(), 422, "INVALID_POLICY");
        Set<String> codes = new TreeSet<>();
        for (var code : request.get("arm_codes")) {
            require(code.isTextual() && protocol.supports(code.asText()) && codes.add(code.asText()),
                    422, "INVALID_ARM");
        }
        require(codes.containsAll(pair), 422, "PAIR_REQUIRED");
        var manifest = store.mapper.createObjectNode().put("study_id", study.toString()).put("owner_id", owner);
        manifest.set("analysis", analysis);
        manifest.set("execution_policy", execution);
        var suites = manifest.putArray("suites");
        var plans = manifest.putArray("plans");
        var configs = manifest.putObject("arms");
        var pools = new HashSet<UUID>();
        var families = new HashSet<String>();
        var selected = new TreeSet<UUID>();
        for (JsonNode value : request.get("suite_ids")) {
            require(selected.add(uuid(value.asText())), 422, "DUPLICATE_SUITE");
        }
        long queries = 0, preparations = 0;
        for (UUID suite : selected) {
            var catalog = store.jdbc.queryForList("SELECT * FROM benchmark_suites WHERE suite_id=?", suite);
            require(!catalog.isEmpty(), 404, "SUITE_NOT_FOUND");
            var row = catalog.getFirst();
            UUID pool = (UUID) row.get("pool_id");
            require(pool != null && pools.add(pool), 409, "INELIGIBLE_SUITE");
            suites.addObject().put("suite_id", suite.toString()).put("pool_id", pool.toString())
                    .put("domain", row.get("domain").toString()).put("manifest_digest", row.get("manifest_digest").toString());
            var members = store.jdbc.queryForList("""
                    SELECT member_id,family_key FROM suite_members WHERE suite_id=? ORDER BY member_id
                    """, suite);
            require(!members.isEmpty(), 409, "EMPTY_SUITE");
            for (var memberRow : members) {
                UUID member = (UUID) memberRow.get("member_id");
                require(families.add(memberRow.get("family_key").toString()), 409, "DUPLICATE_FAMILY");
                Map<String, JsonNode> choices = new TreeMap<>();
                store.jdbc.query("SELECT arm_code,expected FROM suite_plans WHERE member_id=?", rs -> {
                    choices.put(rs.getString(1), store.json(rs.getString(2)));
                }, member);
                require(choices.keySet().containsAll(codes), 409, "INCOMPLETE_MATRIX");
                protocol.validatePair(choices.get(pair.getFirst()), choices.get(pair.getLast()));
                for (String code : codes) {
                    var plan = choices.get(code);
                    var config = digest(plan, "config_digest");
                    require(!configs.has(code) || configs.get(code).asText().equals(config), 409, "CONFIG_DRIFT");
                    configs.put(code, config);
                    for (String key : List.of("seed", "repetitions", "case_ids", "formal_latency", "warmup_queries")) {
                        require(choices.get(pair.getFirst()).path(key).equals(plan.path(key)), 409, "UNPAIRED_PLAN");
                    }
                    var item = plans.addObject().put("suite_id", suite.toString()).put("member_id", member.toString())
                            .put("arm_code", code);
                    item.set("expected", plan);
                    var policy = item.putObject("policy");
                    for (String key : List.of("concurrency", "failure_policy", "allowed_models")) {
                        policy.set(key, execution.get(key));
                    }
                    policy.set("formal_latency", plan.get("formal_latency"));
                    policy.set("warmup_queries", plan.get("warmup_queries"));
                    if (execution.get("share_index").asBoolean() && pair.contains(code)) {
                        policy.putObject("index_snapshot").put("group_id", member.toString())
                                .putArray("experiment_ids").add(field(choices.get(pair.getFirst()), "experiment_id"))
                                .add(field(choices.get(pair.getLast()), "experiment_id"));
                    } else if (plan.path("research").path("synthetic").asBoolean(false)) {
                        policy.putObject("index_snapshot").put("group_id", member + ":" + code)
                                .putArray("experiment_ids").add(field(plan, "experiment_id"));
                    }
                    queries += admission.validate(plan, policy);
                    preparations += plan.get("repetitions").asInt();
                }
            }
        }
        var identities = new HashSet<String>();
        configs.forEach(value -> require(identities.add(value.asText()), 409, "DUPLICATE_CONFIGURATION"));
        qualification.qualify(manifest);
        return manifest.put("queries", queries).put("prepare_upper_bound", preparations);
    }

    private void validateAnalysis(JsonNode analysis, StudyProtocol protocol) {
        require(analysis.size() == 7 && analysis.path("exclusions").isArray()
                && String.join(":", protocol.pair()).equals(field(analysis, "paired_comparison"))
                && "answer_pass_rate".equals(field(analysis, "primary_metric")), 422, "INVALID_ANALYSIS");
        for (String name : List.of("scoring_rubric", "uncertainty", "correction")) {
            field(analysis, name);
        }
        for (var exclusion : analysis.get("exclusions")) {
            require(exclusion.isTextual() && !exclusion.asText().isBlank(), 422, "INVALID_EXCLUSION");
        }
        if (analysis.has("inference")) {
            validateInference(analysis);
            return;
        }
        var limits = analysis.path("thresholds");
        require(limits.size() == 2, 422, "INVALID_THRESHOLDS");
        for (String name : List.of("minimum_gain", "evidence_coverage")) {
            var value = limits.path(name);
            require(value.isNumber() && value.asDouble() >= 0 && value.asDouble() <= 1, 422, "INVALID_THRESHOLDS");
        }
    }

    private void validateInference(JsonNode analysis) {
        var plan = analysis.path("inference");
        var rules = plan.path("domains");
        require(plan.isObject() && plan.size() == 9 && rules.isObject() && !rules.isEmpty()
                && "document-bootstrap/1".equals(field(plan, "version"))
                && Set.of("SYNTHETIC", "PUBLIC_HOLDOUT").contains(field(plan, "data_kind"))
                && "centered_bootstrap_greater".equals(field(plan, "primary_test"))
                && "registered_domains".equals(field(plan, "correction_scope"))
                && "complete_pairs".equals(field(plan, "missing_policy"))
                && "v1".equals(field(analysis, "scoring_rubric"))
                && "document_bootstrap".equals(field(analysis, "uncertainty"))
                && "holm".equals(field(analysis, "correction"))
                && analysis.path("exclusions").isEmpty(), 422, "INVALID_INFERENCE_PLAN");
        decimal(plan, "confidence_level", 0.90, 0.99);
        integer(plan, "resamples", 1000, 100_000);
        integer(plan, "seed", 0, Integer.MAX_VALUE);
        rules.fields().forEachRemaining(entry -> {
            var rule = entry.getValue();
            require(entry.getKey().matches("[A-Za-z0-9_-]{1,80}") && rule.isObject() && rule.size() == 3,
                    422, "INVALID_DOMAIN_RULE");
            integer(rule, "minimum_documents", 2, 1_000_000);
            decimal(rule, "minimum_gain", 0, 1);
            decimal(rule, "evidence_coverage", 0, 1);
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

    void revalidate(JsonNode manifest) {
        StudyProtocol.frozen(manifest.required("analysis"));
        qualification.verifyRoutes(manifest);
        try {
            for (var item : manifest.required("plans")) {
                var expected = item.required("expected");
                require(python.resolve(field(expected, "experiment_id")).equals(expected), 409, "PLAN_DRIFT");
            }
        } catch (IOException unavailable) {
            throw new GatewayException(503, "ENGINE_UNAVAILABLE");
        }
    }
}
