package io.rageval.controlplane.jobs;

import static io.rageval.controlplane.jobs.Job.field;
import static io.rageval.controlplane.jobs.Job.require;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import io.rageval.controlplane.api.GatewayException;
import java.io.IOException;
import java.util.HashSet;
import java.util.LinkedHashMap;
import java.util.Map;
import java.util.Set;
import java.util.UUID;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.stereotype.Component;
import org.springframework.transaction.annotation.Propagation;
import org.springframework.transaction.annotation.Transactional;

/** Freeze verified catalog references. No caller-supplied membership, pool or plan bytes. */
@Component
@Transactional(propagation = Propagation.MANDATORY)
class SuiteCatalog {
    private static final Set<String> ARM_CODES = StudyProtocol.knownCodes();
    private final JobStore store;
    private final JdbcTemplate jdbc;
    private final PythonClient python;

    SuiteCatalog(JobStore store, PythonClient python) {
        this.store = store;
        this.jdbc = store.jdbc;
        this.python = python;
    }

    ObjectNode create(UUID suiteId, JsonNode body, boolean replay) {
        if (replay) {
            return summary(suiteId);
        }
        String key = field(body, "suite_key");
        String digest = pin(body, "manifest_digest");
        JsonNode revision = body.path("revision");
        JsonNode plans = body.path("plans");
        require(body.size() == 4 && revision.isInt() && revision.intValue() > 0 && plans.isArray(),
                422, "INVALID_SUITE");
        ObjectNode suite;
        Map<String, Map<String, ObjectNode>> byRelease;
        try {
            suite = python.resolveSuite(key, revision.intValue(), digest.substring("sha256:".length()));
            require(key.equals(field(suite, "suite_key")) && revision.equals(suite.path("revision"))
                    && digest.equals(pin(suite, "manifest_digest")), 409, "SUITE_DRIFT");
            byRelease = resolvePlans(suite, plans);
        } catch (IOException unavailable) {
            throw new GatewayException(503, "ENGINE_UNAVAILABLE");
        }

        // Serialize first contact of a source across suites, even if two callers supplied
        // different family keys. No engine I/O or quota allocation while holding this lock.
        jdbc.execute("SELECT pg_advisory_xact_lock(9823415)");
        String split = field(suite, "split");
        UUID pool = bindPool(suite, split);
        require(jdbc.update("""
                INSERT INTO benchmark_suites (suite_id,suite_key,revision,domain,split,pool_id,manifest_digest)
                VALUES (?,?,?,?,?,?,?) ON CONFLICT DO NOTHING
                """, suiteId, key, revision.intValue(), field(suite, "domain"), split, pool, digest) == 1,
                409, "SUITE_CONFLICT");
        for (var member : suite.path("members")) {
            UUID id = bindMember(suiteId, split, pool, member);
            byRelease.get(field(member, "release_id")).forEach((arm, plan) -> jdbc.update("""
                    INSERT INTO suite_plans (member_id,arm_code,expected) VALUES (?,?,?::jsonb)
                    """, id, arm, plan.toString()));
        }
        return summary(suiteId);
    }

    private Map<String, Map<String, ObjectNode>> resolvePlans(JsonNode suite, JsonNode plans)
            throws IOException {
        var members = suite.path("members");
        String split = field(suite, "split");
        var batches = new HashSet<String>();
        require(members.isArray() && !members.isEmpty() && plans.size() >= 2L * members.size()
                && plans.size() <= (long) ARM_CODES.size() * members.size(), 422, "INVALID_ARM_COVERAGE");
        var byRelease = new LinkedHashMap<String, Map<String, ObjectNode>>();
        var experiments = new HashSet<String>();
        for (var reference : plans) {
            String experiment = field(reference, "experiment_id");
            String arm = field(reference, "arm_code");
            require(reference.size() == 2 && ARM_CODES.contains(arm) && experiments.add(experiment),
                    422, "INVALID_PLAN_REFERENCE");
            ObjectNode plan = python.resolve(experiment);
            require(experiment.equals(field(plan, "experiment_id")) && split.equals(field(plan, "split")),
                    409, "PLAN_DRIFT");
            if (plan.has("suite_binding")) {
                var binding = plan.path("suite_binding");
                require(field(suite, "suite_key").equals(field(binding, "suite_key"))
                        && suite.path("revision").equals(binding.path("revision"))
                        && pin(suite, "manifest_digest").equals(pin(binding, "manifest_digest"))
                        && arm.equals(field(binding, "arm_code")), 409, "SUITE_BINDING_DRIFT");
                batches.add(Job.digest(binding, "batch_digest"));
            } else {
                batches.add("legacy");
            }
            require(batches.size() == 1, 409, "MIXED_PLAN_BATCH");
            Job.digest(plan, "plan_digest");
            Job.digest(plan, "system_digest");
            Job.digest(plan, "config_digest");
            field(plan, "plan_ref");
            var arms = byRelease.computeIfAbsent(field(plan, "release_id"), ignored -> new LinkedHashMap<>());
            require(arms.putIfAbsent(arm, plan) == null, 422, "DUPLICATE_ARM");
        }
        Set<String> codes = byRelease.values().iterator().next().keySet();
        require(byRelease.size() == members.size() && StudyProtocol.supportedMatrix(codes),
                422, "INVALID_ARM_COVERAGE");
        var families = new HashSet<String>();
        var releases = new HashSet<String>();
        for (var member : members) {
            String release = field(member, "release_id");
            require(families.add(field(member, "family_key")) && releases.add(release), 409, "DUPLICATE_MEMBER");
            var arms = byRelease.get(release);
            require(arms != null && codes.equals(arms.keySet()), 422, "INVALID_ARM_COVERAGE");
            for (var plan : arms.values()) {
                require(pin(member, "release_digest").equals(pin(plan, "release_digest"))
                        && pin(member, "source_digest").equals(pin(plan, "source_sha256")), 409, "RELEASE_DRIFT");
            }
        }
        return byRelease;
    }

