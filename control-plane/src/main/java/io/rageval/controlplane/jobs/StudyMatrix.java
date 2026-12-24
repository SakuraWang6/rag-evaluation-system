package io.rageval.controlplane.jobs;

import static io.rageval.controlplane.jobs.Job.digest;
import static io.rageval.controlplane.jobs.Job.field;
import static io.rageval.controlplane.jobs.Job.require;
import static io.rageval.controlplane.jobs.Job.uuid;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.JsonNodeFactory;
import com.fasterxml.jackson.databind.node.ObjectNode;
import io.rageval.controlplane.api.GatewayException;
import java.util.HashMap;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.UUID;
import org.springframework.stereotype.Component;

/** Local, read-only validation of the entire frozen study. No catalog, route or engine calls. */
@Component
class StudyMatrix {
    private static final List<String> PAIRED = List.of(
            "seed", "repetitions", "case_ids", "primary_scope", "formal_latency", "warmup_queries",
            "release_id", "release_digest");
    private final JobAdmission admission;

    StudyMatrix(JobAdmission admission) {
        this.admission = admission;
    }

    record Checked(ObjectNode comparison, String classification, long queries, long preparations) {}

    ObjectNode forRead(JsonNode manifest) {
        try {
            return validateFrozen(manifest);
        } catch (GatewayException conflict) {
            return StudyComparison.conflict(conflict);
        }
    }

    ObjectNode validateFrozen(JsonNode manifest) {
        var checked = check(manifest, StudyProtocol.frozen(manifest.path("analysis")));
        require(checked.classification().equals(manifest.path("classification").textValue())
                && matches(manifest.path("queries"), checked.queries())
                && matches(manifest.path("prepare_upper_bound"), checked.preparations()), 409, "CONFIG_DRIFT");
        return checked.comparison();
    }

    private static boolean matches(JsonNode value, long expected) {
        return value.isIntegralNumber() && value.canConvertToLong() && value.longValue() == expected;
    }

    static void checkExecution(JsonNode execution) {
        require(execution.isObject() && execution.size() == 4 && execution.path("share_index").isBoolean()
                && execution.path("allowed_models").isArray() && execution.path("concurrency").isInt()
                && Set.of("fail", "unavailable").contains(execution.path("failure_policy").asText()),
                422, "INVALID_POLICY");
    }

    /** Derive the only policy that the recorded selection can authorize. Never repair a stored policy. */
    static ObjectNode policy(JsonNode execution, StudyProtocol protocol, String member, String code,
                             Map<String, JsonNode> choices) {
        var plan = choices.get(code);
        var pair = protocol.pair();
        var policy = JsonNodeFactory.instance.objectNode();
        for (String key : List.of("concurrency", "failure_policy", "allowed_models")) {
            policy.set(key, execution.get(key));
        }
        policy.set("formal_latency", plan.get("formal_latency"));
        policy.set("warmup_queries", plan.get("warmup_queries"));
        var research = plan.path("research");
        require(research.path("synthetic").isBoolean(), 409, "MIXED_OR_UNVERIFIED_STUDY");
        boolean synthetic = research.get("synthetic").booleanValue();
        if (!synthetic) {
            policy.set("allowed_models", research.get("required_models"));
            policy.set("model_profile", protocol.role(code).required("metering"));
        }
        if (execution.path("share_index").booleanValue() && pair.contains(code)) {
            policy.putObject("index_snapshot").put("group_id", member)
                    .putArray("experiment_ids").add(field(choices.get(pair.getFirst()), "experiment_id"))
                    .add(field(choices.get(pair.getLast()), "experiment_id"));
        } else if (synthetic) {
            policy.putObject("index_snapshot").put("group_id", member + ":" + code)
                    .putArray("experiment_ids").add(field(plan, "experiment_id"));
        }
        return policy;
    }

    /** approved_study_plans binds the shared analysis to every arm. Compare effective
     * policies without overwriting a conflicting value or changing the registration. */
    private static ObjectNode dispatchPolicy(JsonNode policy, JsonNode analysis) {
        require(policy.isObject(), 422, "INVALID_POLICY");
        var result = JsonNodeFactory.instance.objectNode();
        result.set("analysis", analysis);
        return result.setAll((ObjectNode) policy);
    }

    private record Member(String suite, String id) {
        static Member of(JsonNode row) {
            return new Member(field(row, "suite_id"), uuid(row, "member_id").toString());
        }
    }

    private static Set<String> armCodes(JsonNode arms, StudyProtocol protocol) {
        var codes = new HashSet<String>();
        var configs = new HashSet<String>();
        arms.fieldNames().forEachRemaining(code -> {
            require(protocol.supports(code), 422, "INVALID_ARM");
            require(configs.add(digest(arms, code)), 409, "DUPLICATE_CONFIGURATION");
            codes.add(code);
        });
        require(codes.containsAll(protocol.pair()), 409, "INCOMPLETE_MATRIX");
        return codes;
    }

    private static Map<String, JsonNode> suites(JsonNode selected) {
        var suites = new HashMap<String, JsonNode>();
        var pools = new HashSet<UUID>();
        var digests = new HashSet<String>();
        long documents = 0;
        require(selected.isArray() && !selected.isEmpty(), 409, "INCOMPLETE_MATRIX");
        for (var suite : selected) {
            String id = uuid(suite, "suite_id").toString();
            require(pools.add(uuid(suite, "pool_id")), 409, "INELIGIBLE_SUITE");
            uuid(suite, "batch_id");
            require(digests.add(digest(suite, "manifest_digest")), 422, "INVALID_SUITE");
            StudyQualification.primaryFamilies(suite);
            documents += suite.path("family_count").longValue();
            require(documents <= ReportCapacity.MAX_DOCUMENTS, 422, "REPORT_CAPACITY_EXCEEDED");
            require(suites.putIfAbsent(id, suite) == null, 409, "INCOMPLETE_MATRIX");
            require(Set.of("qasper", "tatqa").contains(suite.path("source_dataset").asText())
                    && suite.path("revision").isInt() && suite.get("revision").intValue() > 0,
                    409, "UNVERIFIED_DOMAIN");
        }
        return suites;
    }

