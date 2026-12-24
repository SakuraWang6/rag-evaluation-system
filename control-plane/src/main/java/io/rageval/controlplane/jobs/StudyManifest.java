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
import java.util.ArrayList;
import java.util.HashMap;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.TreeSet;
import java.util.UUID;
import java.util.concurrent.CancellationException;
import org.springframework.stereotype.Component;

/** Build the full matrix from the custodian's catalog. No caller-supplied release or plan bytes. */
@Component
class StudyManifest {
    private final JobStore store;
    private final JobAdmission admission;
    private final PythonClient python;
    private final StudyQualification qualification;
    private final SuiteCatalog catalog;

    StudyManifest(JobStore store, JobAdmission admission, PythonClient python, StudyQualification qualification,
                  SuiteCatalog catalog) {
        this.catalog = catalog;
        this.store = store;
        this.admission = admission;
        this.python = python;
        this.qualification = qualification;
    }

    static String fingerprint(JsonNode manifest) {
        byte[] encoded = CanonicalJson.bytes(manifest);
        ReportCapacity.checkManifestSize(encoded.length);
        return ServiceTokens.digest(encoded);
    }

    ObjectNode build(UUID study, String owner, JsonNode request) {
        var protocol = StudyProtocol.requested(request);
        var pair = protocol.pair();
        JsonNode analysis = request.path("analysis").deepCopy();
        JsonNode execution = request.path("execution_policy");
        JsonNode batches = request.path("plan_batches");
        int size = 5 + (batches.isMissingNode() ? 0 : 1);
        require(request.size() == size && request.path("suite_ids").isArray() && !request.path("suite_ids").isEmpty()
                && (batches.isMissingNode() || batches.isObject() && batches.size() == request.get("suite_ids").size())
                && request.path("arm_codes").isArray() && analysis.isObject() && execution.isObject(),
                422, "INVALID_STUDY");
        require(!analysis.has("protocol"), 422, "INVALID_ANALYSIS");
        ((ObjectNode) analysis).set("protocol", protocol.definition());
        protocol.validateAnalysis(analysis);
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
            var row = selectedBatch(suite, batches);
            UUID batch = (UUID) row.get("batch_id");
            UUID pool = (UUID) row.get("pool_id");
            require(pool != null && pools.add(pool), 409, "INELIGIBLE_SUITE");
            var frozen = suites.addObject().put("suite_id", suite.toString()).put("pool_id", pool.toString())
                    .put("batch_id", batch.toString()).put("revision", (int) row.get("revision"))
                    .put("domain", row.get("domain").toString()).put("manifest_digest", row.get("manifest_digest").toString());
            frozen.put("source_dataset", row.get("source_dataset").toString())
                    .put("synthetic_source", (boolean) row.get("synthetic_source"));
            var members = store.jdbc.queryForList("""
                    SELECT member_id,family_key FROM suite_members WHERE suite_id=? ORDER BY member_id
                    """, suite);
            require(!members.isEmpty(), 409, "EMPTY_SUITE");
            frozen.put("family_count", members.size());
            var byMember = new HashMap<UUID, Map<String, JsonNode>>();
            store.jdbc.query("""
                    SELECT member_id,arm_code,expected FROM suite_plans WHERE batch_id=? AND suite_id=?
                    """, rs -> {
                if (codes.contains(rs.getString(2))) {
                    byMember.computeIfAbsent(rs.getObject(1, UUID.class), ignored -> new HashMap<>())
                            .put(rs.getString(2), store.json(rs.getString(3)));
                }
            }, batch, suite);
            int primaryFamilies = 0;
            for (var memberRow : members) {
                UUID member = (UUID) memberRow.get("member_id");
                require(families.add(memberRow.get("family_key").toString()), 409, "DUPLICATE_FAMILY");
                var choices = byMember.get(member);
                require(choices != null && choices.keySet().equals(codes), 409, "INCOMPLETE_MATRIX");
                var baseline = choices.get(pair.getFirst());
                protocol.validatePair(baseline, choices.get(pair.getLast()));
                var scope = baseline.path("primary_scope");
                var count = scope.path("answerable_cases");
                require(scope.size() == 2 && count.isInt() && count.intValue() >= 0
                        && count.intValue() <= baseline.path("case_ids").size()
                        && scope.path("scope_digest").asText().matches("sha256:[0-9a-f]{64}"),
                        409, "INVALID_PRIMARY_SCOPE");
                if (count.intValue() > 0) {
                    primaryFamilies++;
                }
                for (String code : codes) {
                    var plan = choices.get(code);
                    var config = digest(plan, "config_digest");
                    require(!configs.has(code) || configs.get(code).asText().equals(config), 409, "CONFIG_DRIFT");
                    configs.put(code, config);
                    for (String key : List.of("seed", "repetitions", "case_ids", "primary_scope", "formal_latency", "warmup_queries")) {
                        require(baseline.path(key).equals(plan.path(key)), 409, "UNPAIRED_PLAN");
                    }
                    var item = plans.addObject().put("suite_id", suite.toString()).put("member_id", member.toString())
                            .put("batch_id", batch.toString()).put("arm_code", code);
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
            frozen.put("primary_family_count", primaryFamilies)
                    .put("refusal_only_family_count", members.size() - primaryFamilies);
        }
        var identities = new HashSet<String>();
        configs.forEach(value -> require(identities.add(value.asText()), 409, "DUPLICATE_CONFIGURATION"));
        ReportCapacity.check(manifest);
        qualification.qualify(manifest);
        StudyComparison.project(manifest);
        return manifest.put("queries", queries).put("prepare_upper_bound", preparations);
    }

    private Map<String, Object> selectedBatch(UUID suite, JsonNode batches) {
        var rows = store.jdbc.queryForList("""
                SELECT s.*,b.batch_id,b.source_dataset,b.synthetic_source FROM benchmark_suites s JOIN suite_plan_batches b USING(suite_id)
                WHERE s.suite_id=?
                """, suite);
        require(!rows.isEmpty(), 404, "SUITE_NOT_FOUND");
        if (batches.isMissingNode()) {
            require(rows.size() == 1, 409, "PLAN_BATCH_REQUIRED");
            return rows.getFirst();
        }
        UUID selected = uuid(batches, suite.toString());
        return rows.stream().filter(row -> selected.equals(row.get("batch_id"))).findFirst()
                .orElseThrow(() -> new GatewayException(409, "PLAN_BATCH_MISMATCH"));
    }

    void revalidate(JsonNode manifest) {
        StudyProtocol.frozen(manifest.required("analysis"));
        ReportCapacity.check(manifest);
        StudyQualification.verifyHoldout(manifest);
        StudyComparison.project(manifest);
        qualification.verifyRoutes(manifest);
        try {
            var suiteDigests = new ArrayList<String>();
            for (var suite : manifest.required("suites")) {
                suiteDigests.add(digest(suite, "manifest_digest").substring("sha256:".length()));
                catalog.verify(suite, !"PUBLIC_HOLDOUT".equals(
                        manifest.at("/analysis/inference/data_kind").textValue()));
            }
            var plans = manifest.required("plans");
            var ids = new ArrayList<String>(plans.size());
            plans.forEach(item -> ids.add(field(item.required("expected"), "experiment_id")));
            python.resolveEach(ids, suiteDigests, (index, actual) ->
                    require(actual.equals(plans.get(index).required("expected")), 409, "PLAN_DRIFT"));
        } catch (IOException | CancellationException unavailable) {
            throw new GatewayException(503, "ENGINE_UNAVAILABLE");
        }
    }
}