    private UUID bindPool(JsonNode suite, String split) {
        if (split.equals("dev")) {
            require(!suite.hasNonNull("pool_key") && !suite.hasNonNull("policy_digest"), 409, "INVALID_POOL");
            return null;
        }
        require(split.equals("sealed_test"), 422, "INVALID_SPLIT");
        String key = field(suite, "pool_key");
        String policy = pin(suite, "policy_digest");
        jdbc.update("""
                INSERT INTO holdout_pools (pool_key, policy_digest) VALUES (?,?) ON CONFLICT (pool_key) DO NOTHING
                """, key, policy);
        var matches = jdbc.queryForList("SELECT pool_id FROM holdout_pools WHERE pool_key=? AND policy_digest=?",
                UUID.class, key, policy);
        require(matches.size() == 1, 409, "POOL_POLICY_DRIFT");
        return matches.getFirst();
    }

    private UUID bindMember(UUID suite, String split, UUID pool, JsonNode member) {
        String family = field(member, "family_key");
        String release = field(member, "release_id");
        String source = pin(member, "source_digest");
        String digest = pin(member, "release_digest");
        jdbc.update("""
                INSERT INTO document_families (family_key,split,pool_id) VALUES (?,?,?)
                ON CONFLICT (family_key) DO NOTHING
                """, family, split, pool);
        require(jdbc.queryForObject("""
                SELECT EXISTS (SELECT FROM document_families
                    WHERE family_key=? AND split=? AND pool_id IS NOT DISTINCT FROM ?)
                AND NOT EXISTS (SELECT FROM suite_members
                    WHERE (family_key<>? AND (release_id=? OR source_digest=?))
                       OR (release_id=? AND (release_digest<>? OR source_digest<>?)))
                """, Boolean.class, family, split, pool, family, release, source, release, digest, source),
                409, "FAMILY_CONFLICT");
        return jdbc.queryForObject("""
                INSERT INTO suite_members (suite_id,family_key,release_id,release_digest,source_digest,
                                           mapping_digest,grouping_digest)
                VALUES (?,?,?,?,?,?,?) RETURNING member_id
                """, UUID.class, suite, family, release, digest, source, pin(member, "mapping_digest"),
                pin(member, "grouping_digest"));
    }

    ObjectNode available() {
        var result = store.mapper.createObjectNode();
        var items = result.putArray("items");
        jdbc.query("""
                SELECT s.suite_id,s.revision,s.domain,s.split,count(*) FROM benchmark_suites s
                JOIN suite_members m USING (suite_id) GROUP BY s.suite_id ORDER BY s.frozen_at DESC, s.suite_id
                """, rs -> {
            items.addObject().put("suite_id", rs.getString(1)).put("revision", rs.getInt(2))
                    .put("domain", rs.getString(3)).put("split", rs.getString(4)).put("member_count", rs.getInt(5));
        });
        return result;
    }

    ObjectNode summary(UUID id) {
        var rows = jdbc.query("""
                SELECT s.manifest_digest,s.domain,s.split,count(*) FROM benchmark_suites s
                JOIN suite_members m USING (suite_id) WHERE s.suite_id=? GROUP BY s.suite_id
                """, (rs, n) -> store.mapper.createObjectNode().put("suite_id", id.toString())
                .put("manifest_digest", rs.getString(1)).put("domain", rs.getString(2))
                .put("split", rs.getString(3)).put("member_count", rs.getInt(4)), id);
        require(rows.size() == 1, 404, "SUITE_NOT_FOUND");
        return rows.getFirst();
    }

    // Python's suite registry uses raw hex, unlike the plan and PostgreSQL digest domains.
    private static String pin(JsonNode value, String name) {
        String digest = field(value, name);
        return digest.matches("[0-9a-f]{64}") ? "sha256:" + digest : Job.digest(value, name);
    }
}