    private record Publication(String key, String digest, int count) {
        static Publication read(JsonNode row, JsonNode suite, int armCount) {
            var plan = row.path("expected");
            field(plan, "plan_ref");
            field(plan, "release_id");
            Job.digest(plan, "plan_digest");
            Job.digest(plan, "system_digest");
            var binding = plan.path("suite_binding");
            // A publication may contain extra reference arms omitted from this study.
            var count = binding.path("plan_count");
            require("sealed_test".equals(plan.path("split").textValue())
                    && row.path("arm_code").equals(binding.path("arm_code"))
                    && suite.path("revision").equals(binding.path("revision"))
                    && suite.path("manifest_digest").asText().equals(SuiteCatalog.pin(binding, "manifest_digest"))
                    && count.isInt() && count.intValue() >= armCount * suite.path("family_count").longValue(),
                    409, "SUITE_BINDING_DRIFT");
            return new Publication(field(binding, "suite_key"), Job.digest(binding, "batch_digest"), count.intValue());
        }
    }

    Checked check(JsonNode manifest, StudyProtocol protocol) {
        var execution = manifest.path("execution_policy");
        checkExecution(execution);
        ReportCapacity.check(manifest);
        var codes = armCodes(manifest.path("arms"), protocol);
        var suites = suites(manifest.path("suites"));
        var comparison = StudyComparison.project(manifest, protocol);
        // Reconstruct per-member rows by identity. A role may repeat across members,
        // but never twice in the same member or against another suite publication.
        var members = new HashMap<Member, Map<String, JsonNode>>();
        var publications = new HashMap<String, Publication>();
        var experiments = new HashSet<String>();
        long queries = 0, preparations = 0;
        for (var row : manifest.path("plans")) {
            var member = Member.of(row);
            require(experiments.add(field(row.path("expected"), "experiment_id")), 422, "INVALID_PLAN_REFERENCE");
            var suite = suites.get(member.suite());
            require(suite != null && suite.path("batch_id").equals(row.path("batch_id")), 409, "INCOMPLETE_MATRIX");
            var publication = Publication.read(row, suite, codes.size());
            var previous = publications.putIfAbsent(member.suite(), publication);
            require(previous == null || previous.equals(publication), 409, "SUITE_BINDING_DRIFT");
            var choices = members.computeIfAbsent(member, ignored -> new HashMap<>());
            require(choices.putIfAbsent(field(row, "arm_code"), row.path("expected")) == null, 409, "INCOMPLETE_MATRIX");
            queries += admission.validate(row.path("expected"), row.path("policy"));
            require(row.at("/expected/research/synthetic").isBoolean(), 409, "MIXED_OR_UNVERIFIED_STUDY");
            preparations += row.path("expected").path("repetitions").longValue();
        }

        var totals = new HashMap<String, Integer>();
        var primary = new HashMap<String, Integer>();
        var memberIds = new HashSet<String>();
        members.forEach((member, choices) -> {
            require(memberIds.add(member.id()) && choices.keySet().equals(codes), 409, "INCOMPLETE_MATRIX");
            totals.merge(member.suite(), 1, Integer::sum);
            if (validateMember(choices, protocol) > 0) {
                primary.merge(member.suite(), 1, Integer::sum);
            }
        });
        suites.forEach((id, suite) -> require(suite.path("family_count").intValue() == totals.getOrDefault(id, 0)
                && StudyQualification.primaryFamilies(suite) == primary.getOrDefault(id, 0), 409, "INVALID_PRIMARY_SCOPE"));
        var analysis = manifest.path("analysis");
        for (var row : manifest.path("plans")) {
            var member = Member.of(row);
            var expected = policy(execution, protocol, member.id(), field(row, "arm_code"), members.get(member));
            require(dispatchPolicy(expected, analysis).equals(dispatchPolicy(row.path("policy"), analysis)),
                    422, "INVALID_POLICY");
        }
        return new Checked(comparison, StudyQualification.classify(manifest, protocol), queries, preparations);
    }

    private static int validateMember(Map<String, JsonNode> choices, StudyProtocol protocol) {
        var pair = protocol.pair();
        var left = choices.get(pair.getFirst());
        var right = choices.get(pair.getLast());
        int applicable = StudyQualification.answerableCases(left);
        String source = SuiteCatalog.pin(left, "source_sha256");
        boolean formal = !left.path("research").path("synthetic").asBoolean();
        for (var plan : choices.values()) {
            require(source.equals(SuiteCatalog.pin(plan, "source_sha256")), 409, "UNPAIRED_PLAN");
            for (String key : PAIRED) {
                require(left.path(key).equals(plan.path(key)), 409, "UNPAIRED_PLAN");
            }
            if (formal) {
                require(field(left.path("research"), "generation_model").equals(
                        field(plan.path("research"), "generation_model")), 409, "GENERATION_MODEL_DRIFT");
            }
        }
        protocol.validatePair(left, right);
        if (formal) {
            StudyQualification.checkPair(left, right, protocol);
        }
        return applicable;
    }
}
